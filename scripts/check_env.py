"""Report audio devices and CPU model readiness."""
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
if not __package__:
    sys.path.insert(0, str(ROOT))

from backend.audio import list_input_devices
from backend.downloader import PARAFORMER, PUNCTUATION, component_ready


def main():
    devices = list_input_devices()["devices"]
    print("语音推理设备：CPU")
    for device in devices:
        print(f"麦克风 {device['id']}：{device['name']}")
    if not devices:
        print("没有检测到可用的输入设备。")
    for model in (PARAFORMER, PUNCTUATION):
        ready = component_ready(ROOT / "models", model)
        print(f"{model.directory}：{'已就绪' if ready else '未下载'}")
    print("下载模型：python scripts/download_model.py")


if __name__ == "__main__":
    main()
