"""路徑、API 端點與預設參數。"""

from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT / "data"
CACHE_DIR = DATA_DIR / "cache"
OUT_DIR = ROOT / "out"

# 四個公開資料來源。上市(TWSE)與上櫃(TPEx)各需要「融資餘額」與「收盤價」兩個端點。
# 全部都是「單日、全市場」的快照，因此抓 N 個交易日只需要 4N 次請求，
# 而不是 1800 檔 × N 次。
TWSE_MARGIN_URL = "https://www.twse.com.tw/rwd/zh/marginTrading/MI_MARGN"
TWSE_PRICE_URL = "https://www.twse.com.tw/rwd/zh/afterTrading/MI_INDEX"
TPEX_MARGIN_URL = "https://www.tpex.org.tw/www/zh-tw/margin/balance"
TPEX_PRICE_URL = "https://www.tpex.org.tw/www/zh-tw/afterTrading/otc"

# 每個 host 兩次請求之間的最小間隔（秒）。證交所對於高頻請求會直接擋 IP，
# 這個值請勿隨意調小。
HOST_MIN_INTERVAL = {
    "www.twse.com.tw": 2.0,
    "www.tpex.org.tw": 1.0,
}
DEFAULT_MIN_INTERVAL = 2.0

REQUEST_TIMEOUT = 30
MAX_RETRIES = 4

USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/125.0 Safari/537.36"
)

# 預設回溯的日曆天數（約一年）。
DEFAULT_LOOKBACK_DAYS = 365

# 融資餘額高點低於這個張數的個股直接濾掉：張數太小時回撤百分比雜訊極大。
DEFAULT_MIN_PEAK_MARGIN = 100

SOURCES = ("twse_margin", "twse_price", "tpex_margin", "tpex_price")
