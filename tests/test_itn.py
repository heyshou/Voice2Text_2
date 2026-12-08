"""Unit tests for the local ITN module and glossary span annotation."""
import time

import pytest

from backend.itn import find_glossary_spans, normalize_local_itn


@pytest.mark.parametrize(("raw", "expected"), [
    ("r t x", "RTX"),
    ("g p u", "GPU"),
    ("c p u", "CPU"),
    ("a p i", "API"),
    ("q w e n", "Qwen"),
    ("用 r t x 显卡跑模型", "用 RTX 显卡跑模型"),
    ("r  t   x", "RTX"),
    ("g p u 和 c p u 都在跑", "GPU 和 CPU 都在跑"),
])
def test_normalize_merges_spelled_letters(raw, expected):
    assert normalize_local_itn(raw) == expected


@pytest.mark.parametrize(("raw", "expected"), [
    ("Voice to text", "Voice to text"),
    ("use the api key", "use the api key"),
    ("i am here", "i am here"),
    ("a", "a"),
    ("GPU 和 CPU 都够用", "GPU 和 CPU 都够用"),
])
def test_normalize_keeps_normal_english_spacing(raw, expected):
    assert normalize_local_itn(raw) == expected


@pytest.mark.parametrize(("raw", "expected"), [
    ("v十七", "V17"),
    ("V 十七", "V17"),
    ("V  十七", "V17"),
    ("v二点二", "V2.2"),
    ("V 二点二", "V2.2"),
    ("升级到 v十六 了", "升级到 V16 了"),
    ("v1.0", "v1.0"),
])
def test_normalize_speaks_versions(raw, expected):
    assert normalize_local_itn(raw) == expected


@pytest.mark.parametrize(("raw", "expected"), [
    ("r t x四零七零", "RTX 4070"),
    ("RTX 四零七零", "RTX 4070"),
    ("q w e n三", "Qwen3"),
    ("Qwen 三", "Qwen3"),
    ("GPT 四", "GPT4"),
    ("RTX四零七零 显卡很稳", "RTX 4070 显卡很稳"),
])
def test_normalize_speaks_model_numbers(raw, expected):
    assert normalize_local_itn(raw) == expected


@pytest.mark.parametrize("text", [
    "今天晚上三套离线语音",
    "第一",
    "三套离线语音",
    "他今年十七岁",
    "一七八九一",
    "我们做了三套系统没有卡顿",
    "千问三很好用",
])
def test_normalize_never_touches_plain_chinese(text):
    assert normalize_local_itn(text) == text


@pytest.mark.parametrize(("raw", "expected"), [
    ("GPT 四个模型", "GPT 四个模型"),
    ("Qwen 三 个", "Qwen 三 个"),
])
def test_normalize_keeps_quantities_after_english_words(raw, expected):
    assert normalize_local_itn(raw) == expected


@pytest.mark.parametrize(("raw", "expected"), [
    ("你好,世界", "你好，世界"),
    ("你好 , 世界", "你好，世界"),
    ("你好  世界", "你好 世界"),
    ("  你好 世界  ", "你好 世界"),
    ("1,000 个", "1,000 个"),
    ("a, b 和 c", "a, b 和 c"),
])
def test_normalize_cleans_punctuation_and_spaces(raw, expected):
    assert normalize_local_itn(raw) == expected


def test_normalize_handles_combined_sentence():
    raw = "你好,今天用 v十七 和 r t x四零七零 跑 q w e n三 很稳"
    assert normalize_local_itn(raw) == "你好，今天用 V17 和 RTX 4070 跑 Qwen3 很稳"


@pytest.mark.parametrize("text", [
    "你好，今天用 V17 和 RTX 4070 跑 Qwen3 很稳",
    "Voice to text 效果不错",
    "今天晚上三套离线语音",
])
def test_normalize_is_idempotent(text):
    assert normalize_local_itn(normalize_local_itn(text)) == normalize_local_itn(text)


def test_normalize_empty_input():
    assert normalize_local_itn("") == ""


