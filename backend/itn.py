"""Local inverse text normalization and glossary span annotation.

Both functions are pure, standard-library only, and cheap enough for the
streaming preview hot path (well under a millisecond per call).
"""
from __future__ import annotations

import bisect
import re
from functools import lru_cache

__all__ = ["find_glossary_spans", "normalize_local_itn"]

HAN = r"[\u3400-\u9fff\uf900-\ufaff]"
# ASCII word characters only, so an English token may touch Chinese prose.
ASCII_WORD = r"[A-Za-z0-9_]"

CN_DIGITS = "零〇一二三四五六七八九两十百千"
CN_UNITS = {"十": 10, "百": 100, "千": 1000}
CN_VALUES = {
    "零": 0, "〇": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4,
    "五": 5, "六": 6, "七": 7, "八": 8, "九": 9,
}
# Product names spoken letter by letter keep their own casing.
SPELLED_NAMES = {
    "chatgpt": "ChatGPT", "ffmpeg": "FFmpeg", "github": "GitHub",
    "openai": "OpenAI", "pytorch": "PyTorch", "qwen": "Qwen",
}
# A numeral followed by one of these is a quantity, not a model number.
MEASURE_WORDS = "个套种天年月日号次条张只位份秒岁倍台件项名块款期页层"

SPELLED_LETTERS = re.compile(
    r"(?<![A-Za-z0-9])([A-Za-z])(?:[ \t]+([A-Za-z])){1,4}(?![A-Za-z0-9])")
SPOKEN_VERSION = re.compile(
    rf"(?<![A-Za-z0-9])([vV])[ \t]*([{CN_DIGITS}]+(?:点[{CN_DIGITS}]+)?)")
SPOKEN_MODEL_NUMBER = re.compile(
    rf"(?<![A-Za-z0-9])([A-Za-z][A-Za-z0-9]*)[ \t]*([{CN_DIGITS}]+)"
    rf"(?![{CN_DIGITS}])(?![ \t]*[{MEASURE_WORDS}])")
HAN_COMMA = re.compile(rf"(?<={HAN})[ \t]*,[ \t]*(?={HAN})")
EXTRA_SPACES = re.compile(r"[ \t]{2,}")


def _chinese_number(spoken: str) -> str:
    """Turn a spoken Chinese numeral into Arabic digits.

    ``四零七零`` is read digit by digit (``4070``); a run with a unit such as
    ``十七`` is read as a value (``17``).
    """
    if not any(unit in spoken for unit in CN_UNITS):
        return "".join(str(CN_VALUES[char]) for char in spoken)
    total = 0
    number = 0
    for char in spoken:
        if char in CN_UNITS:
            total += (number or 1) * CN_UNITS[char]
            number = 0
        else:
            number = number * 10 + CN_VALUES[char]
    return str(total + number)


def _version_text(spoken: str) -> str:
    return ".".join(_chinese_number(part) for part in spoken.split("点"))


def _restore_spelled_name(match: "re.Match[str]") -> str:
    letters = re.sub(r"[ \t]+", "", match.group(0)).lower()
    return SPELLED_NAMES.get(letters, letters.upper())


def _restore_model_number(match: "re.Match[str]") -> str:
    base = match.group(1)
    digits = _chinese_number(match.group(2))
    # Hardware model numbers stay readable: RTX四零七零 -> RTX 4070.
    if base.isupper() and len(digits) >= 3:
        return f"{base} {digits}"
    return base + digits


def normalize_local_itn(text: str) -> str:
    """Normalize Chinese speech recognition output without touching plain prose."""
    if not text:
        return text
    text = SPELLED_LETTERS.sub(_restore_spelled_name, text)
    text = SPOKEN_VERSION.sub(lambda match: "V" + _version_text(match.group(2)), text)
    text = SPOKEN_MODEL_NUMBER.sub(_restore_model_number, text)
    text = HAN_COMMA.sub("，", text)
    text = EXTRA_SPACES.sub(" ", text)
    return text.strip()


def _needs_boundary(char: str) -> bool:
    return bool(re.fullmatch(ASCII_WORD, char))


@lru_cache(maxsize=512)
def _term_pattern(term: str) -> "re.Pattern[str]":
    # English terms respect word boundaries; Chinese terms match exact substrings.
    left = rf"(?<!{ASCII_WORD})" if _needs_boundary(term[0]) else ""
    right = rf"(?!{ASCII_WORD})" if _needs_boundary(term[-1]) else ""
    return re.compile(left + re.escape(term) + right, re.IGNORECASE)


def find_glossary_spans(
    text: str, terms: list[str] | tuple[str, ...]
) -> list[tuple[int, int]]:
    """Return non-overlapping ``(start, end)`` hits of ``terms`` in ``text``.

    English terms match case-insensitively on word boundaries, Chinese terms
    match as exact substrings, and the longest term wins an overlap.
    """
    if not text or not terms:
        return []
    unique: set[tuple[int, int]] = set()
    for term in terms:
        if not isinstance(term, str):
            continue
        term = term.strip()
        if not term:
            continue
        for match in _term_pattern(term).finditer(text):
            unique.add(match.span())
    # Longest match first, earlier start breaking a tie; then greedily keep
    # spans that do not overlap anything already accepted.
    accepted: list[tuple[int, int]] = []
    for start, end in sorted(unique, key=lambda span: (span[0] - span[1], span[0])):
        index = bisect.bisect_left(accepted, (start, end))
        behind = accepted[index - 1] if index else None
        ahead = accepted[index] if index < len(accepted) else None
        if behind is not None and behind[1] > start:
            continue
        if ahead is not None and ahead[0] < end:
            continue
        accepted.insert(index, (start, end))
    return accepted
