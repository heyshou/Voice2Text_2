"""Build a pristine portable Voice2Text_2 ZIP that is safe to share with a friend.

The archive root is always ``Voice2Text_2/`` and every personal artefact of the
build machine (settings, history, glossary, logs, caches) is stripped, so the
receiver starts from a clean factory state inside the very folder they unzip to.
"""
from __future__ import annotations

import argparse
import os
from pathlib import Path
import sys
from zipfile import ZIP_DEFLATED, ZipFile

ROOT = Path(__file__).resolve().parents[1]
NAME = "Voice2Text_2"
ARCHIVE_ROOT = NAME

MODEL_FILES = {
    "paraformer-zh": ("model.int8.onnx", "tokens.txt"),
    "punct-ct-transformer": ("model.onnx",),
}
MODEL_PATHS = {("models", directory, name) for directory, names in MODEL_FILES.items() for name in names}

# 隐私红线：开发机上的个人配置/词库/历史记录/日志绝不进入分享包。
PRIVATE_FILES = {
    "config/glossary.yaml",       # 个人术语词库，由脚本重建为空白模板
    "config/settings.local.yaml",  # 个人设置（快捷键、主题、云端密钥等）
    "config/history.json",         # 个人转录历史
}
PRIVATE_DIRS = {"logs"}

GLOSSARY_TEMPLATE = """# Voice2Text_2 个人专业术语词典
# hotwords: 用于识别后纠正中英混说术语
# replacements: 确定性纠错规则（按顺序匹配，case_insensitive 控制英文大小写）

hotwords: []

replacements: []
"""

# 不含 BOM 的 UTF-8 + CRLF：首行 @echo off 必须纯 ASCII，且 Windows cmd.exe 解析 chcp 65001 需要 CRLF。
SHORTCUT_BAT = (
    "@echo off\r\n"
    "chcp 65001 >nul\r\n"
    "setlocal\r\n"
    'set "VOICE2TEXT_DIR=%~dp0"\r\n'
    'powershell -NoProfile -ExecutionPolicy Bypass -Command "$dir = $env:VOICE2TEXT_DIR; $shell = New-Object -ComObject WScript.Shell; $lnk = $shell.CreateShortcut((Join-Path $shell.SpecialFolders(\'Desktop\') \'Voice2Text_2.lnk\')); $lnk.TargetPath = (Join-Path $dir \'Voice2Text_2.exe\'); $lnk.WorkingDirectory = $dir; $lnk.Save()"\r\n'
    "if errorlevel 1 (\r\n"
    "  echo 创建桌面快捷方式失败：请手动右键 Voice2Text_2.exe 并发送到桌面。\r\n"
    "  pause\r\n"
    "  exit /b 1\r\n"
    ")\r\n"
    "echo 桌面快捷方式已创建成功：Voice2Text_2.lnk\r\n"
    "pause\r\n"
)

README_TEXT = """Voice2Text_2 绿色便携版 使用说明
================================

1. 请先把整个压缩包解压到任意文件夹，再双击 Voice2Text_2.exe 运行（不要在压缩包预览里直接双击）。
2. 想从桌面启动，可双击「创建桌面快捷方式.bat」，按提示在桌面生成 Voice2Text_2 图标。
3. 点击主窗口的绿色录音按钮，或按下默认热键「F9」开始录音；在设置页可以自由录制任意键盘/鼠标快捷键。
4. 支持在转录区划词原地改正并一键化为专业术语；也支持多文件拖拽（含 PDF、扫描件、图片）离线提取术语。
5. 全部个人设置、词库、历史记录和日志都保存在当前文件夹的 config\\ 和 logs\\ 中，
   不污染系统其他目录；删除整个文件夹即可彻底卸载。
"""


def _missing(path: Path, reason: str) -> FileNotFoundError:
    return FileNotFoundError(f"{reason}：{path}")


def _require(condition: bool, path: Path, reason: str) -> None:
    if not condition:
        raise _missing(path, reason)


