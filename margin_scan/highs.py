"""N 個月收盤價新高掃描。

判定規則（嚴格）：某交易日 t 的收盤價 **高於** t 之前 N 個月內的所有收盤價。

與「回撤掃描」共用同一份已還原的價格序列（見 analysis.iter_adjusted）。
還原對新高判定比對回撤更關鍵：

  * 面額變更／股票分割若不還原，8422 可寧衛（250 元 → 26 元）這類個股
    永遠不可能再創新高 —— 假陰性。
  * 反過來，分割前的低價序列會讓某些個股天天「創新高」 —— 假陽性。

兩個容易被忽略的陷阱，本模組都有處理：

1. **新上市個股**：掛牌才 3 個月的股票沒有 20 個月的歷史，若直接比較
   「手上有的資料」，它每天都會創新高。因此要求該檔的最早一筆資料必須
   確實涵蓋整個回看視窗，否則列為「歷史不足」略過。

2. **偵測窗與回看窗是兩件事**：要判定「過去 30 天內是否創過 20 個月新高」，
   資料必須回溯 20 個月 + 30 天 —— 因為判定 30 天前那一天時，仍需要它
   自己往前推 20 個月的完整歷史。
"""

from __future__ import annotations

import pandas as pd

from .analysis import _series_stats, iter_adjusted

# 個股最早一筆資料允許比回看視窗起點晚幾天。掛牌日剛好落在視窗起點附近的
# 個股仍應納入，但晚一個月以上就不算真正的「N 個月新高」了。
HISTORY_TOLERANCE_DAYS = 14


def data_start_for(end, months: int, within_days: int) -> pd.Timestamp:
    """回推「偵測 within_days 內的 months 個月新高」所需的資料起點。"""
    return pd.Timestamp(end) - pd.DateOffset(months=months) - pd.Timedelta(days=within_days)


def _find_breakout(
    closes: pd.Series, candidates: list[pd.Timestamp], months: int
) -> tuple[dict | None, bool]:
    """在候選日期中找出「基期最長」的那一次創新高。

    回傳 (紀錄, 是否因歷史不足而無法判定)。candidates 需由舊到新排序。

    刻意不取「最近一次」：連續多日創高的個股，最後一天的前高就在一兩天前，
    基期會被算成 2 天，反而蓋掉它幾天前才剛突破長期整理的事實。取基期最長
    的那次，等於定位到視窗內真正的「起漲突破日」——後續的新高都是延續。
    """
    earliest = closes.index[0]
    tolerance = pd.Timedelta(days=HISTORY_TOLERANCE_DAYS)

    # 最新的候選日回看視窗起點最晚、對歷史要求最寬鬆；它都不合格就代表
    # 這一檔根本沒有足夠歷史可以判定
    if earliest > candidates[-1] - pd.DateOffset(months=months) + tolerance:
        return None, True

    best: dict | None = None
    for day in candidates:
        window_start = day - pd.DateOffset(months=months)
        if earliest > window_start + tolerance:
            continue  # 這一天往前湊不滿 N 個月，跳過但不否定整檔

        prior = closes[(closes.index >= window_start) & (closes.index < day)]
        if prior.empty:
            continue

        prior_peak = float(prior.max())
        close = float(closes.loc[day])
        if prior_peak <= 0 or close <= prior_peak:
            continue

        prior_peak_date = prior.idxmax()
        base_days = int((day - prior_peak_date).days)
        if best is None or base_days > best["base_days"]:
            best = {
                "high_date": day,
                "high_close": close,
                "prior_peak": prior_peak,
                "prior_peak_date": prior_peak_date,
                "breakout_pct": (close - prior_peak) / prior_peak * 100.0,
                "base_days": base_days,
            }

    return best, False


