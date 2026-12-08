import shutil
from pathlib import Path
from zipfile import ZipFile

import pytest
import yaml

from scripts import package_release


def build_fake_release(root: Path) -> Path:
    """Create a fake built release containing both required and private artefacts."""
    (root / "_internal").mkdir(parents=True)
    (root / "_internal" / "python3.dll").write_bytes(b"MZ")
    (root / "_internal" / "__pycache__").mkdir()
    (root / "_internal" / "__pycache__" / "cached.pyc").write_bytes(b"bytecode")
    (root / "Voice2Text_2.exe").write_bytes(b"MZ")

    paraformer = root / "models" / "paraformer-zh"
    paraformer.mkdir(parents=True)
    (paraformer / "model.int8.onnx").write_bytes(b"onnx")
    (paraformer / "tokens.txt").write_text("tokens", encoding="utf-8")
    punct = root / "models" / "punct-ct-transformer"
    punct.mkdir()
    (punct / "model.onnx").write_bytes(b"punctuation")
    obsolete = root / "models" / "small"
    obsolete.mkdir(parents=True)
    (obsolete / "model.bin").write_bytes(b"obsolete")

    config = root / "config"
    config.mkdir(parents=True)
    (config / "settings.local.yaml").write_text("theme: dark\nhotkey: caps_lock\n", encoding="utf-8")
    (config / "history.json").write_text('[{"text": "私人记录"}]', encoding="utf-8")
    (config / "glossary.yaml").write_text(
        "hotwords:\n  - 老板私人术语\nreplacements:\n"
        "  - wrong: [奥卡]\n    right: Orca\n    case_insensitive: false\n",
        encoding="utf-8",
    )
    (config / "builtin_vocab.yaml").write_text(
        "hotwords:\n  - Orca\nreplacements: []\n", encoding="utf-8",
    )

    logs = root / "logs"
    logs.mkdir(parents=True)
    (logs / "voice2orca.log").write_text("private log", encoding="utf-8")
    (root / "stray.log").write_text("private log", encoding="utf-8")
    return root


@pytest.fixture
def release_dir(tmp_path):
    return build_fake_release(tmp_path / "Voice2Text_2")


@pytest.fixture
def output_zip(tmp_path, release_dir):
    return package_release.package_release(release_dir, tmp_path / "out" / "Voice2Text_2_v10_便携版.zip")


def archive_names(path):
    with ZipFile(path) as archive:
        return set(archive.namelist())


def test_default_package_contains_required_files(release_dir, output_zip):
    names = archive_names(output_zip)
    assert names
    assert all(name.startswith("Voice2Text_2/") for name in names)
    assert {
        "Voice2Text_2/Voice2Text_2.exe",
        "Voice2Text_2/_internal/python3.dll",
        "Voice2Text_2/models/paraformer-zh/model.int8.onnx",
        "Voice2Text_2/models/paraformer-zh/tokens.txt",
        "Voice2Text_2/models/punct-ct-transformer/model.onnx",
        "Voice2Text_2/config/builtin_vocab.yaml",
        "Voice2Text_2/config/glossary.yaml",
        "Voice2Text_2/创建桌面快捷方式.bat",
        "Voice2Text_2/使用说明.txt",
    } <= names
    assert not output_zip.with_name(f"{output_zip.name}.tmp").exists()


def test_default_package_strips_private_artefacts(release_dir, output_zip):
    names = archive_names(output_zip)
    assert not any(name.endswith("config/settings.local.yaml") for name in names)
    assert not any(name.endswith("config/history.json") for name in names)
    assert not any("logs" in name.split("/")[1:] for name in names)
    assert not any(name.endswith(".log") for name in names)
    assert not any("__pycache__" in name for name in names)
    assert not any(name.startswith("Voice2Text_2/models/small/") for name in names)


def test_generated_glossary_is_clean_template(release_dir, output_zip):
    with ZipFile(output_zip) as archive:
        payload = archive.read("Voice2Text_2/config/glossary.yaml").decode("utf-8")
    assert yaml.safe_load(payload) == {"hotwords": [], "replacements": []}
    assert "老板私人术语" not in payload
    assert payload.startswith("# Voice2Text_2 个人专业术语词典")


def test_generated_docs_and_shortcut_are_notebook_friendly(release_dir, output_zip):
    with ZipFile(output_zip) as archive:
        readme = archive.read("Voice2Text_2/使用说明.txt")
        shortcut = archive.read("Voice2Text_2/创建桌面快捷方式.bat").decode("utf-8")
        builtin = archive.read("Voice2Text_2/config/builtin_vocab.yaml").decode("utf-8")
    assert readme.startswith(b"\xef\xbb\xbf")
    text = readme.decode("utf-8-sig")
    for fragment in ("F9", "Voice2Text_2.exe", "创建桌面快捷方式.bat", "config\\", "彻底卸载"):
        assert fragment in text
    assert shortcut.startswith("@echo off\r\nchcp 65001 >nul\r\n")
    assert "WScript.Shell" in shortcut
    assert "VOICE2TEXT_DIR=%~dp0" in shortcut
    assert "Voice2Text_2.exe" in shortcut
    assert "pause" in shortcut
    assert "Orca" in builtin


@pytest.mark.parametrize("relative, fragment", [
    ("Voice2Text_2.exe", "Voice2Text_2.exe"),
    ("_internal", "_internal"),
    ("models/paraformer-zh/model.int8.onnx", "model.int8.onnx"),
    ("models/paraformer-zh/tokens.txt", "tokens.txt"),
    ("models/punct-ct-transformer/model.onnx", "model.onnx"),
])
def test_missing_required_paths_raise_clear_error(release_dir, tmp_path, relative, fragment):
    target = release_dir / relative
    if target.is_dir():
        shutil.rmtree(target)
    else:
        target.unlink()
    output = tmp_path / "broken.zip"
    with pytest.raises(FileNotFoundError, match=fragment):
        package_release.package_release(release_dir, output)
    assert not output.exists()


def test_builtin_vocab_path_override(release_dir, tmp_path):
    custom = tmp_path / "custom_vocab.yaml"
    custom.write_text("hotwords:\n  - 自定义热词\nreplacements: []\n", encoding="utf-8")
    output = package_release.package_release(
        release_dir, tmp_path / "custom.zip", builtin_vocab_path=custom,
    )
    with ZipFile(output) as archive:
        payload = archive.read("Voice2Text_2/config/builtin_vocab.yaml").decode("utf-8")
    assert "自定义热词" in payload
    assert "Orca" not in payload


def test_builtin_vocab_falls_back_to_repository_copy(release_dir, tmp_path):
    (release_dir / "config" / "builtin_vocab.yaml").unlink()
    output = package_release.package_release(release_dir, tmp_path / "fallback.zip")
    with ZipFile(output) as archive:
        payload = archive.read("Voice2Text_2/config/builtin_vocab.yaml").decode("utf-8")
    assert "hotwords:" in payload
