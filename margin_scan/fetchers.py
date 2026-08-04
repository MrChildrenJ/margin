"""把四個端點的原始 JSON 轉成統一結構的 DataFrame。

每個 fetch_* 函式的合約：
  * 回傳 DataFrame（該交易日全市場資料）
  * 回傳「空的 DataFrame」代表當天沒開市／官方無資料 —— 這個結果可以被快取
  * 網路或伺服器錯誤則丟出 FetchError —— 不可被快取
"""

from __future__ import annotations

import datetime as dt
import re

import pandas as pd

from .config import (
    TPEX_MARGIN_URL,
    TPEX_PRICE_URL,
    TWSE_MARGIN_URL,
    TWSE_PRICE_URL,
)
from .http_client import get_json

MARGIN_COLS = ["code", "name", "margin_balance"]
PRICE_COLS = ["code", "name", "close"]

_NA_TOKENS = {"", "-", "--", "---", "x", "X", "N/A", "null", "None"}


def to_num(value) -> float:
    """把 "10,351" / "--" / "" 這類欄位轉成 float，無法解析時回傳 NaN。"""
    if value is None:
        return float("nan")
    text = str(value).strip().replace(",", "").replace("+", "")
    if text in _NA_TOKENS:
        return float("nan")
    # 少數欄位會夾帶 HTML（例如漲跌欄），保險起見剝掉標籤
    text = re.sub(r"<[^>]*>", "", text).strip()
    if text in _NA_TOKENS:
        return float("nan")
    try:
        return float(text)
    except ValueError:
        return float("nan")


def _clean_code(value) -> str:
    return str(value).strip().replace("=", "").replace('"', "")


def _pick_table(tables: list[dict], *must_have: str) -> dict | None:
    """挑出欄位名稱同時含有「所有」指定關鍵字的那一張表。

    必須同時比對多個關鍵字：例如 MI_MARGN 回傳的第一張表是全市場信用交易
    統計，它也有「今日餘額」欄位，但沒有「代號」。
    """
    for table in tables:
        fields = [str(f).strip() for f in table.get("fields", [])]
        if all(any(key in f for f in fields) for key in must_have):
            return table
    return None


def _col_index(fields: list[str], *candidates: str) -> int:
    """依欄位「名稱」定位索引，避免官方調整欄位順序時整個壞掉。"""
    cleaned = [str(f).strip().replace(" ", "").replace("　", "") for f in fields]
    for cand in candidates:
        for idx, name in enumerate(cleaned):
            if name == cand:
                return idx
    for cand in candidates:
        for idx, name in enumerate(cleaned):
            if cand in name:
                return idx
    raise KeyError(f"找不到欄位 {candidates}，實際欄位：{cleaned}")


def _empty(cols: list[str]) -> pd.DataFrame:
    return pd.DataFrame({c: pd.Series(dtype="object" if c != cols[-1] else "float64") for c in cols})


# --------------------------------------------------------------------------
# 上市 TWSE
# --------------------------------------------------------------------------

def fetch_twse_margin(day: dt.date) -> pd.DataFrame:
    """上市個股融資餘額（單位：張）。"""
    payload = get_json(
        TWSE_MARGIN_URL,
        {"date": day.strftime("%Y%m%d"), "selectType": "ALL", "response": "json"},
    )
    if str(payload.get("stat", "")).upper() != "OK":
        return _empty(MARGIN_COLS)

    table = _pick_table(payload.get("tables", []), "代號", "今日餘額")
    if table is None or not table.get("data"):
        return _empty(MARGIN_COLS)

    fields = table["fields"]
    i_code = _col_index(fields, "代號", "股票代號")
    i_name = _col_index(fields, "名稱", "股票名稱")
    # 「今日餘額」在融資與融券區塊各出現一次，第一個（融資）才是我們要的
    i_bal = _col_index(fields, "今日餘額")

    rows = [
        (_clean_code(r[i_code]), str(r[i_name]).strip(), to_num(r[i_bal]))
        for r in table["data"]
        if len(r) > i_bal
    ]
    return pd.DataFrame(rows, columns=MARGIN_COLS)


def fetch_twse_price(day: dt.date) -> pd.DataFrame:
    """上市個股收盤價（未還原權息）。"""
    payload = get_json(
        TWSE_PRICE_URL,
        {"date": day.strftime("%Y%m%d"), "type": "ALLBUT0999", "response": "json"},
    )
    if str(payload.get("stat", "")).upper() != "OK":
        return _empty(PRICE_COLS)

    table = _pick_table(payload.get("tables", []), "證券代號", "收盤價")
    if table is None or not table.get("data"):
        return _empty(PRICE_COLS)

    fields = table["fields"]
    i_code = _col_index(fields, "證券代號")
    i_name = _col_index(fields, "證券名稱")
    i_close = _col_index(fields, "收盤價")

    rows = [
        (_clean_code(r[i_code]), str(r[i_name]).strip(), to_num(r[i_close]))
        for r in table["data"]
        if len(r) > i_close
    ]
    return pd.DataFrame(rows, columns=PRICE_COLS)


# --------------------------------------------------------------------------
# 上櫃 TPEx
# --------------------------------------------------------------------------

def fetch_tpex_margin(day: dt.date) -> pd.DataFrame:
    """上櫃個股融資餘額（單位：張）。"""
    payload = get_json(
        TPEX_MARGIN_URL,
        {"date": day.strftime("%Y/%m/%d"), "response": "json"},
    )
    tables = payload.get("tables", [])
    if not tables or not tables[0].get("data"):
        return _empty(MARGIN_COLS)

    table = tables[0]
    fields = table["fields"]
    i_code = _col_index(fields, "代號", "股票代號")
    i_name = _col_index(fields, "名稱", "股票名稱")
    i_bal = _col_index(fields, "資餘額")

    rows = [
        (_clean_code(r[i_code]), str(r[i_name]).strip(), to_num(r[i_bal]))
        for r in table["data"]
        if len(r) > i_bal
    ]
    return pd.DataFrame(rows, columns=MARGIN_COLS)


def fetch_tpex_price(day: dt.date) -> pd.DataFrame:
    """上櫃個股收盤價（未還原權息）。type=EW 為不含權證的一般上櫃股票。"""
    payload = get_json(
        TPEX_PRICE_URL,
        {"date": day.strftime("%Y/%m/%d"), "type": "EW", "id": "", "response": "json"},
    )
    tables = payload.get("tables", [])
    if not tables or not tables[0].get("data"):
        return _empty(PRICE_COLS)

    table = tables[0]
    fields = table["fields"]
    i_code = _col_index(fields, "代號", "股票代號")
    i_name = _col_index(fields, "名稱", "股票名稱")
    i_close = _col_index(fields, "收盤")

    rows = [
        (_clean_code(r[i_code]), str(r[i_name]).strip(), to_num(r[i_close]))
        for r in table["data"]
        if len(r) > i_close
    ]
    return pd.DataFrame(rows, columns=PRICE_COLS)


FETCHERS = {
    "twse_margin": fetch_twse_margin,
    "twse_price": fetch_twse_price,
    "tpex_margin": fetch_tpex_margin,
    "tpex_price": fetch_tpex_price,
}

# 兩個來源分屬不同 host，可以並行；同 host 內仍為序列 + 節流。
SOURCE_HOST = {
    "twse_margin": "twse",
    "twse_price": "twse",
    "tpex_margin": "tpex",
    "tpex_price": "tpex",
}
