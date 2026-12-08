import shutil
from io import BytesIO
from pathlib import Path

from PIL import Image
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject
import pytest

from backend import glossary, storage
from backend.glossary import Glossary, correct, extract_terms


ROOT = Path(__file__).resolve().parents[1]
# 公开仓库不携带个人词典：种子词库仅作为测试夹具存在。
SEED = ROOT / "tests/seed_glossary.yaml"


def pdf_with_pages(*pages):
    writer = PdfWriter()
    for text in pages:
        page = writer.add_blank_page(width=240, height=120)
        if text is None:
            continue
        font = DictionaryObject({
            NameObject("/Type"): NameObject("/Font"),
            NameObject("/Subtype"): NameObject("/Type1"),
            NameObject("/BaseFont"): NameObject("/Helvetica"),
        })
        page[NameObject("/Resources")] = DictionaryObject({
            NameObject("/Font"): DictionaryObject({NameObject("/F1"): font}),
        })
        stream = DecodedStreamObject()
        stream.set_data(f"BT /F1 12 Tf 10 60 Td ({text}) Tj ET".encode("ascii"))
        page.replace_contents(stream)
    data = BytesIO()
    writer.write(data)
    return data.getvalue()


def test_pdf_text_threshold_preserves_text_without_ocr(monkeypatch):
    def unexpected_ocr(*args):
        pytest.fail("A page with 20 non-whitespace characters must use its text layer")

    monkeypatch.setattr(glossary, "_ocr_pdf_page", unexpected_ocr)
    text = "ABCD EFGH IJKL MNOP QRST"
    assert glossary.read_uploaded_file_text("text.PDF", pdf_with_pages(text)).strip() == text


def test_pdf_render_ocr_cap_counts_failures_and_preserves_later_text(monkeypatch):
    sizes = []

    def ocr(image):
        sizes.append(image.size)
        if len(sizes) == 1:
            raise RuntimeError("A failed OCR attempt still counts")
        return "ScanTerm"

    monkeypatch.setattr(glossary, "_ocr_image", ocr)
    text = "ABCD EFGH IJKL MNOP QRST"
    payload = pdf_with_pages("A B C D E F G H I J K L M N O P Q R S", *([None] * 16), text)
    result = glossary.read_uploaded_file_text("scans.pdf", payload)
    assert sizes == [(600, 300)] * 15
    assert result.count("ScanTerm") == 14
    assert result.startswith("A B C D")
    assert result.strip().endswith(text)


def test_image_only_pdf_renders_embedded_scan(monkeypatch):
    def ocr(image):
        assert image.convert("RGB").getpixel((20, 20)) == (0, 0, 0)
        return "ScannedPage"

    monkeypatch.setattr(glossary, "_ocr_image", ocr)
    data = BytesIO()
    Image.new("RGB", (64, 32), "black").save(data, "PDF")
    assert glossary.read_uploaded_file_text("scan.pdf", data.getvalue()) == "ScannedPage"


@pytest.mark.parametrize(("extension", "format"), [
    ("png", "PNG"), ("jpg", "JPEG"), ("jpeg", "JPEG"), ("bmp", "BMP"), ("webp", "WEBP"),
])
def test_image_upload_uses_pillow_and_ocr(monkeypatch, extension, format):
    def ocr(image):
        assert image.size == (64, 32)
        return "ImageTerm"

    monkeypatch.setattr(glossary, "_ocr_image", ocr)
    data = BytesIO()
    Image.new("RGB", (64, 32), "white").save(data, format)
    assert glossary.read_uploaded_file_text(f"photo.{extension}", data.getvalue()) == "ImageTerm"


def test_corrupt_pdf_skips_gracefully():
    assert glossary.read_uploaded_file_text("broken.pdf", b"%PDF-1.7\nbroken") is None


@pytest.fixture
def layered_glossary(tmp_path):
    shutil.copyfile(ROOT / "config/builtin_vocab.yaml", tmp_path / "builtin_vocab.yaml")
    return Glossary(tmp_path / "glossary.yaml")


