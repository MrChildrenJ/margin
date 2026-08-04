"""除權息事件。

為什麼需要這個模組：**本專案的收盤價未還原權息**。個股除權息當天股價會
向下跳空一段股利金額，如果這個跳空落在「股價高點之後」，就會被算進股價
回撤裡，讓跌幅看起來比實際大。

注意：融資餘額**沒有**「除權息強制回補」這種規定 —— 強制回補只適用於
融券（停止過戶前六個營業日起停止融券賣出並了結）。以本專案一年份資料
對 1,394 筆除權息事件做事件研究，除權息日當天的融資餘額相對 25 個交易日
前的變化，中位數僅 −1.6%，平均為 +11.4%（融資高峰中位數落在除權息前一日，
屬於「搶息」買盤）。因此除權息對融資餘額的影響很小，且方向偏向增加而非
減少。

整個區間只需要 4 次請求（上市／上櫃 × 已發生／預告）。
"""

from __future__ import annotations

import datetime as dt
import logging
import re

import pandas as pd

from . import cache
from .http_client import FetchError, get_json

log = logging.getLogger(__name__)

# 已發生的除權息（結果表）
TWSE_EXRIGHT_URL = "https://www.twse.com.tw/rwd/zh/exRight/TWT49U"
TPEX_EXRIGHT_URL = "https://www.tpex.org.tw/www/zh-tw/bulletin/exDailyQ"

# 尚未發生的除權息（預告表）。用途是提示「即將除息」的個股：除息前數日常有
# 搶息買盤，可能墊高目前的融資餘額，使融資回撤被低估。
TWSE_UPCOMING_URL = "https://www.twse.com.tw/rwd/zh/exRight/TWT48U"
TPEX_UPCOMING_URL = "https://www.tpex.org.tw/openapi/v1/tpex_exright_prepost"

EXRIGHT_COLS = ["code", "ex_date", "kind"]


def _roc_to_date(text: str) -> pd.Timestamp:
    """民國日期 → 西元。

    支援 "114年06月02日"、"114/06/02" 與緊接的 "1150727" 三種格式。
    """
    raw = str(text).strip()
    digits = re.findall(r"\d+", raw)

    if len(digits) == 1 and len(digits[0]) in (6, 7):
        # 緊接格式：民國年(2~3碼) + 月(2) + 日(2)
        token = digits[0]
        year, month, day = int(token[:-4]), int(token[-4:-2]), int(token[-2:])
    elif len(digits) >= 3:
        year, month, day = int(digits[0]), int(digits[1]), int(digits[2])
    else:
        return pd.NaT

    if year < 1911:  # 民國年
        year += 1911
    try:
        return pd.Timestamp(year=year, month=month, day=day)
    except ValueError:
        return pd.NaT


def _fetch_twse(start: dt.date, end: dt.date) -> pd.DataFrame:
    payload = get_json(
        TWSE_EXRIGHT_URL,
        {
            "startDate": start.strftime("%Y%m%d"),
            "endDate": end.strftime("%Y%m%d"),
            "response": "json",
        },
    )
    if str(payload.get("stat", "")).upper() != "OK" or not payload.get("data"):
        return pd.DataFrame(columns=EXRIGHT_COLS)

    fields = [str(f).strip() for f in payload["fields"]]
    i_date = fields.index("資料日期")
    i_code = fields.index("股票代號")
    i_kind = fields.index("權/息") if "權/息" in fields else None

    rows = [
        (
            str(r[i_code]).strip(),
            _roc_to_date(r[i_date]),
            str(r[i_kind]).strip() if i_kind is not None else "",
        )
        for r in payload["data"]
    ]
    return pd.DataFrame(rows, columns=EXRIGHT_COLS)


def _fetch_tpex(start: dt.date, end: dt.date) -> pd.DataFrame:
    payload = get_json(
        TPEX_EXRIGHT_URL,
        {
            "startDate": start.strftime("%Y/%m/%d"),
            "endDate": end.strftime("%Y/%m/%d"),
            "response": "json",
        },
    )
    tables = payload.get("tables", [])
    if not tables or not tables[0].get("data"):
        return pd.DataFrame(columns=EXRIGHT_COLS)

    table = tables[0]
    fields = [str(f).strip() for f in table["fields"]]
    i_date = fields.index("除權息日期")
    i_code = fields.index("代號")
    i_kind = fields.index("權/息") if "權/息" in fields else None

    rows = [
        (
            str(r[i_code]).strip(),
            _roc_to_date(r[i_date]),
            str(r[i_kind]).strip() if i_kind is not None else "",
        )
        for r in table["data"]
    ]
    return pd.DataFrame(rows, columns=EXRIGHT_COLS)


def _fetch_twse_upcoming(start: dt.date, end: dt.date) -> pd.DataFrame:
    """上市除權除息「預告表」：尚未發生的除權息。無日期參數，回傳當前全部。"""
    payload = get_json(TWSE_UPCOMING_URL, {"response": "json"})
    if str(payload.get("stat", "")).upper() != "OK" or not payload.get("data"):
        return pd.DataFrame(columns=EXRIGHT_COLS)

    fields = [str(f).strip() for f in payload["fields"]]
    i_date = fields.index("除權除息日期")
    i_code = fields.index("股票代號")
    i_kind = fields.index("除權息") if "除權息" in fields else None

    rows = [
        (
            str(r[i_code]).strip(),
            _roc_to_date(r[i_date]),
            str(r[i_kind]).strip() if i_kind is not None else "",
        )
        for r in payload["data"]
    ]
    return pd.DataFrame(rows, columns=EXRIGHT_COLS)


