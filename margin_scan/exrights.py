"""除權息還原因子。

官方公告的收盤價**未還原權息**：除息當天股價會向下跳空一段股利金額。
若不還原，只要除權息落在股價高點之後，跌幅就會被灌大。

本模組取回每一次除權息的兩個還原倍數：

    price_factor = 除權息參考價 / 除權息前收盤價
        用來把除權息「之前」的股價乘上此值，使整段序列與現價同基準。
        對除息與除權都適用，因為參考價已同時反映配息與配股。

    share_factor = (除權息前收盤價 − 息值) / 除權息參考價
        配股會讓股數變多，融資「張數」同步放大，因此除權息之前的張數要
        乘上此值才能比較。純除息時為 1.0（股數不變）。

注意：融資餘額本身**不受**除權息制度影響 —— 「強制回補」只適用於融券。
以一年份資料對 1,394 筆除權息事件做事件研究，除權息日當天的融資餘額相對
25 個交易日前的變化，中位數僅 −1.6%、平均 +11.4%（高峰落在除權息前一日，
屬搶息買盤）。這裡調整張數純粹是因為「配股使股數改變」，與情緒無關。
"""

from __future__ import annotations

import datetime as dt
import logging
import re

import pandas as pd

from . import cache
from .http_client import FetchError, get_json

log = logging.getLogger(__name__)

TWSE_EXRIGHT_URL = "https://www.twse.com.tw/rwd/zh/exRight/TWT49U"
TPEX_EXRIGHT_URL = "https://www.tpex.org.tw/www/zh-tw/bulletin/exDailyQ"

EXRIGHT_COLS = ["code", "ex_date", "kind", "price_factor", "share_factor"]

# 還原倍數的合理範圍。超出範圍代表官方資料異常（或減資之類的特殊處理），
# 交給 analysis 的價格斷點偵測處理，這裡直接略過以免過度調整。
_MIN_FACTOR, _MAX_FACTOR = 0.5, 1.05


def _roc_to_date(text: str) -> pd.Timestamp:
    """民國日期 → 西元。支援 "114年06月02日"、"114/06/02"、"1150727"。"""
    raw = str(text).strip()
    digits = re.findall(r"\d+", raw)

    if len(digits) == 1 and len(digits[0]) in (6, 7):
        token = digits[0]
        year, month, day = int(token[:-4]), int(token[-4:-2]), int(token[-2:])
    elif len(digits) >= 3:
        year, month, day = int(digits[0]), int(digits[1]), int(digits[2])
    else:
        return pd.NaT

    if year < 1911:
        year += 1911
    try:
        return pd.Timestamp(year=year, month=month, day=day)
    except ValueError:
        return pd.NaT


def _num(value) -> float:
    text = str(value).strip().replace(",", "")
    text = re.sub(r"<[^>]*>", "", text)
    try:
        return float(text)
    except ValueError:
        return float("nan")