def compute_highs(
    panel: pd.DataFrame,
    *,
    months: int = 20,
    within_days: int = 0,
    split_adjust: bool = True,
    dividend_events: dict[str, list[tuple[pd.Timestamp, float, float]]] | None = None,
) -> tuple[pd.DataFrame, dict]:
    """找出在最近 within_days 天內創下 months 個月收盤價新高的個股。

    within_days=0 表示只看最新的交易日。回傳 (結果, 統計資訊)。
    """
    if panel.empty:
        return pd.DataFrame(), {"evaluated": 0, "insufficient_history": 0}

    # 用「全市場最新交易日」而非各檔自己的最後一天來界定偵測窗，
    # 否則已下市個股會以它自己停更的那天為基準，永遠落在窗內
    latest_date = panel["date"].max()
    cutoff = latest_date - pd.Timedelta(days=within_days)

    records = []
    insufficient = 0
    evaluated = 0

    for code, group, latest, n_div, adjusted in iter_adjusted(
        panel, split_adjust=split_adjust, dividend_events=dividend_events
    ):
        valid = group[group["close"].notna() & (group["close"] > 0)]
        if valid.empty:
            continue

        closes = valid.set_index("date")["close"]
        closes = closes[~closes.index.duplicated(keep="last")].sort_index()

        candidates = [d for d in closes.index if d >= cutoff]
        if not candidates:
            continue

        evaluated += 1
        found, short_history = _find_breakout(closes, candidates, months)
        if short_history:
            insufficient += 1
            continue
        if found is None:
            continue

        last_close = float(closes.iloc[-1])
        record = {
            "code": code,
            "name": latest["name"],
            "market": latest["market"],
            **found,
            "last_close": last_close,
            # 突破日之後的漲跌：正=突破後繼續走高，負=已拉回。
            # high_date 為最新交易日時必為 0
            "since_pct": (last_close - found["high_close"]) / found["high_close"] * 100.0,
            "days_since": int((latest_date - found["high_date"]).days),
            "last_date": group["date"].max(),
            "split_adjusted": adjusted,
            "ex_div_count": n_div,
        }
        # 融資欄位：股價創新高但融資仍遠低於高點 = 籌碼乾淨的突破
        record.update(_series_stats(group, "margin_balance", "margin", allow_zero=True))
        records.append(record)

    stats = {"evaluated": evaluated, "insufficient_history": insufficient}
    if not records:
        return pd.DataFrame(), stats

    result = pd.DataFrame(records)
    return result[
        [
            "code",
            "name",
            "market",
            "high_date",
            "high_close",
            "prior_peak",
            "prior_peak_date",
            "breakout_pct",
            "base_days",
            "last_close",
            "since_pct",
            "days_since",
            "margin_peak",
            "margin_peak_date",
            "margin_last",
            "margin_drawdown_pct",
            "last_date",
            "split_adjusted",
            "ex_div_count",
        ]
    ], stats


HIGH_SORT_KEYS = {
    "base": "base_days",
    "breakout": "breakout_pct",
    "recent": "days_since",
    "margin": "margin_drawdown_pct",
    "code": "code",
}

# days_since 越小越新，用預設的「由大到小」會把最舊的排前面，因此反轉
HIGH_SORT_ASCENDING = {"recent", "code"}


def apply_high_filters(
    result: pd.DataFrame,
    *,
    include_etf: bool,
    market: str,
    min_price: float,
    min_base_days: int = 0,
    min_margin_peak: float = 0.0,
    codes: list[str] | None = None,
) -> pd.DataFrame:
    """新高掃描的篩選條件。"""
    if result.empty:
        return result

    from .analysis import is_common_stock

    out = result
    if codes:
        wanted = {c.strip() for c in codes}
        return out[out["code"].isin(wanted)]

    if not include_etf:
        out = out[out["code"].map(is_common_stock)]
    if market != "all":
        label = {"twse": "上市", "tpex": "上櫃"}[market]
        out = out[out["market"] == label]
    if min_price > 0:
        out = out[out["last_close"] >= min_price]
    if min_base_days > 0:
        out = out[out["base_days"] >= min_base_days]
    if min_margin_peak > 0:
        out = out[out["margin_peak"] >= min_margin_peak]
    return out


def sort_highs(result: pd.DataFrame, sort_by: str, ascending: bool | None = None) -> pd.DataFrame:
    column = HIGH_SORT_KEYS[sort_by]
    if ascending is None:
        ascending = sort_by in HIGH_SORT_ASCENDING
    return result.sort_values(
        column, ascending=ascending, na_position="last", ignore_index=True
    )
