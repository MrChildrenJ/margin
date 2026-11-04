"""互動式選單。

不帶任何參數執行 `python main.py` 時進入。

設計原則：**選單本身不執行任何掃描邏輯**，只負責組出一組等價的命令列參數，
再交給既有的 argparse 執行。好處有三：

  * 選單與 flag 兩條路徑不可能出現行為差異（只有一份邏輯）
  * 新增 flag 時選單不會悄悄失效，頂多是沒有對應選項
  * 每次執行前會印出等價指令，方便日後寫進排程或直接複製使用

只輸出與預設值不同的參數，讓印出來的指令保持精簡。
"""

from __future__ import annotations

import datetime as dt
import shlex

from rich.console import Console
from rich.prompt import IntPrompt, Prompt

from .config import CACHE_DIR, DEFAULT_LOOKBACK_DAYS, DEFAULT_MIN_PEAK_MARGIN
from .groups import GroupError, load_groups

console = Console()


def _menu(title: str, options: list[tuple[str, str, str]], default: str = "1") -> str:
    """印出選項並回傳使用者選擇的代碼。options 為 (代碼, 標題, 說明)。"""
    console.print(f"\n[bold cyan]{title}[/bold cyan]")
    for key, label, hint in options:
        suffix = f"   [dim]{hint}[/dim]" if hint else ""
        console.print(f"  [bold]{key}[/bold]. {label}{suffix}")
    return Prompt.ask(
        "請選擇", choices=[o[0] for o in options], default=default, console=console
    )


def _ask_int(prompt: str, default: int, hint: str = "") -> int:
    if hint:
        console.print(f"[dim]{hint}[/dim]")
    return IntPrompt.ask(prompt, default=default, console=console)


def _cache_earliest() -> dt.date | None:
    """快取中最早的交易日，用來事先估算新高模式要補抓多久。"""
    directory = CACHE_DIR / "twse_price"
    if not directory.exists():
        return None
    stems = sorted(p.stem for p in directory.glob("*.parquet"))
    if not stems:
        return None
    try:
        return dt.datetime.strptime(stems[0], "%Y%m%d").date()
    except ValueError:
        return None


def _warn_backfill(needed_start: dt.date) -> None:
    """資料不足時，先估算補抓成本再讓使用者決定要不要跑。"""
    earliest = _cache_earliest()
    if earliest is None or earliest <= needed_start:
        return

    weekdays = sum(
        1
        for i in range((earliest - needed_start).days)
        if (needed_start + dt.timedelta(days=i)).weekday() < 5
    )
    # 證交所節流 2 秒、每個交易日 2 次請求，是整體速度的瓶頸
    minutes = weekdays * 4 / 60
    console.print(
        f"\n[yellow]快取最早只到 {earliest}，這次需要 {needed_start} 起的資料。[/yellow]"
    )
    console.print(
        f"[yellow]需補抓約 {weekdays} 個交易日，預估 {minutes:.0f} 分鐘"
        f"（之後每天只做增量更新，數秒完成）。[/yellow]"
    )


def _scope_args() -> list[str]:
    """掃描範圍：全市場 / 自選群組 / 指定代號。"""
    try:
        groups = load_groups()
    except GroupError:
        groups = {}

    options = [("1", "全市場", "上市 + 上櫃一般個股")]
    if groups:
        options.append(("2", "自選群組", f"目前有 {len(groups)} 個群組"))
    options.append(("3", "指定代號", "手動輸入，例如 2330 2454"))

    choice = _menu("掃描範圍", options)

    if choice == "2":
        names = sorted(groups)
        console.print()
        for i, name in enumerate(names, 1):
            console.print(f"  [bold]{i}[/bold]. {name}  [dim]({len(groups[name])} 檔)[/dim]")
        picked = Prompt.ask(
            "選擇群組（可多選，用空白分隔）", default="1", console=console
        )
        selected = []
        for token in picked.split():
            if token.isdigit() and 1 <= int(token) <= len(names):
                selected.append(names[int(token) - 1])
        if selected:
            return ["--group", *selected]
        console.print("[yellow]沒有選到有效的群組，改為掃描全市場。[/yellow]")
        return []

    if choice == "3":
        codes = Prompt.ask("輸入股票代號（空白分隔）", default="", console=console).split()
        if codes:
            return ["--codes", *codes]
        console.print("[yellow]未輸入代號，改為掃描全市場。[/yellow]")
        return []

    return []


def _output_args(scoped: bool) -> list[str]:
    """輸出格式與筆數。指定代號／群組時不會被 --top 截斷，因此不必問。"""
    args: list[str] = []

    if not scoped:
        top = _ask_int("顯示前幾筆（0 = 全部）", 30)
        if top != 30:
            args += ["--top", str(top)]

    fmt = _menu(
        "輸出格式",
        [
            ("1", "終端機表格", ""),
            ("2", "CSV", "存到 out/"),
            ("3", "Excel", "存到 out/"),
        ],
    )
    if fmt == "2":
        args += ["--format", "csv"]
    elif fmt == "3":
        args += ["--format", "xlsx"]
    return args


