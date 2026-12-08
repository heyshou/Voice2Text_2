"""Offline glossary correction, extraction, and atomic updates."""
from io import BytesIO
import logging
import re
import threading
from functools import lru_cache
from pathlib import Path
from typing import Annotated
import xml.etree.ElementTree as ET
import zipfile
import zlib

import yaml
from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from pypinyin import lazy_pinyin

from .storage import atomic_write

log = logging.getLogger(__name__)
IMAGE_UPLOAD_EXTENSIONS = {".png", ".jpg", ".jpeg", ".bmp", ".webp"}
MAX_PDF_OCR_PAGES = 15
PDF_TEXT_THRESHOLD = 20
MAX_OCR_IMAGE_SIDE = 2560
# PDFium is not thread-safe. Also serialize inference and first-time engine creation.
_ocr_lock = threading.RLock()

Word = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
# Unicode word characters excluding Han, so an English word may touch Chinese prose.
HAN = r"[\u3400-\u9fff\uf900-\ufaff\U00020000-\U000323af]"
BOUNDARY_WORD = rf"(?!{HAN})\w"
HAN_RUN = re.compile(rf"{HAN}+")
TECH_TOKEN = r"[A-Za-z0-9]+(?:[-_][A-Za-z0-9]+)*"
TECH_WORD = re.compile(rf"(?:(?<!\w)|(?<={HAN})){TECH_TOKEN}(?:(?!\w)|(?={HAN}))")
ENGLISH_TOKEN = re.compile(r"[A-Za-z0-9]+")
ENGLISH_SEPARATOR = re.compile(r"[\s-]+")
BUILTIN_ENGLISH_SEPARATOR = re.compile(r"[\s.-]+")
LOCK_RUN = re.compile(rb"\x00+|\x01+")
DIGITS = re.compile(r"[0-9]+")
COMMON_SHORT_WORDS = frozenset("""
    a i am an as at be by do go he if in is it me my no of on or so to up us we
    all and any are bad but can code did for get good had has her him his how
    its let new nor not now off old one out own put run see set she test than
    that the them then they this too tree two use was way were what when who
    why will with work you your
""".split())
BUILTIN_COMMON_WORDS = COMMON_SHORT_WORDS | frozenset("""
    about above after again also always another around back because before being better both
    blended call called came claud come could day docket down during each even every feel
    few find first from going
    great here home into just keep kind last later leave left life like little live long look
    made make many may more most much must need never next nice only open order other over
    people place point please read really right said same say seen should show since some
    still take tell time today together tomorrow took under until very want well went where
    unicorn unite united while whole without would years yes yesterday young
""".split())
BUILTIN_HAN_COLLISIONS = re.compile(r"分布是(?=这样|那样|什么|怎样|如何|由|均匀|不均匀|一样)")
# Initial consonants with similar sounds, including voiced/unvoiced pairs.
INITIAL_GROUPS = {char: group for group in ("bp", "ckq", "dt", "fv", "sz")
                  for char in group}
NASAL_FINALS = {"iang": "ian", "uang": "uan", "ang": "an", "eng": "en", "ing": "in", "ong": "un"}
NASAL_SUFFIX = re.compile(r"(iang|uang|ang|eng|ing|ong)$")
QUOTED = re.compile(r'“([^”\n]+)”|‘([^’\n]+)’|《([^》\n]+)》|「([^」\n]+)」|"([^"\n]+)"|`([^`\n]+)`')
KNOWN_TERMS = (
    "Kalman", "pywebview", "卡尔曼滤波", "扩展卡尔曼滤波", "无迹卡尔曼滤波", "粒子滤波",
    "巴别塔", "传感器融合", "惯性导航", "语音识别", "语音合成", "热词识别", "神经网络",
    "深度学习", "机器学习", "自然语言处理", "大语言模型", "向量数据库", "目标检测",
    "嵌入式系统", "点云配准", "视觉里程计", "状态估计", "超宽带定位", "时间同步",
)