def test_glossary_spans_ascending_non_overlapping():
    text = "Qwen3 和 GPT 都支持向量数据库"
    assert find_glossary_spans(text, ["Qwen3", "GPT", "向量数据库"]) == [
        (0, 5), (8, 11), (15, 20)]


def test_glossary_spans_case_insensitive_and_digit_boundary():
    text = "用 qwen 和 QWEN3"
    assert find_glossary_spans(text, ["Qwen"]) == [(2, 6)]


def test_glossary_spans_english_word_boundary():
    text = "email me 我的 AI 助手"
    assert find_glossary_spans(text, ["ai"]) == [(12, 14)]


def test_glossary_spans_does_not_match_inside_identifier():
    text = "my_gpu 和 GPU 算力"
    assert find_glossary_spans(text, ["gpu"]) == [(9, 12)]


def test_glossary_spans_english_term_may_touch_chinese():
    assert find_glossary_spans("GPU算力", ["GPU"]) == [(0, 3)]


def test_glossary_spans_longest_term_wins_overlap():
    text = "扩展卡尔曼滤波很好"
    assert find_glossary_spans(text, ["卡尔曼滤波", "扩展卡尔曼滤波"]) == [(0, 7)]
    assert find_glossary_spans(text, ["扩展卡尔曼滤波", "卡尔曼滤波"]) == [(0, 7)]


def test_glossary_spans_chinese_exact_substring():
    text = "语音识别和语音合成"
    assert find_glossary_spans(text, ["语音合成"]) == [(5, 9)]


def test_glossary_spans_mixed_term_with_digits():
    text = "rtx 4070显卡很稳"
    assert find_glossary_spans(text, ["RTX 4070"]) == [(0, 8)]


def test_glossary_spans_same_length_prefers_earlier_start():
    assert find_glossary_spans("卡尔曼滤波", ["卡尔曼", "尔曼滤"]) == [(0, 3)]


@pytest.mark.parametrize(("text", "terms", "expected"), [
    ("AI 模型", ["", "   "], []),
    ("AI 模型", ["AI", ""], [(0, 2)]),
    ("AI 模型", [], []),
    ("", ["AI"], []),
    ("只有中文", ["AI"], []),
    ("GPT 很好", ("gpt",), [(0, 3)]),
    ("AI 和 ai", ["AI", "AI", "ai"], [(0, 2), (5, 7)]),
])
def test_glossary_spans_edge_cases(text, terms, expected):
    assert find_glossary_spans(text, terms) == expected


def test_glossary_spans_invariants():
    text = "先装 CUDA,再用 Qwen3 调向量数据库,最后跑 RTX 4070 推理"
    terms = ["CUDA", "Qwen3", "Qwen", "向量数据库", "RTX 4070", "3080"]
    spans = find_glossary_spans(text, terms)
    assert spans
    assert spans == sorted(spans)
    for index, (start, end) in enumerate(spans):
        assert 0 <= start < end <= len(text)
        if index:
            assert spans[index - 1][1] <= start
    assert [text[start:end] for start, end in spans] == [
        "CUDA", "Qwen3", "向量数据库", "RTX 4070"]


def test_glossary_spans_accepts_duplicate_terms_without_duplicate_spans():
    text = "Qwen 和 Qwen"
    assert find_glossary_spans(text, ["Qwen", "qwen", "QWEN"]) == [(0, 4), (7, 11)]


def _fastest_milliseconds(function, *args, repeat=20):
    function(*args)  # warm the compiled patterns and the term cache
    best = float("inf")
    for _ in range(repeat):
        started = time.perf_counter()
        function(*args)
        best = min(best, time.perf_counter() - started)
    return best * 1000


def test_local_itn_stays_fast():
    text = "今天用 r t x四零七零 和 q w e n三 跑推理,速度很快"
    assert _fastest_milliseconds(normalize_local_itn, text) < 1.0


def test_glossary_spans_stay_fast():
    text = "今天用 r t x四零七零 跑 q w e n三,向量数据库和语音识别都很稳"
    terms = ["Qwen3", "RTX 4070", "向量数据库", "语音识别", "CUDA", "GPU", "API"]
    assert _fastest_milliseconds(find_glossary_spans, text, terms) < 1.0