def _resolve_builtin_vocab(source_dir: Path, builtin_vocab_path: Path | None) -> Path:
    candidates = []
    if builtin_vocab_path is not None:
        candidates.append(Path(builtin_vocab_path))
    candidates.append(source_dir / "config" / "builtin_vocab.yaml")
    candidates.append(ROOT / "config" / "builtin_vocab.yaml")
    for path in candidates:
        if path.is_file():
            return path
    raise _missing(
        source_dir / "config" / "builtin_vocab.yaml",
        "缺少内置词库 config/builtin_vocab.yaml，请先构建绿色版或传入 builtin_vocab_path",
    )


def _iter_release_files(source_dir: Path):
    """Yield ``(relative_posix_path, absolute_path)`` for every file to archive."""
    for path in sorted(source_dir.rglob("*")):
        if not path.is_file():
            continue
        relative = path.relative_to(source_dir)
        parts = relative.parts
        if "__pycache__" in parts:
            continue
        if parts[0] in PRIVATE_DIRS:
            continue
        if relative.as_posix() in PRIVATE_FILES:
            continue
        if relative.suffix.lower() == ".log":
            continue
        if parts[0] == "models" and parts not in MODEL_PATHS:
            continue
        yield relative.as_posix(), path


def package_release(
    source_dir: Path,
    output_zip: Path,
    *,
    builtin_vocab_path: Path | None = None,
) -> Path:
    """Package a built portable directory into a shareable, privacy-clean ZIP."""
    source_dir = Path(source_dir)
    output_zip = Path(output_zip)

    executable = source_dir / f"{NAME}.exe"
    _require(executable.is_file(), executable, f"缺少启动程序 {NAME}.exe")
    internal = source_dir / "_internal"
    _require(internal.is_dir(), internal, "缺少 _internal 运行库目录")
    for relative in sorted(MODEL_PATHS):
        model_file = source_dir.joinpath(*relative)
        _require(model_file.is_file() and model_file.stat().st_size > 0, model_file, "缺少必需离线模型文件")

    builtin_vocab = _resolve_builtin_vocab(source_dir, builtin_vocab_path)

    entries = list(_iter_release_files(source_dir))
    generated = {
        "config/glossary.yaml": GLOSSARY_TEMPLATE.encode("utf-8"),
        "config/builtin_vocab.yaml": builtin_vocab.read_bytes(),
        "创建桌面快捷方式.bat": SHORTCUT_BAT.encode("utf-8"),
        "使用说明.txt": README_TEXT.encode("utf-8-sig"),
    }

    output_zip.parent.mkdir(parents=True, exist_ok=True)
    temporary = output_zip.with_name(f"{output_zip.name}.tmp")
    try:
        with ZipFile(temporary, "w", ZIP_DEFLATED) as archive:
            for relative, path in entries:
                if relative in generated:
                    continue
                archive.write(path, f"{ARCHIVE_ROOT}/{relative}")
            for relative, payload in generated.items():
                archive.writestr(f"{ARCHIVE_ROOT}/{relative}", payload)
        os.replace(temporary, output_zip)
    finally:
        temporary.unlink(missing_ok=True)
    return output_zip


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--source", type=Path, default=ROOT / "dist" / NAME,
        help="已构建的绿色版目录（默认 dist/Voice2Text_2）",
    )
    parser.add_argument(
        "--output", type=Path, default=ROOT / "dist" / f"{NAME}_V1_便携版.zip",
        help="输出 ZIP 路径（默认 dist/Voice2Text_2_V1_便携版.zip）",
    )
    args = parser.parse_args(argv)
    if sys.platform != "win32":
        parser.error("绿色便携包仅面向 Windows 构建，请在 Windows 上运行。")
    try:
        path = package_release(
            args.source, args.output,
        )
    except FileNotFoundError as error:
        parser.exit(1, f"打包失败：{error}\n")
    print(f"便携版压缩包已生成：{path}（{path.stat().st_size / (1024 * 1024):.1f} MB）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
