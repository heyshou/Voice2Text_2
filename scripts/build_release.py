"""Build the portable Windows Voice2Text_2 single-directory release."""
from importlib.metadata import PackageNotFoundError, version
from importlib.util import find_spec
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
NAME = "Voice2Text_2"


def install_release(bundle: Path, release: Path):
    release.mkdir(parents=True, exist_ok=True)
    config = release / "config"
    config.mkdir(exist_ok=True)
    (release / "models").mkdir(exist_ok=True)
    glossary = config / "glossary.yaml"
    if not glossary.exists():
        shutil.copy2(ROOT / "config" / glossary.name, glossary)

    internal = release / "_internal"
    backup = release.parent / f".{NAME}-{uuid4().hex}"
    replaced = internal.exists()
    if replaced:
        internal.rename(backup)
    try:
        (bundle / "_internal").rename(internal)
        try:
            (bundle / f"{NAME}.exe").replace(release / f"{NAME}.exe")
        except OSError:
            internal.rename(bundle / "_internal")
            raise
    except OSError:
        if replaced:
            backup.rename(internal)
        raise
    if replaced:
        shutil.rmtree(backup)
    shutil.copy2(ROOT / "config" / "builtin_vocab.yaml", config / "builtin_vocab.yaml")
    icon_src = ROOT / "frontend" / "assets" / "voice2text.ico"
    if icon_src.is_file():
        shutil.copy2(icon_src, release / f"{NAME}.ico")


def main():
    if sys.platform != "win32":
        raise SystemExit("请在 Windows 上运行此打包脚本。")
    try:
        sherpa_version = version("sherpa-onnx")
    except PackageNotFoundError:
        raise SystemExit("缺少 sherpa-onnx，请先安装 requirements-build.txt。") from None
    if "+" in sherpa_version:
        raise SystemExit("请在安装了 requirements-build.txt 的纯 CPU 环境中构建。")
    build = ROOT / "build"
    build.mkdir(exist_ok=True)
    release = ROOT / "dist" / NAME
    with TemporaryDirectory(prefix="stage2-", dir=build) as directory:
        stage = Path(directory)
        command = [
            sys.executable, "-m", "PyInstaller", "--onedir", "--noconsole",
            "--name", NAME, "--contents-directory", "_internal",
            "--distpath", str(stage / "dist"), "--workpath", str(stage / "work"),
            "--specpath", str(stage), "--paths", str(ROOT),
            "--add-data", f"{ROOT / 'frontend'}:frontend",
            "--collect-data", "pypinyin",
            "--collect-binaries", "sherpa_onnx",
            "--collect-data", "rapidocr_onnxruntime",
            "--collect-data", "pypdfium2_raw",
            "--collect-binaries", "pypdfium2_raw",
            "--collect-binaries", "onnxruntime",
        ]
        icon_file = ROOT / "frontend" / "assets" / "voice2text.ico"
        if icon_file.is_file():
            command.extend(["--icon", str(icon_file)])
        # RapidOCR 1.2.3 loads its stages as top-level modules from the package directory.
        rapidocr = find_spec("rapidocr_onnxruntime")
        if rapidocr is None:
            raise SystemExit("Install requirements-build.txt before building RapidOCR support.")
        command.extend(["--paths", str(Path(rapidocr.origin).parent)])
        for stage_module in ("ch_ppocr_v3_det", "ch_ppocr_v2_cls", "ch_ppocr_v3_rec"):
            command.extend(["--hidden-import", stage_module])
        subprocess.run([*command, str(ROOT / "backend/app.py")], cwd=ROOT, check=True)
        install_release(stage / "dist" / NAME, release)
    print(f"绿色版本已生成：{release}")
    print("在设置页下载离线模型，或将已下载的两个模型目录复制到发布目录的 models/。")


if __name__ == "__main__":
    main()
