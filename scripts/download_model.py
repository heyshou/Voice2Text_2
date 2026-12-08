"""Provision Paraformer-zh and CT-Transformer for a source or portable install."""
import argparse
from pathlib import Path
import sys
from time import sleep

ROOT = Path(__file__).resolve().parents[1]
if not __package__:
    sys.path.insert(0, str(ROOT))

from backend.downloader import COMPONENTS, ModelDownloadManager
from backend.stt import ENGINE


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("model", choices=COMPONENTS, nargs="?", default=ENGINE)
    parser.add_argument("--models-dir", type=Path, default=ROOT / "models",
                        help="Parent directory for downloaded model directories.")
    args = parser.parse_args()
    manager = ModelDownloadManager(args.models_dir)
    try:
        ready, state = manager.start(args.model)
        if ready:
            print("模型已就绪。")
            return
        previous_status = None
        while state["status"] in ("downloading", "verifying"):
            summary = state["status"], state["current_file"], int(state["percent"])
            if summary != previous_status:
                print(f"{summary[0]}  {summary[1]}  {summary[2]}%", flush=True)
                previous_status = summary
            sleep(0.2)
            state = manager.snapshot()
        if state["status"] != "completed":
            parser.exit(1, f"模型下载失败：{state['error'] or state['status']}\n")
        print(f"模型已就绪：{manager.models_dir}")
    except KeyboardInterrupt:
        parser.exit(130, "模型下载已取消，可重新运行以续传。\n")
    finally:
        manager.stop()


if __name__ == "__main__":
    main()