def test_builtin_vocabulary_and_aliases(layered_glossary):
    user, _, words, _ = layered_glossary.correction_snapshot()
    assert user.hotwords == user.replacements == []
    assert 180 <= len(words) == len(set(map(str.casefold, words))) <= 220
    for raw, expected in (
        ("deep seek，post gresql，huging face", "DeepSeek，PostgreSQL，Hugging Face"),
        ("向量数据酷，分布是计算，信皂比", "向量数据库，分布式计算，信噪比"),
        ("node js、r a g", "Node.js、RAG"),
        ("克劳德、低普西克、迪普西克、派托奇、道克、库伯内蒂斯、杰米尼、欧拉马、兰链",
         "Claude、DeepSeek、DeepSeek、PyTorch、Docker、Kubernetes、Gemini、Ollama、LangChain"),
        (" Cloud. ", " Claude. "),
    ):
        result, edits = layered_glossary.correct(raw)
        assert result == expected
        assert edits


def test_user_priority_across_exact_alias_and_fuzzy_paths(layered_glossary):
    layered_glossary.save({
        "hotwords": ["克劳德", "低普西刻", "分布士", "DeepSeak", "Hugging Faces", "Cloud", "Node JS", "OLLAMA"],
        "replacements": [
            {"wrong": ["道克"], "right": "私有容器", "case_insensitive": False},
            {"wrong": ["模型"], "right": "杰米尼", "case_insensitive": False},
        ],
    })
    raw = "克劳德、低普西克、分布是、deep seek、huging faces、道克、模型、Node JS、欧拉马"
    expected = "克劳德、低普西刻、分布士、DeepSeak、Hugging Faces、私有容器、杰米尼、Node JS、OLLAMA"
    assert layered_glossary.correct(raw)[0] == expected
    assert layered_glossary.correct("Cloud") == ("Cloud", [])


@pytest.mark.parametrize("raw", [
    "We went to the park after a lovely lunch.",
    "Please remind me to buy milk after work.",
    "She reads a book before going to sleep.",
    "Can we meet on Friday? I have dinner plans.",
    "I had a prompt reply from my agent.",
    "The blender is on the counter and the cargo arrived yesterday.",
    "Claud is my neighbor. The docket is ready for tomorrow.",
    "They united the two groups. She saw a unicorn in the book.",
    "The agents blended the paint and cleaned their blenders.",
    "Cloud cover will increase tomorrow.",
    "I backed up my pictures to the Cloud.",
    "The cloud looks like a rabbit.",
    "我们今天下午一起去超市买点水果吧。",
    "她说晚上下雨，出门记得带伞。",
    "你知道克服困难需要多大的勇气吗？",
    "今天很晚了，有什么事情明天再说。",
    "请把盘子放在桌上，饭马上就好。",
    "最近几天天气不错，我们要不要出去走走？",
    "我想点一杯冰咖啡，不加糖。",
    "路上注意安全，到家以后给我打个电话。",
    "座位分布是这样的，请往这边走。",
    "我刚从银行回来，顺路买了一些菜。 Can you help me with these bags?",
])
def test_builtin_leaves_everyday_sentences_alone(layered_glossary, raw):
    assert layered_glossary.correct(raw) == (raw, [])


def test_seed_mixed_language_boundaries_and_case():
    glossary = Glossary(SEED)
    _, rules = glossary.snapshot()
    raw = "帮我用奥卡叫科德克斯查一下优大步留比，codex和Codex、CodexCLI、mycodex、锚点Anchor、anchor、ANCHOR"
    result, changes = correct(raw, rules)
    assert result == "帮我用Orca叫Codex查一下UWB，Codex和Codex、CodexCLI、mycodex、Anchor、Anchor、ANCHOR"
    assert changes == [
        {"from": "奥卡", "to": "Orca"},
        {"from": "科德克斯", "to": "Codex"},
        {"from": "codex", "to": "Codex"},
        {"from": "优大步留比", "to": "UWB"},
        {"from": "锚点Anchor", "to": "Anchor"},
        {"from": "anchor", "to": "Anchor"},
    ]


