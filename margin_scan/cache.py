"""單日快照的本機 parquet 快取。

每個 (來源, 日期) 存成一個檔案。非交易日會存成 0 列的檔案，
下次就不會再打一次 API。網路錯誤不會寫入快取，所以可以安全地重跑。
"""

from __future__ import annotations

import datetime as dt

import pandas as pd

from .config import CACHE_DIR


def _path(source: str, day: dt.date):
    directory = CACHE_DIR / source
    directory.mkdir(parents=True, exist_ok=True)
    return directory / f"{day:%Y%m%d}.parquet"


def has(source: str, day: dt.date) -> bool:
    return _path(source, day).exists()


def load(source: str, day: dt.date) -> pd.DataFrame | None:
    path = _path(source, day)
    if not path.exists():
        return None
    try:
        return pd.read_parquet(path)
    except Exception:
        # 快取毀損（例如寫入中被中斷）就當作沒有，重抓一次
        path.unlink(missing_ok=True)
        return None


def save(source: str, day: dt.date, frame: pd.DataFrame) -> None:
    path = _path(source, day)
    tmp = path.with_suffix(".parquet.tmp")
    frame.to_parquet(tmp, index=False)
    tmp.replace(path)  # 原子性替換，避免半寫入的檔案