class Replacement(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    wrong: Annotated[list[Word], Field(min_length=1)]
    right: Word
    case_insensitive: bool


class GlossaryData(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    hotwords: list[Word]
    replacements: list[Replacement]


def needs_boundary(char: str) -> bool:
    return re.fullmatch(BOUNDARY_WORD, char) is not None


def literal_pattern(word: str) -> str:
    # Fixed-width lookbehind on each individual character class.
    left = rf"(?:(?<!\w)|(?<={HAN}))" if needs_boundary(word[0]) else ""
    right = rf"(?:(?!\w)|(?={HAN}))" if needs_boundary(word[-1]) else ""
    return left + re.escape(word) + right


class Glossary:
    def __init__(self, path: Path):
        self.path = path
        self.lock = threading.RLock()
        self.source = None
        self.data = GlossaryData(hotwords=[], replacements=[])
        self.rules = ()
        self.builtin_source = None
        self.builtin = self.data
        self.builtin_rules = ()
        self._reload_user()
        self._reload_builtin()

    def _reload_user(self):
        source = _read_source(self.path)
        if source != self.source:
            data = GlossaryData.model_validate(yaml.safe_load(source))
            self.source, self.data, self.rules = source, data, _compile_rules(data)

    def _reload_builtin(self, *, strict=False):
        try:
            source = _read_source(self.path.with_name("builtin_vocab.yaml"))
            if source != self.builtin_source:
                data = GlossaryData.model_validate(yaml.safe_load(source))
                self.builtin_source, self.builtin, self.builtin_rules = source, data, _compile_rules(data, builtin=True)
        except (OSError, ValueError, yaml.YAMLError):
            if strict:
                raise

    def reload(self):
        with self.lock:
            try:
                self._reload_user()
            finally:
                self._reload_builtin(strict=True)

    def snapshot(self):
        with self.lock:
            try:
                self._reload_user()
            except (OSError, ValueError, yaml.YAMLError):
                # An external editor may briefly expose an incomplete document.
                pass
            return self.data, self.rules

    def correction_snapshot(self):
        with self.lock:
            data, rules = self.snapshot()
            self._reload_builtin()
            return data, rules, self.builtin.hotwords, self.builtin_rules

    def correct(self, text):
        data, rules, builtin_hotwords, builtin_rules = self.correction_snapshot()
        return correct(text, rules, data.hotwords, builtin_hotwords, builtin_rules)

    def save(self, data):
        validated = GlossaryData.model_validate(data)
        source = yaml.safe_dump(validated.model_dump(), allow_unicode=True, sort_keys=False)
        with self.lock:
            atomic_write(self.path, source)
            self.source, self.data, self.rules = source.encode("utf-8"), validated, _compile_rules(validated)
        return validated


def _read_source(path):
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return b"hotwords: []\nreplacements: []\n"


def _compile_rules(data, *, builtin=False):
    rules = []
    for rule in data.replacements:
        alternatives = []
        for word in sorted(rule.wrong, key=len, reverse=True):
            if builtin and word == "Cloud" and rule.right == "Claude":
                # A standalone title-cased alias is the only context in which
                # this ordinary English word is treated as the model name.
                alternatives.append(r"\A\s*(?P<alias>(?-i:Cloud))(?=[.!?。！？]?\s*\Z)")
            elif builtin and word == "道克" and rule.right == "Docker":
                alternatives.append(r"(?<!知)道克(?!服)")
            else:
                alternatives.append(literal_pattern(word))
        pattern = "|".join(alternatives)
        rules.append((re.compile(pattern, re.IGNORECASE if rule.case_insensitive else 0), rule.right))
    return tuple(rules)


@lru_cache(maxsize=4096)
def _fuzzy_syllable(char: str) -> str:
    syllable = lazy_pinyin(char)[0]
    syllable = re.sub(r"^([zcs])h", r"\1", syllable)
    syllable = re.sub(r"^[lf]", lambda m: {"l": "n", "f": "h"}[m[0]], syllable)
    return NASAL_SUFFIX.sub(lambda match: NASAL_FINALS[match[0]], syllable)


def _levenshtein(source: str, target: str) -> int:
    previous = list(range(len(target) + 1))
    for row, source_char in enumerate(source, 1):
        current = [row]
        for col, target_char in enumerate(target, 1):
            current.append(min(previous[col] + 1, current[-1] + 1,
                               previous[col - 1] + (source_char != target_char)))
        previous = current
    return previous[-1]


def _repeated_syllable(source, target):
    width = len(source) - len(target)
    if width not in (2, 3) or not source.isalpha():
        return False
    for start in range(len(source) - 2 * width + 1):
        middle, end = start + width, start + 2 * width
        if source[start:middle] == source[middle:end] and source[:middle] + source[end:] == target:
            return True
    return False


def _english_candidates(current, english, protected, *, builtin):
    # Keep identifier boundaries from TECH_WORD and split its hyphenated tokens.
    common_words = BUILTIN_COMMON_WORDS if builtin else COMMON_SHORT_WORDS
    tokens = [token for word in TECH_WORD.finditer(current) if "_" not in word[0]
              for token in ENGLISH_TOKEN.finditer(current, *word.span())]
    for offset, token in enumerate(tokens):
        start = token.start()
        if offset and current[tokens[offset - 1].end():start] == "-":
            continue
        parts = []
        for index in range(offset, min(offset + 3, len(tokens))):
            part = tokens[index]
            end = part.end()
            if index > offset:
                separator = current[tokens[index - 1].end():part.start()]
                if not (ENGLISH_SEPARATOR.fullmatch(separator) or (builtin and separator == ".")):
                    break
            if any(protected[start:end]):
                break
            parts.append(part[0].lower())
            if index + 1 < len(tokens) and current[end:tokens[index + 1].start()] == "-":
                continue

            source = "".join(parts)
            key = (INITIAL_GROUPS.get(source[0], source[0]), tuple(DIGITS.findall(source)))
            common = any(part in common_words for part in parts)
            scores = []
            for target, right, limit, minimum in english.get(key, ()):
                if common and source != target:
                    continue
                if builtin and source != target and (
                    len(target) < 5 or source[0] != target[0] or
                    (len(parts) == 1 and source == target + "s") or
                    (len(parts) > 1 and all(len(part) <= 3 for part in parts))
                ):
                    continue
                if not builtin and len(parts) == 1 and _repeated_syllable(source, target):
                    # One exact fold is allowed without relaxing the normal edit budget.
                    scores.append((1 - 1 / len(source), right))
                    continue
                if abs(len(source) - len(target)) > limit:
                    continue
                distance = _levenshtein(source, target)
                similarity = 1 - 2 * distance / (len(source) + len(target))
                if distance > limit or similarity < minimum:
                    continue
                # Dropping a space-separated edge must make the match worse.
                if distance and len(parts) > 1 and (
                    (current[token.end():tokens[offset + 1].start()] != "-"
                     and _levenshtein(source[len(parts[0]):], target) <= distance)
                    or (current[tokens[index - 1].end():part.start()] != "-"
                        and _levenshtein(source[:-len(parts[-1])], target) <= distance)
                ):
                    continue
                scores.append((similarity, right))
            if scores:
                best = max(score for score, _ in scores)
                winners = [right for score, right in scores if score == best]
                if len(winners) == 1:
                    yield len(parts), best, start, end, winners[0]


@lru_cache(maxsize=32)
def _hotword_index(hotwords, builtin):
    exact, exact_tokens, chinese, english = [], set(), {}, {}
    separator = BUILTIN_ENGLISH_SEPARATOR if builtin else ENGLISH_SEPARATOR
    english_word = re.compile(rf"[A-Za-z0-9]+(?:{separator.pattern}[A-Za-z0-9]+)*")
    for word in dict.fromkeys(hotwords):
        if TECH_WORD.fullmatch(word):
            exact_tokens.add(word.lower())
        else:
            exact.append(re.compile(rf"(?=({literal_pattern(word)}))", re.IGNORECASE))
        normalized = separator.sub("", word).lower()
        if (len(normalized) >= (3 if builtin else 4)
                and english_word.fullmatch(word)
                and re.search(r"[a-z]", normalized)):
            size = len(normalized)
            limit, minimum = (1, 0) if size <= 5 else (2, 0.72) if size <= 8 else (3, 0.74)
            if builtin:
                limit, minimum = 1, 0
            first = normalized[0]
            key = (INITIAL_GROUPS.get(first, first), tuple(DIGITS.findall(normalized)))
            english.setdefault(key, []).append((normalized, word, limit, minimum))
        if len(word) >= 2 and HAN_RUN.fullmatch(word):
            key = tuple(map(_fuzzy_syllable, word))
            chinese.setdefault(len(word), {}).setdefault(key, []).append(word)
    return exact, exact_tokens, chinese, english


def _apply_hotwords(spans, hotwords, corrections, *, builtin=False):
    current = "".join(part for part, _ in spans)
    exact, exact_tokens, chinese, english = _hotword_index(tuple(hotwords), builtin)
    protected = bytearray(len(current))
    position = 0
    for part, locked in spans:
        if locked:
            protected[position:position + len(part)] = b"\1" * len(part)
        position += len(part)
    for pattern in exact:
        for match in pattern.finditer(current):
            start, end = match.span(1)
            protected[start:end] = b"\1" * (end - start)
    for token in TECH_WORD.finditer(current):
        if token[0].lower() in exact_tokens:
            start, end = token.span()
            protected[start:end] = b"\1" * (end - start)
    if builtin:
        for match in BUILTIN_HAN_COLLISIONS.finditer(current):
            protected[match.start():match.end()] = b"\1" * len(match[0])

    existing_locks = bytes(protected)
    matches = {}
    if chinese:
        for run in HAN_RUN.finditer(current):
            sounds = tuple(map(_fuzzy_syllable, run[0]))
            for size, words in chinese.items():
                for offset in range(len(sounds) - size + 1):
                    start = run.start() + offset
                    end = start + size
                    targets = words.get(sounds[offset:offset + size])
                    if targets and not any(protected[start:end]):
                        matches.setdefault(start, []).append((end, targets))
    if english:
        candidates = sorted(_english_candidates(current, english, protected, builtin=builtin),
                            key=lambda candidate: (-candidate[0], -candidate[1], candidate[2]))
        for _, _, start, end, right in candidates:
            if any(protected[start:end]):
                continue
            protected[start:end] = b"\1" * (end - start)
            matches[start] = [(end, [right])]

    pieces = []

    def append_original(start, end):
        for run in LOCK_RUN.finditer(existing_locks, start, end):
            pieces.append((current[run.start():run.end()], run[0][0] == 1))

    cursor = 0
    for start, candidates in sorted(matches.items()):
        if start < cursor:
            continue
        end, targets = max(candidates, key=lambda candidate: candidate[0])
        if len(targets) != 1:
            continue
        right = targets[0]
        append_original(cursor, start)
        pieces.append((right, True))
        corrections.append({"from": current[start:end], "to": right})
        cursor = end
    append_original(cursor, len(current))
    return pieces


def _apply_rules(spans, rules, corrections):
    for pattern, right in rules:
        next_spans = []
        position = 0
        # Search against the complete text so boundaries still see prior replacements.
        current = "".join(part for part, _ in spans)
        for part, protected in spans:
            end = position + len(part)
            cursor = position
            if not protected:
                for match in pattern.finditer(current, position):
                    if match.end() > end:
                        break
                    start, stop = match.span("alias" if match.lastgroup == "alias" else 0)
                    original = current[start:stop]
                    next_spans.append((current[cursor:start], False))
                    next_spans.append((right, True))
                    if original != right:
                        corrections.append({"from": original, "to": right})
                    cursor = stop
            next_spans.append((current[cursor:end], protected))
            position = end
        spans = [(part, protected) for part, protected in next_spans if part]
    return spans


def correct(text: str, rules, hotwords=(), builtin_hotwords=(), builtin_rules=()) -> tuple[str, list[dict]]:
    corrections = []
    spans = _apply_rules([(text, False)], rules, corrections)
    if hotwords:
        spans = _apply_hotwords(spans, hotwords, corrections)
    user_words = {word.casefold(): word for word in hotwords} if builtin_rules or builtin_hotwords else {}
    # Retain built-in aliases and matching for duplicate terms, with the user's spelling.
    spans = _apply_rules(spans, ((pattern, user_words.get(right.casefold(), right))
                                 for pattern, right in builtin_rules), corrections)
    if builtin_hotwords:
        vocabulary = [user_words.get(word.casefold(), word) for word in builtin_hotwords]
        spans = _apply_hotwords(spans, vocabulary, corrections, builtin=True)
    return "".join(part for part, _ in spans), corrections


TEXT_UPLOAD_EXTENSIONS = frozenset("""
    .txt .md .py .cs .js .ts .jsx .tsx .json .yaml .yml .tex .csv .log
    .html .xml .ini .toml .rst .tsv .css .sql .java .cpp .c .h .rs
""".split())
MAX_DOCX_XML_BYTES = 20 * 1024 * 1024


@lru_cache(maxsize=1)
def _ocr_engine():
    import rapidocr_onnxruntime

    models = Path(rapidocr_onnxruntime.__file__).resolve().parent / "models"
    paths = {
        "det_model_path": models / "ch_PP-OCRv3_det_infer.onnx",
        "cls_model_path": models / "ch_ppocr_mobile_v2.0_cls_infer.onnx",
        "rec_model_path": models / "ch_PP-OCRv3_rec_infer.onnx",
    }
    if any(not path.is_file() for path in paths.values()):
        raise FileNotFoundError("Bundled RapidOCR models are missing")
    return rapidocr_onnxruntime.RapidOCR(**{key: str(path) for key, path in paths.items()})


def _ocr_image(image):
    import numpy as np
    from PIL import ImageOps

    image = ImageOps.exif_transpose(image)
    image.thumbnail((MAX_OCR_IMAGE_SIDE, MAX_OCR_IMAGE_SIDE))
    with _ocr_lock:
        pixels = np.ascontiguousarray(np.asarray(image.convert("RGB"))[:, :, ::-1])
        lines, _ = _ocr_engine()(pixels)
    return "\n".join(line[1] for line in lines or [])


def _ocr_pdf_page(document, index):
    with _ocr_lock:
        page = document[index]
        try:
            scale = min(2.5, MAX_OCR_IMAGE_SIDE / max(page.get_size()))
            bitmap = page.render(scale=scale)
            try:
                return _ocr_image(bitmap.to_pil())
            finally:
                bitmap.close()
        finally:
            page.close()


def _read_pdf(payload):
    from contextlib import ExitStack

    from pypdf import PdfReader

    pages = PdfReader(BytesIO(payload)).pages
    texts = []
    attempts = 0
    document = None
    with ExitStack() as resources:
        for index, page in enumerate(pages):
            try:
                text = page.extract_text() or ""
            except Exception:
                log.debug("PDF text extraction failed for page %d", index + 1, exc_info=True)
                text = ""
            if attempts < MAX_PDF_OCR_PAGES and sum(not c.isspace() for c in text) < PDF_TEXT_THRESHOLD:
                attempts += 1
                try:
                    if document is None:
                        import pypdfium2

                        with _ocr_lock:
                            document = pypdfium2.PdfDocument(payload)
                        resources.callback(_close_pdfium, document)
                    text = _ocr_pdf_page(document, index) or text
                except Exception:
                    log.debug("PDF OCR failed for page %d", index + 1, exc_info=True)
            texts.append(text)
    return "\n".join(texts)


def _close_pdfium(document):
    with _ocr_lock:
        document.close()


def read_uploaded_file_text(filename: str, payload: bytes) -> str | None:
    extension = Path(filename).suffix.lower()
    if extension == ".pdf" or extension in IMAGE_UPLOAD_EXTENSIONS:
        try:
            if extension == ".pdf":
                return _read_pdf(payload)
            from PIL import Image

            with Image.open(BytesIO(payload), formats=("PNG", "JPEG", "BMP", "WEBP")) as image:
                return _ocr_image(image)
        except Exception:
            log.debug("Could not read %s upload", extension, exc_info=True)
            return None

    if extension == ".docx":
        namespace = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
        try:
            with zipfile.ZipFile(BytesIO(payload)) as archive:
                document = archive.getinfo("word/document.xml")
                if document.file_size > MAX_DOCX_XML_BYTES:
                    return None
                xml = archive.read(document)
            # DOCX paragraphs need no DTD or custom entities.
            if re.search(rb"<!DOCTYPE", xml.replace(b"\x00", b""), re.IGNORECASE):
                return None
            root = ET.fromstring(xml)
            if root.tag != namespace + "document":
                return None
            return "\n".join(
                "".join(node.text or "" for node in paragraph.iter(namespace + "t"))
                for paragraph in root.iter(namespace + "p")
            )
        except (KeyError, ValueError, LookupError, OSError, EOFError, RuntimeError,
                ET.ParseError, zipfile.BadZipFile, zlib.error):
            return None

    if extension not in TEXT_UPLOAD_EXTENSIONS or re.search(rb"[\x00-\x08\x0b\x0e-\x1f\x7f]", payload):
        return None
    for encoding in ("utf-8-sig", "gb18030"):
        try:
            return payload.decode(encoding)
        except UnicodeDecodeError:
            continue
    return None


def extract_terms(text: str, existing_hotwords) -> dict[str, list[str]]:
    existing = {word.casefold(): word for word in existing_hotwords}
    found = {}

    def add(word, score):
        key = word.casefold()
        display, best, count = found.get(key, (word, 0, 0))
        found[key] = (word if score > best else display, max(score, best), count + 1)

    for match in QUOTED.finditer(text):
        term = next(group for group in match.groups() if group is not None).strip()
        if re.fullmatch(rf"(?:{HAN}{{2,20}}|[A-Za-z0-9][A-Za-z0-9 _-]{{1,39}})", term):
            add(term, 4)
    for word in dict.fromkeys((*KNOWN_TERMS, *existing_hotwords)):
        for match in re.finditer(literal_pattern(word), text, re.IGNORECASE):
            add(match[0], 4)
    for match in TECH_WORD.finditer(text):
        word = match[0]
        if len(word) < 2 or not re.search(r"[A-Za-z]", word):
            continue
        if re.search(r"[-_\d]|[a-z][A-Z]", word) or word.isupper():
            add(word, 3)
        elif word[0].isupper() and len(word) >= 4:
            add(word, 1)

    ordered = sorted(found, key=lambda key: (found[key][1], found[key][2]), reverse=True)
    candidates = [found[key][0] for key in ordered
                  if key not in existing and (found[key][1] > 1 or found[key][2] > 1)]
    return {"candidates": candidates[:40],
            "existing_skipped": [existing[key] for key in ordered if key in existing]}