def _drawdown_args() -> list[str]:
    args: list[str] = []

    days = _ask_int(
        "回溯幾天", DEFAULT_LOOKBACK_DAYS, "365 = 一年，730 = 兩年"
    )
    if days != DEFAULT_LOOKBACK_DAYS:
        args += ["--lookback-days", str(days)]

    sort = _menu(
        "排序方式",
        [
            ("1", "差值（融資回撤 − 股價回撤）", "預設，找籌碼沉澱的個股"),
            ("2", "融資回撤", "找融資大量退場的個股"),
            ("3", "股價回撤", "找跌最深的個股"),
        ],
    )
    sort_key = {"1": "spread", "2": "margin", "3": "price"}[sort]
    if sort_key != "spread":
        args += ["--sort", sort_key]

    scope = _scope_args()
    args += scope

    if not scope:
        peak = _ask_int(
            "融資高點需達幾張", DEFAULT_MIN_PEAK_MARGIN, "濾掉張數太小的雜訊"
        )
        if peak != DEFAULT_MIN_PEAK_MARGIN:
            args += ["--min-margin", str(peak)]

    args += _output_args(scoped=bool(scope))
    return args


def _high_args() -> list[str]:
    args = ["--mode", "high"]

    months = _ask_int("創幾個月新高", 20, "收盤價需高於前 N 個月的所有收盤價")
    if months != 20:
        args += ["--high-months", str(months)]

    within = _ask_int(
        "偵測最近幾天內曾創高",
        0,
        "0 = 只看最新交易日；30 = 過去一個月內創過高的都列出（沒天天掃描時用）",
    )
    if within:
        args += ["--within", str(within)]

    base = _ask_int(
        "基期至少幾天",
        0,
        "基期 = 創高日距前高的天數。設 180 只留從長期整理突破的個股",
    )
    if base:
        args += ["--min-base-days", str(base)]

    sort = _menu(
        "排序方式",
        [
            ("1", "基期長度", "預設，長期整理後的突破排前面"),
            ("2", "突破幅度", "高出前高最多的排前面"),
            ("3", "創高日由近而遠", ""),
            ("4", "融資回撤", "融資尚未追進的乾淨突破排前面"),
        ],
    )
    sort_key = {"1": "base", "2": "breakout", "3": "recent", "4": "margin"}[sort]
    if sort_key != "base":
        args += ["--sort", sort_key]

    scope = _scope_args()
    args += scope
    args += _output_args(scoped=bool(scope))

    # 偵測窗與回看窗是兩件事：判定 within 天前那一日仍需完整 N 個月歷史
    needed = (
        dt.date.today()
        - dt.timedelta(days=int(months * 30.44))
        - dt.timedelta(days=within)
    )
    _warn_backfill(needed)
    return args


def _groups_args() -> list[str] | None:
    choice = _menu(
        "群組管理",
        [
            ("1", "列出所有群組", ""),
            ("2", "新增股票到群組", "群組不存在會自動建立"),
            ("3", "從群組移除股票", ""),
            ("4", "刪除整個群組", ""),
        ],
    )

    if choice == "1":
        return ["--group-list"]

    try:
        groups = load_groups()
    except GroupError:
        groups = {}

    if choice == "2":
        name = Prompt.ask("群組名稱", console=console).strip()
        codes = Prompt.ask("股票代號（空白分隔）", console=console).split()
        if not name or not codes:
            console.print("[yellow]名稱或代號為空，已取消。[/yellow]")
            return None
        return ["--group-add", name, *codes]

    if not groups:
        console.print("[yellow]目前沒有任何群組。[/yellow]")
        return None

    names = sorted(groups)
    console.print()
    for i, name in enumerate(names, 1):
        console.print(f"  [bold]{i}[/bold]. {name}  [dim]({len(groups[name])} 檔)[/dim]")
    picked = Prompt.ask(
        "選擇群組", choices=[str(i) for i in range(1, len(names) + 1)], console=console
    )
    name = names[int(picked) - 1]

    if choice == "4":
        return ["--group-delete", name]

    console.print(f"[dim]{name} 目前成員：{'  '.join(groups[name])}[/dim]")
    codes = Prompt.ask("要移除的代號（空白分隔）", console=console).split()
    if not codes:
        console.print("[yellow]未輸入代號，已取消。[/yellow]")
        return None
    return ["--group-remove", name, *codes]


def run_menu() -> list[str] | None:
    """顯示選單並回傳等價的命令列參數；選擇離開時回傳 None。"""
    console.print("\n[bold]台股融資餘額 / 股價掃描器[/bold]")
    console.print("[dim]直接按 Enter 可採用括號中的預設值[/dim]")

    choice = _menu(
        "請選擇功能",
        [
            ("1", "融資回撤 vs 股價回撤", "找融資退場幅度大於股價跌幅的個股"),
            ("2", "收盤價創新高", "找突破 N 個月整理的個股"),
            ("3", "自選股群組管理", ""),
            ("0", "離開", ""),
        ],
    )

    if choice == "0":
        return None
    if choice == "1":
        argv = _drawdown_args()
    elif choice == "2":
        argv = _high_args()
    else:
        argv = _groups_args()

    if argv is None:
        return None

    console.print(
        f"\n[dim]等同指令：python main.py {' '.join(shlex.quote(a) for a in argv)}[/dim]"
    )
    return argv