def _factors(pre: float, ref: float, cash: float | None) -> tuple[float, float]:
    """由前收盤價、參考價與息值算出價格與股數的還原倍數。"""
    if not (pre > 0 and ref > 0):
        return float("nan"), float("nan")

    price_factor = ref / pre
    if not (_MIN_FACTOR <= price_factor <= _MAX_FACTOR):
        return float("nan"), float("nan")

    if cash is None or pd.isna(cash):
        # 息值未知（證交所的「權息」同時配股配息，只公布權值+息值合計）。
        # 台股九成以上為純配息，因此保守地當作股數不變。
        share_factor = 1.0
    else:
        share_factor = (pre - cash) / ref
        if not (1.0 - 1e-9 <= share_factor <= 3.0):
            share_factor = 1.0  # 超出合理範圍視為純配息

    return price_factor, max(share_factor, 1.0)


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
    i_pre = fields.index("除權息前收盤價")
    i_ref = fields.index("除權息參考價")
    i_sum = fields.index("權值+息值")
    i_kind = fields.index("權/息")

    rows = []
    for r in payload["data"]:
        kind = str(r[i_kind]).strip()
        pre, ref = _num(r[i_pre]), _num(r[i_ref])
        # 證交所只公布「權值+息值」合計：純除息時該值即為息值，
        # 純除權時息值為 0，兩者混合（權息）則無從拆分。
        cash = {"息": _num(r[i_sum]), "權": 0.0}.get(kind)
        pf, sf = _factors(pre, ref, cash)
        rows.append((str(r[i_code]).strip(), _roc_to_date(r[i_date]), kind, pf, sf))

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
    i_pre = fields.index("除權息前收盤價")
    i_ref = fields.index("除權息參考價")
    i_kind = fields.index("權/息")
    i_cash = fields.index("息值")  # 櫃買有拆開公布，可精確算出配股倍數

    rows = []
    for r in table["data"]:
        pre, ref, cash = _num(r[i_pre]), _num(r[i_ref]), _num(r[i_cash])
        pf, sf = _factors(pre, ref, cash)
        rows.append(
            (
                str(r[i_code]).strip(),
                _roc_to_date(r[i_date]),
                str(r[i_kind]).strip(),
                pf,
                sf,
            )
        )

    return pd.DataFrame(rows, columns=EXRIGHT_COLS)


def load_exrights(start: dt.date, end: dt.date, *, allow_fetch: bool = True) -> pd.DataFrame:
    """取得區間內已發生的除權息與其還原倍數。

    只需要「已發生」的事件：尚未除息的個股，股價還沒跳空，不需要還原。
    整段區間只要 2 次請求，結果依區間快取。
    """
    key = f"{start:%Y%m%d}_{end:%Y%m%d}"
    cache_hit = _load_range_cache(key)
    if cache_hit is not None:
        return cache_hit
    if not allow_fetch:
        return pd.DataFrame(columns=EXRIGHT_COLS)

    frames = []
    for name, fetch in (("上市", _fetch_twse), ("上櫃", _fetch_tpex)):
        try:
            frames.append(fetch(start, end))
        except (FetchError, ValueError, KeyError, TypeError) as err:
            log.warning("%s除權息資料抓取失敗：%s（該市場將不還原權息）", name, err)

    if not frames:
        return pd.DataFrame(columns=EXRIGHT_COLS)

    events = pd.concat(frames, ignore_index=True)
    events = events.dropna(subset=["ex_date", "price_factor"])
    events = events[
        (events["ex_date"] >= pd.Timestamp(start)) & (events["ex_date"] <= pd.Timestamp(end))
    ]
    events = events.drop_duplicates(subset=["code", "ex_date"], ignore_index=True)

    _save_range_cache(key, events)
    return events


def by_code(events: pd.DataFrame) -> dict[str, list[tuple[pd.Timestamp, float, float]]]:
    """整理成 {代號: [(除權息日, 價格倍數, 股數倍數), ...]}，供還原計算使用。"""
    if events.empty:
        return {}
    mapping: dict[str, list[tuple[pd.Timestamp, float, float]]] = {}
    for row in events.itertuples(index=False):
        mapping.setdefault(row.code, []).append(
            (row.ex_date, float(row.price_factor), float(row.share_factor))
        )
    for codes in mapping.values():
        codes.sort()
    return mapping


def _range_path(key: str):
    directory = cache.CACHE_DIR / "exrights"
    directory.mkdir(parents=True, exist_ok=True)
    return directory / f"{key}.parquet"


def _load_range_cache(key: str) -> pd.DataFrame | None:
    path = _range_path(key)
    if not path.exists():
        return None
    try:
        frame = pd.read_parquet(path)
    except Exception:
        path.unlink(missing_ok=True)
        return None
    # 舊版快取沒有還原倍數欄位，直接作廢重抓
    if not set(EXRIGHT_COLS).issubset(frame.columns):
        path.unlink(missing_ok=True)
        return None
    return frame


def _save_range_cache(key: str, events: pd.DataFrame) -> None:
    path = _range_path(key)
    tmp = path.with_suffix(".parquet.tmp")
    events.to_parquet(tmp, index=False)
    tmp.replace(path)
