"""命令列介面。"""

from __future__ import annotations

import argparse
import datetime as dt
import logging
import sys

import pandas as pd
from rich.console import Console
from rich.logging import RichHandler
from rich.table import Table

from .analysis import SORT_KEYS, apply_filters, compute_drawdowns, sort_result
from .config import DEFAULT_LOOKBACK_DAYS, DEFAULT_MIN_PEAK_MARGIN, OUT_DIR
from .exrights import annotate, load_exrights
from .groups import (
    GROUPS_PATH,
    GroupError,
    add_to_group,
    delete_group,
    load_groups,
    remove_from_group,
    resolve,
)
from .pipeline import build_panel, fetch_missing, weekday_range

# 輸出被導向檔案或管線時 rich 會退回 80 欄，表格會被壓爛；這裡給一個夠寬的下限。
console = Console(width=None if sys.stdout.isatty() else 175)


def _parse_date(text: str) -> dt.date:
    return dt.datetime.strptime(text, "%Y-%m-%d").date()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="margin-scan",
        description="掃描全台股，計算融資餘額與股價各自從高點的回撤幅度。",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
範例：
  # 依「融資回撤 - 股價回撤」差值由大到小排序，看前 30 名
  python main.py --sort spread --top 30

  # 找融資從高點腰斬以上的個股
  python main.py --sort margin --top 50

  # 回溯兩年並匯出 Excel
  python main.py --lookback-days 730 --format xlsx

  # 只更新最近 5 天（快取已建立時的每日增量更新）
  python main.py --refresh-days 5
