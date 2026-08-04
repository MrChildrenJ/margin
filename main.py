"""台股融資餘額 / 股價 高點回撤掃描器 —— 進入點。

用法：
    python main.py --help
"""

import sys

from margin_scan.cli import main

if __name__ == "__main__":
    sys.exit(main())
