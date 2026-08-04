"""帶有 per-host 節流與重試的 HTTP 客戶端。"""

from __future__ import annotations

import logging
import random
import threading
import time
from urllib.parse import urlparse

import requests

from .config import (
    DEFAULT_MIN_INTERVAL,
    HOST_MIN_INTERVAL,
    MAX_RETRIES,
    REQUEST_TIMEOUT,
    USER_AGENT,
)

log = logging.getLogger(__name__)


class _HostThrottle:
    """確保同一個 host 的連續請求至少間隔 N 秒（跨執行緒安全）。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._next_allowed: dict[str, float] = {}

    def wait(self, host: str) -> None:
        interval = HOST_MIN_INTERVAL.get(host, DEFAULT_MIN_INTERVAL)
        with self._lock:
            now = time.monotonic()
            earliest = self._next_allowed.get(host, 0.0)
            sleep_for = max(0.0, earliest - now)
            self._next_allowed[host] = max(now, earliest) + interval
        if sleep_for > 0:
            time.sleep(sleep_for)


_throttle = _HostThrottle()
_local = threading.local()


def _session() -> requests.Session:
    """每個執行緒各自持有一個 Session（requests.Session 並非執行緒安全）。"""
    sess = getattr(_local, "session", None)
    if sess is None:
        sess = requests.Session()
        sess.headers.update(
            {
                "User-Agent": USER_AGENT,
                "Accept": "application/json, text/plain, */*",
                "Accept-Language": "zh-TW,zh;q=0.9,en;q=0.8",
            }
        )
        _local.session = sess
    return sess


class FetchError(RuntimeError):
    """網路層／伺服器端錯誤（與「當天沒開市」不同，不應該被快取）。"""


def get_json(url: str, params: dict[str, str]) -> dict:
    """送出 GET 並回傳 JSON，失敗時以指數退避重試。"""
    host = urlparse(url).netloc
    last_err: Exception | None = None

    for attempt in range(1, MAX_RETRIES + 1):
        _throttle.wait(host)
        try:
            resp = _session().get(url, params=params, timeout=REQUEST_TIMEOUT)
            if resp.status_code in (429, 500, 502, 503, 504):
                raise FetchError(f"HTTP {resp.status_code} from {host}")
            resp.raise_for_status()
            return resp.json()
        except (requests.RequestException, ValueError, FetchError) as err:
            last_err = err
            if attempt == MAX_RETRIES:
                break
            backoff = 2.0 * (2 ** (attempt - 1)) + random.uniform(0, 1.0)
            log.warning(
                "請求失敗 (%s/%s) %s %s：%s，%.1fs 後重試",
                attempt,
                MAX_RETRIES,
                url,
                params.get("date", ""),
                err,
                backoff,
            )
            time.sleep(backoff)

    raise FetchError(f"{url} {params} 重試 {MAX_RETRIES} 次仍失敗：{last_err}")