""",
    )

    period = parser.add_argument_group("回溯區間")
    period.add_argument("--lookback-days", type=int, default=DEFAULT_LOOKBACK_DAYS,
                        help=f"往前回溯的日曆天數（預設 {DEFAULT_LOOKBACK_DAYS}）")
    period.add_argument("--start", type=_parse_date, metavar="YYYY-MM-DD",
                        help="起始日期，指定後會覆蓋 --lookback-days")
    period.add_argument("--end", type=_parse_date, metavar="YYYY-MM-DD",
                        help="結束日期（預設為今天）")

    fetching = parser.add_argument_group("資料抓取")
    fetching.add_argument("--refresh-days", type=int, default=0, metavar="N",
                          help="強制重抓最近 N 天（官方盤後資料可能延遲更新時使用）")
    fetching.add_argument("--no-fetch", action="store_true",
                          help="只使用本機快取，完全不連線")

    screening = parser.add_argument_group("篩選")
    screening.add_argument("--market", choices=["all", "twse", "tpex"], default="all",
                           help="市場別（預設 all）")
    screening.add_argument("--min-margin", type=float, default=DEFAULT_MIN_PEAK_MARGIN,
                           metavar="張",
                           help=f"融資高點需達到的張數（預設 {DEFAULT_MIN_PEAK_MARGIN}）")
    screening.add_argument("--min-price", type=float, default=0.0, metavar="元",
                           help="最新收盤價下限（預設 0，不限制）")
    screening.add_argument("--no-split-adjust", action="store_true",
                           help="不還原股票分割／面額變更造成的價格斷點（預設會還原）")
    screening.add_argument("--max-stale-days", type=int, default=10, metavar="N",
                           help="剔除最後一筆資料距今超過 N 天的個股，"
                                "用於排除已下市／停牌（預設 10，-1 為不過濾）")
    screening.add_argument("--include-etf", action="store_true",
                           help="納入 ETF / ETN（預設只掃描一般個股）")
    screening.add_argument("--exclude-exdiv", action="store_true",
                           help="排除股價高點之後有除權息的個股"
                                "（收盤價未還原權息，除息跳空會灌大股價回撤）")
    screening.add_argument("--exdiv-lookahead", type=int, default=10, metavar="N",
                           help="除權息名單往結束日之後多查 N 天，用於提示即將除息"
                                "（搶息買盤可能墊高目前融資餘額，預設 10）")
    screening.add_argument("--codes", nargs="+", metavar="CODE",
                           help="只看指定股票代號，會略過其他篩選條件")

    group = parser.add_argument_group("自選股群組")
    group.add_argument("--group", nargs="+", metavar="NAME",
                       help="只掃描指定群組內的股票（可給多個群組，會取聯集）")
    group.add_argument("--group-add", nargs="+", metavar="ARG",
                       help="把股票加入群組：--group-add group1 2330 2454")
    group.add_argument("--group-remove", nargs="+", metavar="ARG",
                       help="從群組移除股票：--group-remove group1 2330")
    group.add_argument("--group-delete", metavar="NAME", help="刪除整個群組")
    group.add_argument("--group-list", action="store_true", help="列出所有群組與其成員")

    output = parser.add_argument_group("排序與輸出")
    output.add_argument("--sort", choices=list(SORT_KEYS), default="spread",
                        help="排序欄位：margin=融資回撤, price=股價回撤, "
                             "spread=兩者差值（預設 spread）")
    output.add_argument("--asc", action="store_true", help="改為由小到大排序")
    output.add_argument("--top", type=int, default=30, help="顯示前 N 筆（預設 30，0 為全部）")
    output.add_argument("--format", choices=["table", "csv", "xlsx"], default="table",
                        help="輸出格式（預設 table）")
    output.add_argument("--out", metavar="PATH", help="匯出檔案路徑（csv / xlsx 用）")
    output.add_argument("-v", "--verbose", action="store_true", help="顯示詳細記錄")

    return parser


def _fmt_pct(value: float) -> str:
    if pd.isna(value):
        return "-"
    return f"{value:.1f}%"


def _fmt_num(value: float, digits: int = 2) -> str:
    if pd.isna(value):
        return "-"
    return f"{value:,.{digits}f}"


def _fmt_date(value) -> str:
    if pd.isna(value):
        return "-"
    return pd.Timestamp(value).strftime("%m/%d")


def _fmt_peak_date(value) -> str:
    """高點日期。回溯區間預設一年，只印月日會分不出年份，因此帶上年份末兩碼。"""
    if pd.isna(value):
        return "-"
    return pd.Timestamp(value).strftime("%y/%m/%d")


def render_table(
    result: pd.DataFrame,
    sort_by: str,
    start: dt.date,
    end: dt.date,
    group_label: str | None = None,
) -> None:
    scope = f"群組「{group_label}」" if group_label else "融資餘額 vs 股價"
    table = Table(
        title=f"{scope} 高點回撤掃描（{start} ~ {end}，共 {len(result)} 檔，排序：{sort_by}）",
        header_style="bold cyan",
        row_styles=["", "dim"],
    )
    table.add_column("代號", justify="left", no_wrap=True)
    table.add_column("名稱", justify="left", no_wrap=True, max_width=8)
    table.add_column("市場", justify="center", no_wrap=True)
    table.add_column("融資高點", justify="right", no_wrap=True)
    table.add_column("融資高點日", justify="center", style="dim", no_wrap=True)
    table.add_column("融資現值", justify="right", no_wrap=True)
    table.add_column("融資回撤", justify="right", style="yellow", no_wrap=True)
    table.add_column("股價高點", justify="right", no_wrap=True)
    table.add_column("股價高點日", justify="center", style="dim", no_wrap=True)
    table.add_column("收盤價", justify="right", no_wrap=True)
    table.add_column("股價回撤", justify="right", style="magenta", no_wrap=True)
    table.add_column("差值", justify="right", style="bold green", no_wrap=True)
    table.add_column("除息", justify="center", no_wrap=True)

    has_exdiv = "ex_div_date" in result.columns
    for row in result.itertuples(index=False):
        ex_mark = ""
        if has_exdiv and not pd.isna(row.ex_div_date):
            ex_mark = f"[red]{_fmt_date(row.ex_div_date)}[/red]"
        table.add_row(
            row.code,
            str(row.name)[:8],
            row.market,
            _fmt_num(row.margin_peak, 0),
            _fmt_peak_date(row.margin_peak_date),
            _fmt_num(row.margin_last, 0),
            _fmt_pct(row.margin_drawdown_pct),
            _fmt_num(row.price_peak),
            _fmt_peak_date(row.price_peak_date),
            _fmt_num(row.price_last),
            _fmt_pct(row.price_drawdown_pct),
            _fmt_pct(row.spread_pct),
            ex_mark,
        )

    console.print(table)
    console.print(
        "[dim]差值 = 融資回撤% - 股價回撤%。為正 = 融資退場幅度大於股價跌幅（浮額清洗）；"
        "為負 = 股價跌幅大於融資減少幅度（融資套牢未認賠）。[/dim]"
    )
    console.print(
        "[dim]「除息」欄有日期者，該次除權息落在股價高點之後；因收盤價未還原權息，"
        "其股價回撤含有除息跳空（可用 --exclude-exdiv 排除）。[/dim]"
    )


CHINESE_HEADERS = {
    "code": "代號",
    "name": "名稱",
    "market": "市場",
    "margin_peak": "融資高點(張)",
    "margin_peak_date": "融資高點日",
    "margin_last": "融資現值(張)",
    "margin_drawdown_pct": "融資回撤%",
    "price_peak": "股價高點",
    "price_peak_date": "股價高點日",
    "price_last": "收盤價",
    "price_drawdown_pct": "股價回撤%",
    "spread_pct": "差值%(融資-股價)",
    "days": "取樣天數",
    "last_date": "最後資料日",
    "split_adjusted": "已還原分割",
    "ex_div_date": "鄰近除權息日",
}


def export(result: pd.DataFrame, fmt: str, out_path: str | None) -> None:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    stamp = dt.datetime.now().strftime("%Y%m%d_%H%M%S")
    path = out_path or str(OUT_DIR / f"margin_drawdown_{stamp}.{fmt}")

    export_df = result.copy()
    for col in ("margin_peak_date", "price_peak_date", "ex_div_date", "last_date"):
        if col in export_df.columns:
            export_df[col] = pd.to_datetime(export_df[col]).dt.strftime("%Y-%m-%d")
    for col in ("margin_drawdown_pct", "price_drawdown_pct", "spread_pct"):
        export_df[col] = export_df[col].round(2)
    export_df = export_df.rename(columns=CHINESE_HEADERS)

    if fmt == "csv":
        export_df.to_csv(path, index=False, encoding="utf-8-sig")  # Excel 開啟不亂碼
    else:
        export_df.to_excel(path, index=False, sheet_name="回撤掃描")

    console.print(f"[green]已匯出 {len(export_df)} 筆 → {path}[/green]")


def _handle_group_command(args) -> int:
    """處理群組管理指令。這些指令執行完就結束，不會進行掃描。"""
    if args.group_list:
        groups = load_groups()
        if not groups:
            console.print(
                "[yellow]尚未建立任何群組。[/yellow]\n"
                "建立方式：python main.py --group-add group1 2330 2454"
            )
            return 0
        table = Table(title="自選股群組", header_style="bold cyan")
        table.add_column("群組", justify="left", no_wrap=True)
        table.add_column("檔數", justify="right", no_wrap=True)
        table.add_column("股票代號", justify="left")
        for name in sorted(groups):
            codes = groups[name]
            table.add_row(name, str(len(codes)), "  ".join(codes) if codes else "[dim](空)[/dim]")
        console.print(table)
        console.print(f"[dim]{GROUPS_PATH}[/dim]")
        return 0

    if args.group_add:
        if len(args.group_add) < 2:
            console.print("[red]用法：--group-add <群組名稱> <代號> [代號 ...][/red]")
            return 2
        name, codes = args.group_add[0], args.group_add[1:]
        added, duplicated = add_to_group(name, codes)
        if added:
            console.print(f"[green]已加入群組「{name}」：{'  '.join(added)}[/green]")
        if duplicated:
            console.print(f"[yellow]已存在於群組中，略過：{'  '.join(duplicated)}[/yellow]")
        console.print(f"[cyan]群組「{name}」目前共 {len(load_groups()[name])} 檔[/cyan]")
        return 0

    if args.group_remove:
        if len(args.group_remove) < 2:
            console.print("[red]用法：--group-remove <群組名稱> <代號> [代號 ...][/red]")
            return 2
        name, codes = args.group_remove[0], args.group_remove[1:]
        removed, missing = remove_from_group(name, codes)
        if removed:
            console.print(f"[green]已從群組「{name}」移除：{'  '.join(removed)}[/green]")
        if missing:
            console.print(f"[yellow]不在群組中，略過：{'  '.join(missing)}[/yellow]")
        console.print(f"[cyan]群組「{name}」目前共 {len(load_groups()[name])} 檔[/cyan]")
        return 0

    if args.group_delete:
        count = delete_group(args.group_delete)
        console.print(f"[green]已刪除群組「{args.group_delete}」（原有 {count} 檔）[/green]")
        return 0

    return 0


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)

    logging.basicConfig(
        level=logging.INFO if args.verbose else logging.WARNING,
        format="%(message)s",
        handlers=[RichHandler(console=console, show_path=False, rich_tracebacks=True)],
    )

    # 群組管理指令不需要資料，處理完直接結束
    if args.group_list or args.group_add or args.group_remove or args.group_delete:
        try:
            return _handle_group_command(args)
        except GroupError as err:
            console.print(f"[red]{err}[/red]")
            return 2

    # --group 展開成代號清單後，走與 --codes 相同的篩選路徑
    group_label = None
    if args.group:
        try:
            group_codes = resolve(args.group)
        except GroupError as err:
            console.print(f"[red]{err}[/red]")
            return 2
        group_label = "、".join(args.group)
        args.codes = list(group_codes) + list(args.codes or [])
        console.print(
            f"[cyan]群組「{group_label}」共 {len(group_codes)} 檔[/cyan]"
        )

    end = args.end or dt.date.today()
    start = args.start or end - dt.timedelta(days=args.lookback_days)
    if start > end:
        console.print("[red]錯誤：起始日期晚於結束日期[/red]")
        return 2

    days = weekday_range(start, end)
    console.print(f"[cyan]掃描區間 {start} ~ {end}（{len(days)} 個平日）[/cyan]")

    if not args.no_fetch:
        refresh_from = (
            end - dt.timedelta(days=args.refresh_days) if args.refresh_days > 0 else None
        )
        failures = fetch_missing(days, refresh_from=refresh_from)
        if failures:
            console.print(
                f"[yellow]有 {failures} 個單日快照抓取失敗（已略過，"
                f"重新執行本指令即會補抓）。[/yellow]"
            )

    panel = build_panel(days)
    if panel.empty:
        console.print("[red]沒有任何資料。請確認網路連線，或先執行一次不含 --no-fetch 的掃描。[/red]")
        return 1

    trading_days = panel["date"].nunique()
    console.print(f"[cyan]實際交易日 {trading_days} 天，個股 {panel['code'].nunique()} 檔[/cyan]")

    result = compute_drawdowns(panel, split_adjust=not args.no_split_adjust)

    # 標記除權息：收盤價未還原權息，除息當天的向下跳空若落在股價高點之後，
    # 就會被灌進股價回撤裡。因此要查整段掃描區間（再往後一小段，以提示即將
    # 除息、可能因搶息買盤而墊高目前融資餘額的個股）。
    exdiv_end = end + dt.timedelta(days=args.exdiv_lookahead)
    events = load_exrights(start, exdiv_end, allow_fetch=not args.no_fetch)
    result = annotate(result, events)
    if args.exclude_exdiv:
        before = len(result)
        result = result[result["ex_div_date"].isna()]
        console.print(f"[cyan]已排除 {before - len(result)} 檔鄰近除權息的個股[/cyan]")

    result = apply_filters(
        result,
        min_peak_margin=args.min_margin,
        include_etf=args.include_etf,
        market=args.market,
        min_price=args.min_price,
        max_stale_days=args.max_stale_days,
        latest_date=panel["date"].max(),
        codes=args.codes,
    )
    # 指定代號／群組時，把查無資料的代號回報出來（打錯字或已下市都會落在這裡）
    if args.codes:
        found = set(result["code"])
        missing = [c for c in dict.fromkeys(args.codes) if c not in found]
        if missing:
            console.print(
                f"[yellow]查無資料：{'  '.join(missing)}"
                f"（代號有誤、已下市，或該區間內未交易）[/yellow]"
            )
        # 指定代號會略過 --max-stale-days 篩選，所以要主動提醒資料已停更的個股，
        # 否則表格會把好幾個月前的收盤價當成現價顯示
        cutoff = panel["date"].max() - pd.Timedelta(days=args.max_stale_days)
        stale = result[result["last_date"] < cutoff]
        for row in stale.itertuples(index=False):
            console.print(
                f"[yellow]{row.code} {row.name} 資料停留在 "
                f"{pd.Timestamp(row.last_date):%Y-%m-%d}（已下市或長期停牌），"
                f"表中的「現值」並非最新[/yellow]"
            )

    if result.empty:
        console.print("[yellow]篩選後沒有符合條件的個股，請放寬 --min-margin 等條件。[/yellow]")
        return 0

    result = sort_result(result, args.sort, ascending=args.asc)
    if args.top > 0 and not args.codes:
        display = result.head(args.top)
    else:
        # 指定代號／群組時全部列出，不受 --top 截斷
        display = result

    if args.format == "table":
        render_table(display, args.sort, start, end, group_label)
    else:
        export(display, args.format, args.out)

    return 0


if __name__ == "__main__":
    sys.exit(main())