def test_rule_precedence_and_no_cascading(tmp_path):
    glossary = Glossary(tmp_path / "glossary.yaml")
    glossary.save({"hotwords": [], "replacements": [
        {"wrong": ["欧", "欧卡"], "right": "Orca", "case_insensitive": True},
        {"wrong": ["Orca", "orca"], "right": "other", "case_insensitive": False},
    ]})
    assert correct("欧卡 Orca", glossary.snapshot()[1]) == (
        "Orca other", [{"from": "欧卡", "to": "Orca"}, {"from": "Orca", "to": "other"}])


def test_atomic_save_failure_and_external_reload(tmp_path, monkeypatch):
    path = tmp_path / "glossary.yaml"
    glossary = Glossary(path)
    glossary.save({"hotwords": ["Orca"], "replacements": []})
    old = path.read_bytes()

    def fail(*args):
        raise OSError("simulated replace failure")

    monkeypatch.setattr(storage.os, "replace", fail)
    with pytest.raises(OSError):
        glossary.save({"hotwords": ["Codex"], "replacements": []})
    assert path.read_bytes() == old
    assert list(tmp_path.iterdir()) == [path]
    assert glossary.snapshot()[0].hotwords == ["Orca"]
    path.write_text("hotwords: [", encoding="utf-8")
    assert glossary.snapshot()[0].hotwords == ["Orca"]
    path.write_text("hotwords: [Codex]\nreplacements: []\n", encoding="utf-8")
    assert glossary.snapshot()[0].hotwords == ["Codex"]


@pytest.mark.parametrize(("raw", "hotwords", "expected"), [
    ("卡尔漫绿波、巴别踏", ["卡尔曼滤波", "巴别塔"], "卡尔曼滤波、巴别塔"),
    ("章兴", ["赞心"], "赞心"),
    ("冷哈", ["能发"], "能发"),
    ("电仙", ["电箱"], "电箱"),
    ("换底", ["皇底"], "皇底"),
    ("伦速", ["龙速"], "龙速"),
    ("用Antigravty和Codx", ["Antigravity", "Codex"], "用Antigravity和Codex"),
    ("Linx", ["Lynx"], "Lynx"),
    ("LD600-J LD601-I", ["LD600", "LD600-I"], "LD600-I LD601-I"),
])
def test_hotword_inference(raw, hotwords, expected):
    corrected, changes = correct(raw, (), hotwords)
    assert corrected == expected
    assert changes
    for change in changes:
        assert change["from"] in raw and change["to"] in hotwords


def test_hotwords_skip_exact_short_embedded_and_ambiguous_matches():
    raw = "巴别踏 科技 他 ace axel codexCLI myCodeks Codes LD600"
    hotwords = ["巴别塔", "巴别踏", "科际", "科纪", "塔", "ACX", "Axle", "Codex", "Coder", "LD600", "LD600-I"]
    assert correct(raw, (), hotwords) == (raw, [])


@pytest.mark.parametrize(("raw", "expected"), [
    ("ant gravityv", "Antigravity"),
    ("anti gravity", "Antigravity"),
    ("anti-gravity", "Antigravity"),
    ("co dex", "Codex"),
    ("CODEDEX", "Codex"),
    ("work tree", "worktree"),
    ("fast whisper", "Faster-Whisper"),
    ("fast - whis per", "Faster-Whisper"),
    ("请用anti-gravity检查", "请用Antigravity检查"),
])
def test_seed_english_windows(raw, expected):
    data, rules = Glossary(SEED).snapshot()
    assert correct(raw, rules, data.hotwords)[0] == expected


def test_fuzzy_english_keeps_context_and_canonical_terms():
    data, rules = Glossary(SEED).snapshot()
    raw = ("the and for with test code good work tree. Unity Hub, Unity, GameObject, "
           "Stage 1, Stage 3, GitHub, fast whispering, anti, gravity, anti_gravity, "
           "prefix-anti-gravity-suffix. Run co dex with good code.")
    expected = raw.replace("work tree", "worktree").replace("co dex", "Codex")
    assert correct(raw, rules, data.hotwords)[0] == expected
    assert correct("test code good work tree", (), ["Text", "Codec", "Food", "Fork", "Trek"]) == (
        "test code good work tree", [])
    assert correct("coder x", (), ["Codex"]) == ("Codex x", [{"from": "coder", "to": "Codex"}])


