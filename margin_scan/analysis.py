"""回撤計算。

對每一檔個股，在回溯區間內分別找出融資餘額高點與股價高點，計算：

    融資回撤% = (融資高點 - 目前融資) / 融資高點 * 100
    股價回撤% = (股價高點 - 目前股價) / 股價高點 * 100
    差值      = 融資回撤% - 股價回撤%

「差值」為正代表融資退場的幅度大於股價下跌的幅度（籌碼沉澱、浮額洗清）；
為負則代表股價跌幅大於融資減少幅度（融資尚未認賠，套牢賣壓仍在）。
"""

from __future__ import annotations

import re

import pandas as pd

# 一般股票：四位純數字，且非 00 開頭（00 開頭為 ETF / ETN）
_COMMON_STOCK = re.compile(r"^\d{4}$")


def is_common_stock(code: str) -> bool:
    return bool(_COMMON_STOCK.match(code)) and not code.startswith("00")


# 台股有 ±10% 漲跌幅限制，因此單日價格變動一旦超出這個範圍，就不可能是
# 市場行為，只可能是股票分割／面額變更／減資等公司行動造成的價格斷點。
# 門檻放寬到 -20% / +25%，以免誤判無漲跌幅限制的特殊情況（如首日上市）。
SPLIT_DOWN_RATIO = 0.80
SPLIT_UP_RATIO = 1.25


def dividend_adjust(
    group: pd.DataFrame, events: list[tuple[pd.Timestamp, float, float]]
) -> tuple[pd.DataFrame, int]:
    """還原除權息造成的價格跳空，讓高點與現價處於同一基準。

    官方收盤價未還原權息，除息當天會向下跳空一段股利。只要跳空落在股價
    高點之後，就會被算進股價回撤裡。做法是把每次除權息「之前」的股價乘上
    參考價／前收盤價；配股的部分同時把融資張數乘上股數倍數（配股使股數
    變多，張數同步放大）。

    必須在價格斷點偵測（back_adjust）之前執行：還原後除權息的跳空消失，
    剩下的大幅斷點才確定是分割／面額變更／減資。
    """
    out = group.copy()
    if not events:
        return out, 0

    price_mult = pd.Series(1.0, index=out.index)
    share_mult = pd.Series(1.0, index=out.index)
    applied = 0

    for ex_date, price_factor, share_factor in events:
        earlier = out["date"] < ex_date
        if not earlier.any():
            continue  # 除權息發生在資料起點之前，無須還原
        price_mult.loc[earlier] *= price_factor
        share_mult.loc[earlier] *= share_factor
        applied += 1

    out["close"] = out["close"] * price_mult
    out["margin_balance"] = out["margin_balance"] * share_mult
    return out, applied


def back_adjust(group: pd.DataFrame) -> tuple[pd.DataFrame, bool]:
    """把股票分割／面額變更造成的價格斷點還原，讓高點與現值處於同一基準。

    例：可寧衛 2025-11-17 單日 -90%（面額變更），若不還原，股價回撤會被
    算成 89%，融資餘額也會因為股數變成 10 倍而失真。

    做法是標準的「向後調整」：在斷點 t 的比例 r = P_t / P_{t-1}，把 t 之前
    的所有價格乘上 r（股數與融資張數則除以 r），使整段序列以最新基準表示。

    回傳 (調整後的 group, 是否偵測到斷點)。
    """
    out = group.copy()
    valid = out["close"].notna() & (out["close"] > 0)
    if valid.sum() < 2:
        return out, False

    prices = out.loc[valid, "close"]
    ratio = prices / prices.shift(1)
    is_break = (ratio < SPLIT_DOWN_RATIO) | (ratio > SPLIT_UP_RATIO)
    is_break &= ratio.notna()
    if not is_break.any():
        return out, False

    # factor_t = 斷點比例（非斷點為 1）；某日的調整倍數 = 其「之後」所有斷點比例的乘積
    factor = ratio.where(is_break, 1.0).fillna(1.0)
    after = factor[::-1].cumprod()[::-1].shift(-1)
    after = after.fillna(1.0)

    full = pd.Series(1.0, index=out.index)
    full.loc[valid] = after
    # 收盤價為 NaN 的日子沿用下一個有效日的倍數，避免融資調整出現跳動
    full = full.bfill().ffill().fillna(1.0)

    out["close"] = out["close"] * full
    # 分割後股數變多，融資張數同步放大，因此往回調整要除以同一倍數
    out["margin_balance"] = out["margin_balance"] / full
    return out, True


def _series_stats(
    group: pd.DataFrame, value_col: str, prefix: str, *, allow_zero: bool
) -> dict:
    """單一欄位的高點 / 現值 / 回撤。

    allow_zero 對融資餘額必須為 True：融資減到 0 是完全合法的值，代表
    「融資全數退場」，若當成無效值濾掉，回撤會被嚴重低估（例如
    1000 → 500 → 0 會誤算成 50% 而不是 100%）。
    收盤價則相反，0 一律視為無效資料。
    """
    empty = {
        f"{prefix}_peak": float("nan"),
        f"{prefix}_peak_date": pd.NaT,
        f"{prefix}_last": float("nan"),
        f"{prefix}_drawdown_pct": float("nan"),
    }

    valid = group.dropna(subset=[value_col])
    valid = valid[valid[value_col] >= 0] if allow_zero else valid[valid[value_col] > 0]
    if valid.empty:
        return empty

    peak_idx = valid[value_col].idxmax()
    peak = float(valid.loc[peak_idx, value_col])
    if peak <= 0:
        # 整個區間都是 0（例如該檔不得融資），沒有回撤可言
        return empty

    peak_date = valid.loc[peak_idx, "date"]
    last = float(valid.iloc[-1][value_col])
    drawdown = (peak - last) / peak * 100.0

    return {
        f"{prefix}_peak": peak,
        f"{prefix}_peak_date": peak_date,
        f"{prefix}_last": last,
        f"{prefix}_drawdown_pct": drawdown,
    }


