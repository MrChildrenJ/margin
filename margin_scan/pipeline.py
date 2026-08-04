"""抓取排程與面板組裝：把「每日全市場快照」堆成一張長表。"""

from __future__ import annotations

import datetime as dt
import logging
from concurrent.futures import ThreadPoolExecutor

import pandas as pd
from rich.progress import (
    BarColumn,
    MofNCompleteColumn,
    Progress,
    SpinnerColumn,
    TextColumn,
    TimeElapsedColumn,
    TimeRemainingColumn,
)

from . import cache
from .config import SOURCES
from .fetchers import FETCHERS, MARGIN_COLS, PRICE_COLS, SOURCE_HOST
from .http_client import FetchError

log = logging.getLogger(__name__)

MARKET_LABEL = {"twse": "上市", "tpex": "上櫃"}


def weekday_range(start: dt.date, end: dt.date) -> list[dt.date]:
    """start~end 之間的平日（週末必定休市，直接跳過不必打 API）。"""
    days, cur = [], start
    while cur <= end:
        if cur.weekday() < 5:
            days.append(cur)
        cur += dt.timedelta(days=1)
    return days


def _pending(days: list[dt.date], refresh_from: dt.date | None) -> list[tuple[str, dt.date]]:
    """列出還沒有快取（或被要求重抓）的 (來源, 日期)。"""
    jobs = []
    for source in SOURCES:
        for day in days:
            stale = refresh_from is not None and day >= refresh_from
            if stale or not cache.has(source, day):
                jobs.append((source, day))
    return jobs


def fetch_missing(days: list[dt.date], *, refresh_from: dt.date | None = None,
                  show_progress: bool = True) -> int:
    """把缺少的單日快照抓回來寫進快取，回傳失敗筆數。

    twse 與 tpex 屬於不同主機，因此以兩條執行緒並行；同一主機內仍是序列
    請求並套用節流。
    """
    jobs = _pending(days, refresh_from)
    if not jobs:
        return 0

    by_host: dict[str, list[tuple[str, dt.date]]] = {}
    for source, day in jobs:
        by_host.setdefault(SOURCE_HOST[source], []).append((source, day))

    failures = 0
    progress = Progress(
        SpinnerColumn(),
        TextColumn("[bold blue]下載每日快照"),
        BarColumn(),
        MofNCompleteColumn(),
        TimeElapsedColumn(),
        TextColumn("剩餘"),
        TimeRemainingColumn(),
        disable=not show_progress,
    )

    with progress:
        task = progress.add_task("fetch", total=len(jobs))

        def run(host_jobs: list[tuple[str, dt.date]]) -> int:
            local_failures = 0
            for source, day in host_jobs:
                try:
                    frame = FETCHERS[source](day)
                    cache.save(source, day, frame)
                except FetchError as err:
                    # 不寫快取，下次執行會自動重試這一天
                    log.error("%s %s 抓取失敗：%s", source, day, err)
                    local_failures += 1
                except Exception as err:  # 解析失敗等非預期狀況
                    log.error("%s %s 解析失敗：%s", source, day, err)
                    local_failures += 1
                finally:
                    progress.advance(task)
            return local_failures

        with ThreadPoolExecutor(max_workers=len(by_host)) as pool:
            for result in pool.map(run, by_host.values()):
                failures += result

    return failures


def _day_frame(day: dt.date, market: str) -> pd.DataFrame | None:
    """把單一市場、單一交易日的融資與收盤資料合併成一張表。"""
    margin = cache.load(f"{market}_margin", day)
    price = cache.load(f"{market}_price", day)
    if margin is None or price is None:
        return None
    if margin.empty and price.empty:
        return None  # 休市

    margin = margin[MARGIN_COLS] if not margin.empty else pd.DataFrame(columns=MARGIN_COLS)
    price = price[PRICE_COLS] if not price.empty else pd.DataFrame(columns=PRICE_COLS)

    # outer join：有些股票有收盤價但不得融資，反之亦然
    merged = margin.merge(price, on="code", how="outer", suffixes=("_m", "_p"))
    merged["name"] = merged["name_m"].fillna(merged["name_p"])
    merged = merged.drop(columns=["name_m", "name_p"])
    merged["date"] = pd.Timestamp(day)
    merged["market"] = MARKET_LABEL[market]
    return merged[["date", "code", "name", "market", "margin_balance", "close"]]


def build_panel(days: list[dt.date]) -> pd.DataFrame:
    """讀取快取並組成長表：date, code, name, market, margin_balance, close。"""
    frames = []
    for day in days:
        for market in ("twse", "tpex"):
            frame = _day_frame(day, market)
            if frame is not None and not frame.empty:
                frames.append(frame)

    if not frames:
        return pd.DataFrame(
            columns=["date", "code", "name", "market", "margin_balance", "close"]
        )

    panel = pd.concat(frames, ignore_index=True)
    panel["code"] = panel["code"].astype(str).str.strip()
    return panel.sort_values(["code", "date"], ignore_index=True)