def _fetch_tpex_upcoming(start: dt.date, end: dt.date) -> pd.DataFrame:
    """上櫃除權息預告（OpenAPI，回傳 JSON 陣列）。"""
    payload = get_json(TPEX_UPCOMING_URL, {})
    if not isinstance(payload, list) or not payload:
        return pd.DataFrame(columns=EXRIGHT_COLS)

    rows = [
        (
            str(item.get("SecuritiesCompanyCode", "")).strip(),
            _roc_to_date(item.get("ExRrightsExDividendDate", "")),
            str(item.get("ExRrightsExDividend", "")).strip(),
        )
        for item in payload
    ]
    return pd.DataFrame(rows, columns=EXRIGHT_COLS)


def load_exrights(start: dt.date, end: dt.date, *, allow_fetch: bool = True) -> pd.DataFrame:
    """取得區間內所有除權息事件（已發生 + 預告），回傳 code / ex_date / kind。

    結果表收錄已發生的除權息（用來判斷股價回撤是否含除息跳空），預告表則
    涵蓋即將除息者（用來提示搶息買盤可能墊高目前的融資餘額）。

    快取 key 含今日日期，讓預告表每天自動更新一次。
    抓取失敗時回傳空表（掃描仍可進行，只是少了標記）。
    """
    key = f"{start:%Y%m%d}_{end:%Y%m%d}_{dt.date.today():%Y%m%d}"
    cache_hit = _load_range_cache(key)
    if cache_hit is not None:
        return cache_hit
    if not allow_fetch:
        return pd.DataFrame(columns=EXRIGHT_COLS)

    sources = (
        ("上市已除權息", _fetch_twse),
        ("上櫃已除權息", _fetch_tpex),
        ("上市除權息預告", _fetch_twse_upcoming),
        ("上櫃除權息預告", _fetch_tpex_upcoming),
    )
    frames = []
    for name, fetch in sources:
        try:
            frames.append(fetch(start, end))
        except (FetchError, ValueError, KeyError, TypeError) as err:
            log.warning("%s資料抓取失敗：%s（將略過此來源的標記）", name, err)

    if not frames:
        return pd.DataFrame(columns=EXRIGHT_COLS)

    events = pd.concat(frames, ignore_index=True).dropna(subset=["ex_date"])

    # 預告表沒有日期參數，回傳的是「當前全部」預告，必須自行裁到查詢區間
    events = events[
        (events["ex_date"] >= pd.Timestamp(start)) & (events["ex_date"] <= pd.Timestamp(end))
    ]
    events = events.drop_duplicates(subset=["code", "ex_date"], ignore_index=True)

    _save_range_cache(key, events)
    return events


def _range_path(key: str):
    directory = cache.CACHE_DIR / "exrights"
    directory.mkdir(parents=True, exist_ok=True)
    return directory / f"{key}.parquet"


def _load_range_cache(key: str) -> pd.DataFrame | None:
    path = _range_path(key)
    if not path.exists():
        return None
    try:
        return pd.read_parquet(path)
    except Exception:
        path.unlink(missing_ok=True)
        return None


def _save_range_cache(key: str, events: pd.DataFrame) -> None:
    path = _range_path(key)
    tmp = path.with_suffix(".parquet.tmp")
    events.to_parquet(tmp, index=False)
    tmp.replace(path)


def annotate(result: pd.DataFrame, events: pd.DataFrame) -> pd.DataFrame:
    """加上 ex_div_date：只標記**落在股價高點之後**的除權息。

    除權息之所以會讓數字失真，是因為收盤價未還原權息、當天會向下跳空。
    這個跳空唯有發生在「股價高點之後」，才會被計入股價回撤。高點之前的
    除權息對回撤沒有任何影響 —— 高點本身就是除息後的價格。

    這樣界定也讓 --exclude-exdiv 保持實用：若改成標記整段區間內的所有
    除權息，掃描一年時幾乎每一檔配息股都會中，清單會被清空。
    """
    out = result.copy()
    valid = events.dropna(subset=["ex_date"]) if not events.empty else events
    if valid.empty:
        out["ex_div_date"] = pd.NaT
        return out

    paired = out[["code", "price_peak_date"]].merge(
        valid[["code", "ex_date"]], on="code", how="inner"
    )
    # 股價高點之後的除權息才會汙染回撤；高點日缺漏時保守地一律保留
    relevant = paired[
        paired["price_peak_date"].isna() | (paired["ex_date"] > paired["price_peak_date"])
    ]
    if relevant.empty:
        out["ex_div_date"] = pd.NaT
        return out

    first = (
        relevant.groupby("code", as_index=False)["ex_date"]
        .min()
        .rename(columns={"ex_date": "ex_div_date"})
    )
    return out.merge(first, on="code", how="left")
