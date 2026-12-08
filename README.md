# Voice2Text_2

> **纯 CPU 离线中文语音输入工具 · Windows 10 / 11 64 位**
> 零显卡依赖 · 零云端 · 零账号 · 解压双击 EXE 即用

Voice2Text_2 是一个常驻托盘的离线语音输入小工具：在任意软件里按下快捷键说话，文字会直接粘贴到当前光标处。语音识别使用 **Paraformer-zh**（离线中文 ASR），标点恢复使用 **CT-Transformer**（离线标点模型），全部在本机 CPU 上完成，不需要显卡、不需要联网、不上传任何录音或文本。所有设置、词库、历史与日志都保存在程序所在目录，删除即彻底卸载。

---

## 简介

核心特性：

- **纯 CPU 离线识别**：Paraformer-zh 中文语音识别 + CT-Transformer 离线标点，零显卡依赖、零云端调用，断网可用。
- **行内霓虹高亮 · 一次上屏**：说话过程中在光标处实时预览识别结果（霓虹高亮），全程累积，说完一次性粘贴上屏，不会一句一句打断输入。
- **自适应防录音幻觉**：根据环境底噪动态调整起止音门限，静音、底噪与气口不会产生「没有没有」之类的幻觉文字。
- **按住 / 点按双模式快捷键**：默认 **F9 按住说话**，松开即上屏；可在设置页切换为「点按」模式（按一下开始、再按一下结束）。
- **本地术语纠错与数字规范化**：内置中英模糊词库 + 自定义热词/替换规则，配合本地 ITN 把「一千二百三十」规范化为「1230」等，全程离线。
- **跨软件无损粘贴**：识别完成后粘贴到任意前台软件，**绝不自动发送 Enter**；可开启流式粘贴。
- **数据全在本地**：`config/`、`models/`、`logs/` 全部位于程序目录，绿色便携，删除整个文件夹即彻底卸载，不写注册表（可选开机自启除外）。

---

## 三种安装方式（任选一种）

### 方式一 · 推荐：小白 10 秒开箱即用

