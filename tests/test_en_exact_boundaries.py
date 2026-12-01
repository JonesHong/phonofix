"""英文 exact 比對的 token 邊界 —— 句尾標點與全大寫縮寫。

兩個實際踩到的缺陷（TTS 前處理，`mode="exact"`）：

- alias 後面緊接 ASCII `.` 或 `!` 時不命中（"Use the SDK." 原樣返回）。分詞器
  為了保住 `Node.js` / `Go!` 會把尾端的 `.` `!` 併進 token，exact 的邊界檢查
  於是只認得 `SDK.` 的結尾、不認得 `SDK` 的結尾。
- 五個字母以內的全大寫 token 會被拆成逐字母（給 fuzzy 算 IPA 用），拆出來的
  每個位置都被當成邊界，`RAM` 因此在 `RAMP` 裡命中。
"""

import pytest


def _corrector(table):
    from phonofix import EnglishEngine

    return EnglishEngine(enable_surface_variants=False).create_corrector(table)


@pytest.fixture(scope="module")
def acronyms():
    return _corrector({"ram": ["RAM"], "S D K": ["SDK"], "B M twenty five": ["BM25"]})


@pytest.mark.parametrize(
    "text,expected",
    [
        ("Use the SDK.", "Use the S D K."),
        ("Use the SDK!", "Use the S D K!"),
        ("Use the SDK...", "Use the S D K..."),
        ("Really, the SDK?!", "Really, the S D K?!"),
        ("We ranked results with BM25.", "We ranked results with B M twenty five."),
        ("不夠 RAM.", "不夠 ram."),
        ("不夠 RAM!", "不夠 ram!"),
        ("RAM. SDK. RAM!", "ram. S D K. ram!"),
    ],
)
def test_alias_followed_by_ascii_period_or_bang_matches(acronyms, text, expected):
    assert acronyms.correct(text, mode="exact") == expected


@pytest.mark.parametrize(
    "text,expected",
    [
        ("Use the SDK?", "Use the S D K?"),
        ("The SDK, the CLI", "The S D K, the CLI"),
        ("用 SDK。", "用 S D K。"),
        ("Use the SDK", "Use the S D K"),
    ],
)
def test_punctuation_that_already_worked_still_works(acronyms, text, expected):
    assert acronyms.correct(text, mode="exact") == expected


def test_dot_inside_a_token_or_number_is_not_a_boundary():
    # 每個 alias 都是某個含點 token 的一段；任何一條命中都代表點被當成邊界了
    c = _corrector(
        {"THREE": ["3"], "FIVE": ["5"], "NODE": ["Node"], "JAY": ["js"], "VEE": ["v1"], "EE": ["e"]}
    )
    text = "3.5 Node.js v1.2 e.g. ok"
    assert c.correct(text, mode="exact") == text


def test_alias_that_itself_contains_dots_still_matches_whole():
    c = _corrector({"node": ["Node.js"], "for example": ["e.g."], "three and a half": ["3.5"]})
    assert c.correct("Use Node.js, e.g. 3.5 times", mode="exact") == (
        "Use node, for example three and a half times"
    )
    # 句尾：token 自己的點留在 alias 裡，句號留在原文
    assert c.correct("We use Node.js.", mode="exact") == "We use node."
    assert c.correct("It took 3.5.", mode="exact") == "It took three and a half."


def test_trailing_plus_and_hash_are_part_of_the_token_not_a_boundary():
    # 只放寬 . 和 !：C++ / C# / F# 的尾符號是名字的一部分
    c = _corrector({"see": ["C"], "eff": ["F"]})
    for text in ("C++ is old", "I write C# and F#", "C++."):
        assert c.correct(text, mode="exact") == text
    assert c.correct("Plain C. Plain F!", mode="exact") == "Plain see. Plain eff!"


@pytest.mark.parametrize("text", ["加速到 RAMP", "RAMP up", "RAMPS", "CRAM", "DRAMA", "SDKS"])
def test_alias_inside_short_all_caps_token_is_left_alone(acronyms, text):
    assert acronyms.correct(text, mode="exact") == text


def test_all_caps_alias_as_its_own_token_still_matches(acronyms):
    assert acronyms.correct("RAMP 之後 RAM 就滿了", mode="exact") == "RAMP 之後 ram 就滿了"
    assert acronyms.correct("RAM", mode="exact") == "ram"
