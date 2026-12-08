"""Create a windowed Windows shortcut for the bundle or source checkout."""
import argparse
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    targets = parser.add_mutually_exclusive_group()
    targets.add_argument("--exe", type=Path, help="Path to the packaged Voice2Text_2.exe.")
    targets.add_argument("--venv", type=Path, help="Virtual environment containing Scripts/pythonw.exe.")
    parser.add_argument("--desktop-dir", type=Path, help="Override the Windows Desktop destination.")
    args = parser.parse_args()
    if sys.platform != "win32":
        parser.error("桌面快捷方式仅支持 Windows。")

    if args.venv is not None:
        target = args.venv.resolve() / "Scripts/pythonw.exe"
        working_dir, arguments = ROOT, "-m backend.app"
    else:
        target = (args.exe or ROOT / "dist/Voice2Text_2/Voice2Text_2.exe").resolve()
        if target.suffix.lower() != ".exe":
            parser.error("--exe 必须指向打包后的 .exe 文件。")
        working_dir, arguments = target.parent, ""
    if not target.is_file():
        parser.error(f"启动程序不存在：{target}")

    from win32com.client import Dispatch

    shell = Dispatch("WScript.Shell")
    desktop = args.desktop_dir or Path(shell.SpecialFolders("Desktop"))
    desktop.mkdir(parents=True, exist_ok=True)
    path = desktop / "Voice2Text_2.lnk"
    shortcut = shell.CreateShortcut(str(path.resolve()))
    shortcut.TargetPath = str(target)
    shortcut.Arguments = arguments
    shortcut.WorkingDirectory = str(working_dir)
    shortcut.Description = "Voice2Text_2"
    icon = target.parent / "Voice2Text_2.ico"
    if not icon.is_file():
        icon = ROOT / "frontend/assets/voice2text.ico"
    if icon.is_file():
        shortcut.IconLocation = f"{icon.resolve()},0"
    shortcut.Save()
    try:
        import ctypes

        # Notify Windows Shell to refresh desktop shortcut icons immediately.
        ctypes.windll.shell32.SHChangeNotify(0x08000000, 0x0000, None, None)
    except Exception:
        pass
    print(f"快捷方式已生成：{path.resolve()}")


if __name__ == "__main__":
    main()
