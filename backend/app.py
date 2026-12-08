"""Voice2Text_2 desktop and loopback server entry point."""
import argparse
import ctypes
import errno
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import socket
import sys

# The Windows Run entry executes this file with pythonw.exe from an arbitrary cwd.
if not __package__ and not getattr(sys, "frozen", False):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import uvicorn

from backend.hotkey import DEFAULT_MAX_RECORDING_SECS
from backend.paster import Paster, WindowsDesktop
from backend.server import HOST, create_app, port
from backend.service import Service


def default_root():
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parents[1]


def frontend_dir(root):
    path = root / "frontend"
    if getattr(sys, "frozen", False) and not path.is_dir():
        return Path(sys._MEIPASS) / "frontend"
    return path


def configure_logging(logs_dir):
    logs_dir.mkdir(parents=True, exist_ok=True)
    handlers = [RotatingFileHandler(logs_dir / "voice2text_2.log", maxBytes=2_000_000,
                                    backupCount=2, encoding="utf-8")]
    if sys.stderr is not None:
        handlers.append(logging.StreamHandler())
    logging.basicConfig(level=logging.INFO, handlers=handlers,
                        format="%(asctime)s %(levelname)s %(name)s %(message)s")


def run_server(app, listener):
    server = uvicorn.Server(uvicorn.Config(app, host=HOST, port=listener.getsockname()[1],
                                          timeout_graceful_shutdown=2, log_config=None))
    server.run(sockets=[listener])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--server-only", action="store_true", help="Run the local HTTP API without desktop capture.")
    parser.add_argument("--root", type=Path, default=default_root(),
                        help="Root containing the external config and models directories.")
    parser.add_argument("--max-recording-secs", type=int,
                        default=os.environ.get("VOICE2TEXT2_MAX_RECORDING_SECONDS", str(DEFAULT_MAX_RECORDING_SECS)),
                        help="Maximum hold duration, 1 to 600 seconds (default: 120).")
    args = parser.parse_args()
    root = args.root.resolve()
    if not args.server_only and sys.platform != "win32":
        parser.error("桌面录音与上屏需要 Windows；可使用 --server-only 启动本地 API。")
    if not 1 <= args.max_recording_secs <= 600:
        parser.error("最大录音时长必须为 1 到 600 秒。")
    with socket.socket() as listener:
        try:
            listener.bind((HOST, port()))
        except OSError as exc:
            address_in_use = (exc.errno in (errno.EADDRINUSE, 10048)
                              or getattr(exc, "winerror", None) == 10048)
            if args.server_only or sys.platform != "win32" or not address_in_use:
                raise
            ctypes.windll.user32.MessageBoxW(None, "Voice2Text_2 已在运行中，请查看已打开的窗口。",
                                            "Voice2Text_2", 0x40)
            return
        listener.listen(socket.SOMAXCONN)
        configure_logging(root / "logs")
        desktop = None if args.server_only else WindowsDesktop()
        service = Service(root, desktop=desktop, paster=Paster(desktop) if desktop else None,
                          max_recording_secs=args.max_recording_secs)
        try:
            app = create_app(service, frontend_dir(root))
            if args.server_only:
                run_server(app, listener)
            else:
                from backend.overlay import serve_desktop

                serve_desktop(service, app, listener, desktop)
        finally:
            service.stop()


if __name__ == "__main__":
    main()
