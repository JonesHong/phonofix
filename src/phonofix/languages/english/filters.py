"""
英文 corrector：規則與過濾器

此模組包含：
- 受保護詞遮罩 (protection mask)
- token 邊界（避免短 alias 子字串誤命中）
- 上下文 keyword/exclude_when 判斷與加分距離

設計原則：
- 優先做「便宜 pruning」：先排除不可能/不應替換的區段，降低後續 similarity 計算成本
- 多數函式保持純函式風格（輸入 -> 輸出），方便單元測試與重用
"""

from __future__ import annotations

import re
from typing import Any

from phonofix.utils.aho_corasick import AhoCorasick


def should_exclude_by_context(*, exclude_when: list[str], context: str) -> bool:
    """檢查是否應根據上下文排除修正"""
    if not exclude_when:
        return False
    context_lower = context.lower()
    for condition in exclude_when:
        if condition.lower() in context_lower:
            return True
    return False


def has_required_keyword(*, keywords: list[str], context: str) -> bool:
    """檢查是否滿足關鍵字必要條件"""
    if not keywords:
        return True
    context_lower = context.lower()
    for kw in keywords:
        if kw.lower() in context_lower:
            return True
    return False


def check_context_bonus(
    *,
    full_text: str,
    start_idx: int,
    end_idx: int,
    keywords: list[str],
    window_size: int = 50,
) -> tuple[bool, float | None]:
    """
    檢查上下文關鍵字加分

    若在修正目標附近的視窗內發現相關關鍵字，則給予額外加分 (降低距離分數)。
    這有助於區分同音異義詞。

    window_size 預設較大（英文句子通常較長）。
    """
    if not keywords:
        return False, None

    ctx_start = max(0, start_idx - window_size)
    ctx_end = min(len(full_text), end_idx + window_size)
    context_text = full_text[ctx_start:ctx_end].lower()

    min_distance: float | None = None
    for kw in keywords:
        kw_lower = kw.lower()
        kw_idx = context_text.find(kw_lower)
        if kw_idx == -1:
            continue

        kw_abs_pos = ctx_start + kw_idx
        if kw_abs_pos < start_idx:
            distance = start_idx - (kw_abs_pos + len(kw))
        elif kw_abs_pos >= end_idx:
            distance = kw_abs_pos - end_idx
        else:
            distance = 0

        if min_distance is None or distance < min_distance:
            min_distance = float(distance)

    if min_distance is not None:
        return True, min_distance
    return False, None


def build_protection_mask(
    *,
    text: str,
    protected_terms: set[str],
    protected_matcher: AhoCorasick[str] | None,
) -> set[int]:
    """
    建立保護遮罩，標記不應被修正的區域 (受保護的詞彙)

    與中文策略一致：只要候選片段與任一 protected_terms 有重疊，就跳過。

    - 若有提供 `protected_matcher`（Aho-Corasick），用它做線性掃描找出所有 match span
    - 否則退回用 `re.finditer`，功能相同但在 protected_terms 很多時較慢
    """
    protected_indices: set[int] = set()
    if not protected_terms:
        return protected_indices

    if protected_matcher is None:
        # fallback（理論上不會走到）：避免初始化階段異常導致保護機制失效
        for protected_term in protected_terms:
            if not protected_term:
                continue
            for match in re.finditer(re.escape(protected_term), text):
                protected_indices.update(range(match.start(), match.end()))
        return protected_indices

    for start, end, _word, _value in protected_matcher.iter_matches(text):
        protected_indices.update(range(start, end))
    return protected_indices


def is_span_protected(*, start: int, end: int, protected_indices: set[int]) -> bool:
    """
    檢查 span 是否命中保護遮罩。

    Args:
        start: span 起點（含）
        end: span 終點（不含）
        protected_indices: 保護遮罩索引集合
    """
    for idx in range(start, end):
        if idx in protected_indices:
            return True
    return False


def token_boundaries(*, tokenizer: Any, text: str) -> set[int]:
    """
    取得 token 邊界集合，供 exact 匹配避免子字串誤擊

    例：term "Go" 的 alias "go" 不應在 "gopher" 中誤命中。

    邊界取自「整個字」而不是 `get_token_indices`：後者會把短的全大寫 token
    拆成逐字母（給 fuzzy 算 IPA 用），拿它當邊界會讓 "RAM" 在 "RAMP" 裡命中。

    分詞器會把尾端的 `.` `!` 併進 token（為了 Node.js / Go!），但句尾的
    "SDK." 裡那個句號不是字的一部分，所以去掉尾端 `.` `!` 之後的位置也算
    結尾邊界。`+` `#` 不放寬：C++ / C# 的尾符號是名字本身。
    """
    boundaries: set[int] = set()
    for start, end in tokenizer.get_word_indices(text):
        boundaries.add(start)
        boundaries.add(end)
        boundaries.add(start + len(text[start:end].rstrip(".!")))
    return boundaries