1. 打开 **[GitHub Releases](https://github.com/heyshou/Voice2Text_2/releases/latest)**；
2. 下载 **`Voice2Text_2-v2.2.5-win64-full.zip`**（已内置两个纯离线模型，约 600 MB）；
3. 解压到任意文件夹（例如 `D:\Apps`，保持压缩包内 `Voice2Text_2` 目录结构）；
4. 双击 **`Voice2Text_2.exe`** 启动。

**零黑框、零 Python 环境、零配置。** 首次启动会在程序目录自动生成干净的 `config/` 与 `logs/`；不需要安装 Python，也不需要打开命令行。

> 注意：请先把压缩包**完整解压**再双击 EXE，不要在压缩软件预览窗口里直接双击运行。

### 方式二 · 让 AI 一句话帮你自动装好 EXE

把下面这段 Prompt 整段复制给任意 AI 助手（Claude Code / Codex / Cursor / 豆包 / ChatGPT 均可）：

```text
请帮我在本机安装「Voice2Text_2」离线中文语音输入工具（Windows 10/11 64 位）。严格按下面步骤执行，装好后用双击 EXE 的方式启动，禁止用命令行 python 启动：
1. 打开 https://github.com/heyshou/Voice2Text_2/releases/latest ，下载 Voice2Text_2-v2.2.5-win64-full.zip。
   直链：https://github.com/heyshou/Voice2Text_2/releases/latest/download/Voice2Text_2-v2.2.5-win64-full.zip
2. 把压缩包解压到 %LOCALAPPDATA% ，解压后最终应得到 %LOCALAPPDATA%\Voice2Text_2\Voice2Text_2.exe（压缩包内已有 Voice2Text_2 顶层目录）。不要边解压边运行。
3. 在桌面创建快捷方式 Voice2Text_2.lnk，目标为 %LOCALAPPDATA%\Voice2Text_2\Voice2Text_2.exe ，起始位置为 %LOCALAPPDATA%\Voice2Text_2 。
4. 双击该桌面快捷方式启动一次，确认出现设置窗口，且没有黑色命令行窗口。
5. 完成后告诉我：EXE 路径、桌面快捷方式路径、是否启动成功。
禁止事项：不要运行 python / pip / python -m backend.app，不要安装 Python 环境，不要从源码编译；本工具是免安装的绿色 EXE。
```

### 方式三 · 开发者从源码编译 EXE

需要 Windows 10/11 64 位、Python 3.11 ～ 3.14（推荐 3.12，安装时勾选 `Add python.exe to PATH`）。

1. 克隆或下载本仓库，解压到任意目录；
2. **双击 `install_windows.bat`**；
3. 脚本会自动创建 `.venv`、安装 `requirements-build.txt`、执行 `scripts/build_release.py`，生成无黑框的 `dist\Voice2Text_2\Voice2Text_2.exe`，并创建桌面快捷方式后启动 EXE；

首次启动后到「设置 → 快捷键与离线状态」页面下载两个离线模型（Paraformer-zh + CT-Transformer，共约 522 MB），之后即可断网使用。

> 脚本全程不会用 `python -m backend.app` 启动界面，最终启动的一定是编译好的 EXE。

---

## 简明使用说明

| 操作 | 说明 |
| :--- | :--- |
| **按住说话** | 默认按 **F9** 按住开始录音，松开后识别并粘贴上屏 |
| **点按模式** | 设置页 → 快捷键 → 切换「按住 / 点按」，点按模式下按一次开始、再按一次结束 |
| **切换快捷键** | 设置页点击快捷键录制框，按任意键盘/鼠标组合键即可 |
| **选择麦克风** | 设置页选择输入设备；首次使用请在 Windows 设置中允许应用访问麦克风 |
| **术语纠错** | 在设置页维护 `glossary.yaml` 的 `hotwords`（热词）与 `replacements`（替换规则），或从文档/PDF/图片拖拽提取术语 |
| **数据位置** | 全部在程序目录：`config/`（设置、词库、历史）、`models/`（离线模型）、`logs/`（运行日志） |
| **卸载** | 关闭程序，删除整个 `Voice2Text_2` 文件夹即可（如开启过开机自启，请先在设置页关闭） |

**离线模型说明**：Release 开箱包已内置 `models/paraformer-zh`（int8，约 227 MB）与 `models/punct-ct-transformer`（约 294 MB），无需下载。源码编译版首次运行时在设置页点击下载即可，支持断点续传与国内镜像（hf-mirror.com）自动回退。

---

## 目录结构

```text
Voice2Text_2/
├── Voice2Text_2.exe          # 双击启动（无黑框）
├── Voice2Text_2.ico
├── _internal/                # PyInstaller 运行库
├── models/                   # 纯离线模型
│   ├── paraformer-zh/        # 中文语音识别
│   └── punct-ct-transformer/ # 离线标点
├── config/                   # 首次启动/首次保存时自动生成
│   ├── settings.local.yaml   # 个人设置
│   ├── glossary.yaml         # 个人术语与替换规则
│   ├── builtin_vocab.yaml    # 内置通用模糊词库
│   └── history.json          # 最近转录历史
└── logs/                     # 本地运行日志
```

源码仓库结构：

```text
backend/      # 后端：录音、ASR、标点、ITN、术语纠错、热键、上屏、托盘
frontend/     # 设置页与行内预览前端（原生 HTML/CSS/JS + WebView2）
scripts/      # 构建、下载模型、创建快捷方式、安装/打包脚本
tests/        # pytest 测试
config/       # 内置词库与空白默认模板
```

## 开发与测试

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
python -m pytest -q
```

需要 Python 3.11 ～ 3.14（64 位）与 Microsoft Edge WebView2 Runtime（Windows 11 自带；精简版 Windows 需手动安装）。

## 常见问题

- **双击没反应 / 一闪而过**：请确认已完整解压，而不是在压缩包内直接双击；并检查杀毒软件是否拦截了未签名 EXE。
- **提示缺少 WebView2**：安装 [Microsoft Edge WebView2 Runtime](https://developer.microsoft.com/en-us/microsoft-edge/webview2/) 后重试。
- **按下快捷键没反应**：检查快捷键是否被其他软件占用，或到设置页重新录制；确认程序正在托盘运行。
- **识别偶尔出现乱词**：请在有环境噪声时重试，程序会自动校准底噪；也可在设置页调整麦克风设备。
- **模型下载慢/失败**：程序会优先使用 hf-mirror.com 镜像，并支持断点续传；也可手动把模型目录放进 `models/`。

## 隐私

本工具不包含任何云端上传逻辑（可选的云端校对功能默认关闭，且需自行填写 API Key）。仓库与发布包中不包含开发者的个人设置、词库、历史记录或日志。运行时的个人数据只写入程序目录下的 `config/` 与 `logs/`。仓库内 `config/glossary.yaml` 只是空白模板（已写入 `.gitignore` 并用 `git add -f` 强制跟踪），个人词条不会被提交；测试使用的默认种子词库放在 `tests/seed_glossary.yaml`，仅作为测试夹具。

## 许可证

本项目基于 [MIT License](LICENSE) 开源，Copyright (c) 2026 heyshou。

离线模型权重来自 sherpa-onnx 官方发布（`csukuangfj/sherpa-onnx-paraformer-zh-2024-03-09`、`csukuangfj/sherpa-onnx-punct-ct-transformer-zh-en-vocab272727-2024-04-12`），遵循其原始许可证；本项目仅做打包分发。