def iter_adjusted(
    panel: pd.DataFrame,
    *,
    split_adjust: bool = True,
    dividend_events: dict[str, list[tuple[pd.Timestamp, float, float]]] | None = None,
):
    """逐檔產出「已還原」的時間序列，供各種指標共用。

    產出 (代號, 已還原的 group, 最新一列, 除權息還原次數, 是否偵測到分割)。

    回撤與新高兩種掃描都必須建立在同一份還原結果上，因此把這段抽出來共用：
    未還原的序列會同時汙染兩者 —— 面額變更過的個股（例如 8422 可寧衛
    250 元 → 26 元）在原始價格上永遠不可能再創新高。
    """
    panel = panel.sort_values(["code", "date"])

    for code, group in panel.groupby("code", sort=False):
        group = group.sort_values("date")
        latest = group.iloc[-1]

        # 先還原權息，再偵測價格斷點：兩者順序不能顛倒，否則除權息的跳空
        # 會被當成分割而重複調整
        n_div = 0
        if dividend_events:
            group, n_div = dividend_adjust(group, dividend_events.get(code, []))

        adjusted = False
        if split_adjust:
            group, adjusted = back_adjust(group)

        yield code, group, latest, n_div, adjusted


def compute_drawdowns(
    panel: pd.DataFrame,
    *,
    split_adjust: bool = True,
    dividend_events: dict[str, list[tuple[pd.Timestamp, float, float]]] | None = None,
) -> pd.DataFrame:
    """把長表壓縮成「一檔一列」的回撤結果。"""
    if panel.empty:
        return pd.DataFrame()

    records = []

    for code, group, latest, n_div, adjusted in iter_adjusted(
        panel, split_adjust=split_adjust, dividend_events=dividend_events
    ):
        record = {
            "code": code,
            "name": latest["name"],
            "market": latest["market"],
            "days": int(group["date"].nunique()),
            # 最後一次出現在官方資料中的日期，用來剔除已下市／長期停牌的個股：
            # 這類個股的「目前融資餘額」其實是好幾個月前的殘值，回撤會被算成
            # 接近 100%，會把排行榜前段全部佔滿。
            "last_date": group["date"].max(),
            "split_adjusted": adjusted,
            "ex_div_count": n_div,
        }
        record.update(_series_stats(group, "margin_balance", "margin", allow_zero=True))
        record.update(_series_stats(group, "close", "price", allow_zero=False))
        record["spread_pct"] = record["margin_drawdown_pct"] - record["price_drawdown_pct"]
        records.append(record)

    result = pd.DataFrame(records)
    return result[
        [
            "code",
            "name",
            "market",
            "margin_peak",
            "margin_peak_date",
            "margin_last",
            "margin_drawdown_pct",
            "price_peak",
            "price_peak_date",
            "price_last",
            "price_drawdown_pct",
            "spread_pct",
            "days",
            "last_date",
            "split_adjusted",
            "ex_div_count",
        ]
    ]


SORT_KEYS = {
    "margin": "margin_drawdown_pct",
    "price": "price_drawdown_pct",
    "spread": "spread_pct",
    "code": "code",
    "margin_balance": "margin_last",
}


def apply_filters(
    result: pd.DataFrame,
    *,
    min_peak_margin: float,
    include_etf: bool,
    market: str,
    min_price: float,
    max_stale_days: int = 10,
    latest_date: pd.Timestamp | None = None,
    codes: list[str] | None = None,
) -> pd.DataFrame:
    """套用個股篩選條件。"""
    if result.empty:
        return result

    out = result
    if codes:
        wanted = {c.strip() for c in codes}
        return out[out["code"].isin(wanted)]

    # 剔除已下市／停牌：最後一筆資料距離全市場最新交易日太久
    if latest_date is not None and max_stale_days >= 0:
        cutoff = latest_date - pd.Timedelta(days=max_stale_days)
        out = out[out["last_date"] >= cutoff]

    if not include_etf:
        out = out[out["code"].map(is_common_stock)]
    if market != "all":
        label = {"twse": "上市", "tpex": "上櫃"}[market]
        out = out[out["market"] == label]
    if min_peak_margin > 0:
        out = out[out["margin_peak"] >= min_peak_margin]
    if min_price > 0:
        out = out[out["price_last"] >= min_price]

    # 兩個回撤都算得出來才有比較意義
    return out.dropna(subset=["margin_drawdown_pct", "price_drawdown_pct"])


def sort_result(result: pd.DataFrame, sort_by: str, ascending: bool) -> pd.DataFrame:
    column = SORT_KEYS[sort_by]
    return result.sort_values(column, ascending=ascending, na_position="last", ignore_index=True)