def test_repeated_syllables_require_exact_fold_and_respect_protected_terms():
    raw = "codedex antibarbarity codedeks my_codedex codedex2"
    assert correct(raw, (), ["Codex", "Antibarity"]) == (
        "Codex Antibarity codedeks my_codedex codedex2",
        [{"from": "codedex", "to": "Codex"}, {"from": "antibarbarity", "to": "Antibarity"}],
    )
    assert correct("codedex", (), ["Codex", "codedex"]) == ("codedex", [])


@pytest.mark.parametrize(("raw", "target", "expected"), [
    ("Belta", "Pelta", "Pelta"),  # Similar initial.
    ("Xelta", "Pelta", "Xelta"),  # Unrelated initial.
    ("Codeks", "Codex", "Codeks"),  # Two edits for a five-character target.
    ("abxdyf", "abcdef", "abxdyf"),  # Two edits with similarity 2/3.
    ("abxdefy", "abcdefg", "abxdefy"),  # Two edits with similarity 5/7.
    ("abxdefyh", "abcdefgh", "abcdefgh"),
    ("abxdefyhz", "abcdefghi", "abxdefyhz"),  # Three edits with similarity 2/3.
    ("abxdefyhzjkl", "abcdefghijkl", "abcdefghijkl"),
    ("abxdxfyhxjkl", "abcdefghijkl", "abxdxfyhxjkl"),  # Four edits.
    ("ab cd e fgh", "abcdefgh", "ab cd e fgh"),
    ("ab-cd-ef-gh", "abcdefgh", "ab-cd-ef-gh"),
])
def test_english_edit_boundaries(raw, target, expected):
    assert correct(raw, (), [target])[0] == expected


def test_english_windows_rank_globally_and_respect_locked_spans(tmp_path):
    assert correct("al pxa bet soup", (), ["Alphabet", "BetSoup"]) == (
        "Alphabet soup", [{"from": "al pxa bet", "to": "Alphabet"}])
    assert correct("ab cd ef", (), ["abxd", "cdef"]) == (
        "ab cdef", [{"from": "cd ef", "to": "cdef"}])
    glossary = Glossary(tmp_path / "glossary.yaml")
    glossary.save({"hotwords": ["Antigravity"], "replacements": [
        {"wrong": ["alias"], "right": "gravity", "case_insensitive": False},
    ]})
    data, rules = glossary.snapshot()
    assert correct("ant alias", rules, data.hotwords) == (
        "ant gravity", [{"from": "alias", "to": "gravity"}])


def test_hotwords_respect_explicit_replacement_spans(tmp_path):
    glossary = Glossary(tmp_path / "glossary.yaml")
    glossary.save({"hotwords": ["Codex", "卡尔曼滤波"], "replacements": [
        {"wrong": ["alias"], "right": "Codx", "case_insensitive": False},
        {"wrong": ["标签"], "right": "卡尔漫", "case_insensitive": False},
    ]})
    data, rules = glossary.snapshot()
    assert correct("alias 标签绿波 Codx 卡尔漫绿波", rules, data.hotwords) == (
        "Codx 卡尔漫绿波 Codex 卡尔曼滤波",
        [{"from": "alias", "to": "Codx"}, {"from": "标签", "to": "卡尔漫"},
         {"from": "Codx", "to": "Codex"}, {"from": "卡尔漫绿波", "to": "卡尔曼滤波"}],
    )


def test_extract_terms_deduplicates_and_prioritizes_technical_terms():
    raw = "Kalman 卡尔曼滤波与《巴别塔》，Orca orca UWB LD600-I ld600-i pywebview Faster-Whisper FooBar"
    result = extract_terms(raw, ["Orca", "UWB"])
    assert set(result["candidates"]) == {
        "Kalman", "卡尔曼滤波", "巴别塔", "LD600-I", "pywebview", "Faster-Whisper", "FooBar",
    }
    assert result["existing_skipped"] == ["Orca", "UWB"]
    assert len(extract_terms(" ".join(f"Device-{i}" for i in range(45)), [])["candidates"]) == 40
    assert extract_terms("This is ordinary prose. 这些是普通句子。", []) == {
        "candidates": [], "existing_skipped": [],
    }
