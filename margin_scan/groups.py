"""自選股群組（watchlist）。

以 JSON 儲存於專案根目錄的 groups.json，格式刻意保持扁平，方便手動編輯：

    {
      "group1": ["2330", "2454"],
      "半導體": ["2330", "2303", "3711"]
    }

放在根目錄而非 data/ 之下，是因為 data/ 已被 .gitignore 排除，而自選股
清單是使用者的設定，通常會希望保留或納入版控。
"""

from __future__ import annotations

import json
import re

from .config import ROOT

GROUPS_PATH = ROOT / "groups.json"

# 股票代號：4 位數字（一般個股）或含英文後綴（ETF、債券 ETF，如 00679B、00400A）
_CODE_PATTERN = re.compile(r"^[0-9]{4,6}[A-Z]?$")


class GroupError(ValueError):
    """群組操作失敗（名稱不存在、代號格式錯誤等）。"""


def normalize_code(code: str) -> str:
    return str(code).strip().upper()


def validate_code(code: str) -> str:
    norm = normalize_code(code)
    if not _CODE_PATTERN.match(norm):
        raise GroupError(f"「{code}」不像有效的股票代號（例如 2330、00679B）")
    return norm


def load_groups() -> dict[str, list[str]]:
    if not GROUPS_PATH.exists():
        return {}
    try:
        raw = json.loads(GROUPS_PATH.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError) as err:
        raise GroupError(f"讀取 {GROUPS_PATH.name} 失敗：{err}") from err

    if not isinstance(raw, dict):
        raise GroupError(f"{GROUPS_PATH.name} 格式錯誤：最外層必須是物件")

    groups: dict[str, list[str]] = {}
    for name, codes in raw.items():
        if not isinstance(codes, list):
            raise GroupError(f"群組「{name}」的內容必須是陣列")
        groups[str(name)] = [normalize_code(c) for c in codes]
    return groups


def save_groups(groups: dict[str, list[str]]) -> None:
    ordered = {name: groups[name] for name in sorted(groups)}
    tmp = GROUPS_PATH.with_suffix(".json.tmp")
    tmp.write_text(
        json.dumps(ordered, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    tmp.replace(GROUPS_PATH)  # 原子性替換，避免寫入中斷損毀清單


def add_to_group(name: str, codes: list[str]) -> tuple[list[str], list[str]]:
    """把代號加入群組（不存在則建立）。回傳 (新增的, 已存在的)。"""
    name = name.strip()
    if not name:
        raise GroupError("群組名稱不可為空")

    groups = load_groups()
    existing = groups.get(name, [])
    added, duplicated = [], []

    for code in codes:
        norm = validate_code(code)
        if norm in existing:
            duplicated.append(norm)
        else:
            existing.append(norm)
            added.append(norm)

    groups[name] = existing
    save_groups(groups)
    return added, duplicated


def remove_from_group(name: str, codes: list[str]) -> tuple[list[str], list[str]]:
    """從群組移除代號。回傳 (移除的, 原本就不在裡面的)。"""
    groups = load_groups()
    if name not in groups:
        raise GroupError(f"群組「{name}」不存在")

    existing = groups[name]
    removed, missing = [], []
    for code in codes:
        norm = normalize_code(code)
        if norm in existing:
            existing.remove(norm)
            removed.append(norm)
        else:
            missing.append(norm)

    groups[name] = existing
    save_groups(groups)
    return removed, missing


def delete_group(name: str) -> int:
    """刪除整個群組，回傳原本的代號數量。"""
    groups = load_groups()
    if name not in groups:
        raise GroupError(f"群組「{name}」不存在")
    count = len(groups.pop(name))
    save_groups(groups)
    return count


def resolve(names: list[str]) -> list[str]:
    """把一或多個群組名稱展開成去重後的代號清單（保留加入順序）。"""
    groups = load_groups()
    if not groups:
        raise GroupError(
            f"尚未建立任何群組。請先執行：\n"
            f"  python main.py --group-add group1 2330 2454"
        )

    resolved: list[str] = []
    for name in names:
        if name not in groups:
            available = "、".join(sorted(groups)) or "（無）"
            raise GroupError(f"群組「{name}」不存在。目前可用：{available}")
        for code in groups[name]:
            if code not in resolved:
                resolved.append(code)

    if not resolved:
        raise GroupError(f"群組「{'、'.join(names)}」是空的，請先用 --group-add 加入股票")
    return resolved
