<div align="center">

# video-digest

通用 Agent Skill & CLI：直接丢进 B 站、抖音或本地视频链接，不下载整片、不绑死特定客户端、默认免本地转录，更好地兼顾信息准确度、本机性能、省流与省 Token。

*Lightweight video-reading Agent Skill & CLI for Bilibili, Douyin, web links, and local videos.*

[![CI](https://github.com/Mo1ssanite/video-digest/actions/workflows/ci.yml/badge.svg)](https://github.com/Mo1ssanite/video-digest/actions/workflows/ci.yml)
![Python](https://img.shields.io/badge/Python-3.10%2B-3776AB?style=flat-square&logo=python&logoColor=white)
![License](https://img.shields.io/badge/License-MIT-green?style=flat-square)
![Agent Skill](https://img.shields.io/badge/Agent%20Skill-SKILL.md-black?style=flat-square)
![Bilibili](https://img.shields.io/badge/Primary-Bilibili-FB7299?style=flat-square)

[核心优势](#核心优势) · [快速开始](#快速开始) · [Agent 看这里](#for-agents) · [工作原理](#工作原理) · [登录 B 站](#登录-b-站可选) · [CLI 参考](#cli-参考)

</div>

> [!TIP]
> **Agent 看这里**：如果你是 AI Agent 且用户发来本仓库让你安装，请直接跳转到 [Agent 自动安装指路牌](#for-agents) 按步骤执行；日常看视频调用规范见 [SKILL.md](SKILL.md)。

---

## 核心优势

> [!NOTE]
> **为什么强调「实用、好用、无压力」？** 很多日常用户只有一台笔记本，常在校园网、手机热点，或一边打网游/办公、一边让 Agent 看很多条视频的场景下使用。如果每看一条都要下载整段高清视频，很容易带来明显的带宽抢占与累计流量消耗；再拉起本地 Whisper 语音转录或 OCR 识别，也会带来可观的 CPU/显存占用。`video-digest` 正是为这类单设备日常场景设计的——尽量少下载、默认免本地 Whisper/OCR 推理、用少量联系表高效看清重点。

| 维度 | 做法 | 实际效果 |
| :--- | :--- | :--- |
| **链接直达、极省流量** | 直接输入 B 站链接（无需提前下载整片，也无需挂着屏幕实时陪看），仅拉极小 360p 探路流扫描变化点，再对选中时刻按需 Range 截取 1080p 单帧 | 不拖几十上百 MB 高清整片，大幅省带宽、省硬盘 |
| **几乎不占本机性能** | 看 B 站多数情况直取平台 CC / AI 字幕 + 关键帧硬字幕校对，默认无需本地跑 Whisper / OCR，也不依赖 ImageMagick 等重型组件 | 不吃显存、不拉满 CPU / 内存，普通轻薄本无感运行（无字幕时才可选 `--whisper`） |
| **省看图 Token 兼顾准确度** | 8×8 分块抓 PPT 圈画 / 弹窗 + 稳态帧对齐避糊帧 + 6 帧去重 + 自动横竖屏联系表（横屏 ≤ `3×3` / 竖屏 ≤ `3×2`，尾页收缩） | 几张联系表看完一整条视频，减少纯字幕专有名词错字；小字再用 `--at` 按秒补帧 |
| **B 站全栈信息 & 扫码即用** | 支持普通链 / 短链 / 整段分享口令 / `?p=N` 分集 / WBI / 匿名 `buvid` / 节点避让 PCDN 容灾，自动收齐章节（锁进必抽帧）、官方 AI 总结（单独标注）与置顶热评 | 公开视频免登录直接跑；扫码一次自动落盘指纹并按需续期，免翻 Cookie |
| **跨 Agent 通用、零门槛装配** | 纯 `SKILL.md` + 轻量 Python CLI（仅 `ffmpeg` + 3 个小包），不绑定特定桌面客户端，无需悬浮窗或录屏权限 | 兼容主流 Agent，直接丢仓库链接即可按「Agent 看这里」自动装好 |
| **主攻 B 站，兼顾多源** | 本地视频开箱即用，YouTube 等其他网站通过可选 `yt-dlp` 自动拉取真实标题与 VTT/SRT 字幕 | 一套轻工具覆盖日常多数看视频场景 |

### 支持来源矩阵

| 视频来源 | 开箱默认能力 | 可选增强 |
| :--- | :--- | :--- |
| **B 站**（普通链 / `b23.tv` / `?p=N`） | 免登录抽帧 + 章节目录 + 官方 AI 总结 + 置顶/热评 + 公开字幕 | 扫码登录解锁 B 站 AI 字幕与稳定 1080p 流 |
| **抖音**（分享口令 / `v.douyin.com` / 视频 / 图文笔记） | 免登录直连解析（无额外依赖）：并发探流、小体积/近体积自动直拉免逐帧 seek、长片走双流 Range（全平台 60s 内短片自动收紧间隔并封顶 8～18 帧，含竖屏硬字幕带 `0.65–0.88` 校准）；图文免 `ffmpeg` 直接拼联系表 | 无字幕视频如需全片逐字转写可加 `--whisper` |
| **本地视频**（`.mp4` 等常见格式） | 直接场景抽帧 + 自动横竖屏联系表 | `--whisper` 本地语音转录（保留时间轴） |
| **其他网站**（YouTube 等） | 安装可选 `yt-dlp` 后自动拉取真实标题、站内 VTT/SRT 字幕与抽帧 | `--whisper` 兜底转录 |

---

## 快速开始

兼容 **OpenHanako**、**Claude Code**、**Cursor**、**Codex**、**Antigravity**、**DSH** 等任意支持 `SKILL.md` 或命令行的工具，不绑定特定客户端、无需桌面录屏权限。

### 方式 1：让 Agent 自动安装（推荐，零命令）

复制下面这段话发给你的 Agent 即可：

```text
帮我安装这个看视频技能：https://github.com/Mo1ssanite/video-digest
请按仓库 README 里的「Agent 看这里」步骤完成安装、轻量依赖配置、ffmpeg 检查和验证；不要默认安装本地语音转录模型，装完后再问我是否需要扫码登录 B 站。
```

或者懒得复制，**直接把本仓库链接丢给你的 Agent 并说一句“帮我装上这个技能”**，Agent 打开本页后会自动按下方指路牌完成配置。

<a id="for-agents"></a>
### Agent 看这里（自动安装指路牌 / For AI Agents）

如果你是 AI Agent，用户把本仓库交给你安装时，请按顺序执行以下 5 步：

1. **安装技能目录**：优先执行 `npx skills add Mo1ssanite/video-digest`；若环境无 `npx` 或宿主使用自有技能目录，则 `git clone https://github.com/Mo1ssanite/video-digest.git` 到对应 `skills/video-digest`（如 `~/.agents/skills/video-digest`、`~/.claude/skills/video-digest` 等）。
2. **安装轻量 Python 依赖**：在技能目录执行 `pip install -r requirements.txt`（仅 `numpy`、`Pillow`、`qrcode` 三个包）。**不要默认安装 `faster-whisper`**，仅在用户明确需要离线语音转录时再装；仅在用户需要解析 YouTube 等非 B 站网页链接时再装 `yt-dlp`。
3. **检查 `ffmpeg` / `ffprobe`**：检查二者是否在 `PATH` 中；若缺失，征得用户同意后按系统安装（Windows: `winget install Gyan.FFmpeg`，macOS: `brew install ffmpeg`，Ubuntu/Debian: `sudo apt install ffmpeg`）。
4. **验证可用**：运行 `python -m unittest discover -s tests` 确认通过，并运行 `python scripts/bili_login.py --check --json` 检查登录状态（**严禁在终端或回复中打印任何 Cookie / 密钥**）。
5. **按需引导 B 站扫码登录**：告知用户公开 B 站视频免登录即可使用；若用户希望获取 B 站 AI 字幕与稳定 1080p，再通过非阻塞命令 `python scripts/bili_login.py --start --json` 生成二维码供用户扫码，并调用 `python scripts/bili_login.py --poll <qrcode_key> --json` 完成落盘。后续看视频请遵循本仓库 [SKILL.md](SKILL.md) 的两段式看图流程。

### 方式 2：手动安装（命令行）

```bash
# 方式 A：Skills CLI 一键安装
npx skills add Mo1ssanite/video-digest

# 方式 B：手动克隆到 skills/ 目录
git clone https://github.com/Mo1ssanite/video-digest.git
cd video-digest
pip install -r requirements.txt
```

前置要求：系统 `PATH` 中需有 `ffmpeg` 和 `ffprobe`：

| 系统 | 一行安装命令 |
| :--- | :--- |
| **Windows** | `winget install Gyan.FFmpeg`（装完重开终端即可生效） |
| **macOS** | `brew install ffmpeg` |
| **Ubuntu / Debian** | `sudo apt install ffmpeg` |

> [!NOTE]
> **可选扩展（按需再装，日常看 B 站无需安装）**：
> - 解析 YouTube 等非 B 站网页链接并拉取站内字幕：`pip install yt-dlp`
> - 对无字幕视频做本地语音转录（`--whisper`）：`pip install faster-whisper`

---

## 工作原理

看视频工具常见要在「下载整片 / 本地跑重型转录 / 逐张喂图烧 Token」之间反复取舍。`video-digest` 面向「丢链接快速看懂 B 站」的高频场景，把**低清信号检测**与**按需高清阅读**拆开：

```mermaid
flowchart LR
    A[视频链接 / 本地文件] --> B[B站 360p 探路流 / 低清探路]
    A --> C[平台字幕 CC/AI/VTT]
    B --> D[8×8 分块最大变化检测]
    D --> E[章节必抽 + 峰值选点 + 稳态帧对齐]
    E --> F[1080p 流 ffmpeg -ss 按需 Range 取单帧]
    F --> G[6帧滑窗去重 + 自动横竖屏联系表]
    C --> H[按字数/停顿分段 + 时间轴对齐]
    G --> I[index.md + meta.json + --json 输出]
    H --> I
```

### 输出目录结构

```text
video-digest-out/
└── BV1xx411c7mD_视频标题/
    ├── index.md          # 元数据 + 章节 / 官方总结 / 热评 + 分段字幕 + 字幕对齐帧清单
    ├── meta.json         # 参数、选点时间、联系表布局、代表帧与被去重帧标记
    ├── frames/           # 原尺寸 JPEG（f00015.33s.jpg ...）
    └── sheets/           # 自适应横/竖屏网格联系表（sheet_01.jpg ...）
```

---

## 登录 B 站（可选）

公开 B 站视频**不需要登录**即可直接运行；如果你想稳定拿到 B 站 **AI 字幕** 与 **1080p 画质**，推荐用内置扫码工具登录一次（无需浏览器 F12 翻 Cookie，一次扫码通常可维持数月）：

```bash
# 终端交互式扫码（显示二维码并生成临时图片，扫完自动落盘并清理图片）
python scripts/bili_login.py

# 检查当前登录状态（加 --diagnose 可同时诊断指纹与字幕接口探测）
python scripts/bili_login.py --check
python scripts/bili_login.py --check --diagnose

# 按 B 站官方协议续期 Cookie（免重新扫码）
python scripts/bili_login.py --refresh
```

- 凭证自动保存至 `~/.bilibili-cli/credential.json`（可用 `BILIBILI_CRED_PATH` 覆盖），**扫码时会自动补齐并落盘 `buvid3 / buvid4 / b_nut` 设备指纹**，**全程不在终端输出任何 Cookie 密钥**。
- **自动按需续期**：使用 `video_digest.py` / `video_scene_frames.py` 时，会以 24 小时节流检查本地凭证并在需要时零依赖自动续期（免重复扫码；如需关闭可设环境变量 `VIDEO_DIGEST_NO_AUTO_REFRESH=1`）。
- **Agent 非阻塞模式**：支持 `--check --json`（可加 `--diagnose`）→ `--start --json`（返回二维码图片路径与 `qrcode_key`；纯文本终端环境可加 `--ascii` 将二维码输出到 `stderr`）→ `--poll <key> --json` 完成登录，以及 `--refresh --json` 手动续期。

<details>
<summary>服务器 / 容器等无交互环境：环境变量或手动 JSON 凭证</summary>

```bash
export BILIBILI_COOKIE="SESSDATA=xxx; bili_jct=xxx"
```

或手动放置 JSON 到 `~/.bilibili-cli/credential.json`（也可通过 `BILIBILI_CRED_PATH` 指定路径）：

```json
{
  "sessdata": "...",
  "bili_jct": "...",
  "buvid3": "...",
  "buvid4": "...",
  "b_nut": "..."
}
```

</details>

---

## CLI 参考

### 常用命令

```bash
# 1. 生成完整档案（B 站普通链 / b23.tv / ?p=N / 抖音分享口令或短链 / 本地视频 / 外链）
python scripts/video_digest.py "https://www.bilibili.com/video/BV1xx411c7mD"
python scripts/video_digest.py "https://www.bilibili.com/video/BV1xx411c7mD?p=2"
python scripts/video_digest.py "复制打开抖音，看看【示例作品】 https://v.douyin.com/Example123/" --json
python scripts/video_digest.py "./demo.mp4"
python scripts/video_digest.py "https://www.bilibili.com/video/BV1xx411c7mD" --json

# 2. 纯画面抽帧、按词校对与局部放大（跳过全片探路，适合核对公式 / 小字 / 可疑字幕）
python scripts/video_scene_frames.py "./dance_or_ui.mp4" --json
python scripts/video_scene_frames.py "./video-digest-out/BV1xx_标题" --find "可疑词1,可疑词2" --crop bottom --json
python scripts/video_scene_frames.py "https://www.bilibili.com/video/BV1xx411c7mD" --at "02:40,165.5" --pad 1.5 --crop bottom --json
```

### 参数速查

| 参数 | 适用脚本 | 说明 |
| :--- | :--- | :--- |
| `-o <dir>` / `VIDEO_DIGEST_OUT` | 两者 | 指定输出根目录（默认为当前目录下的 `./video-digest-out`） |
| `--max-frames 40` | 两者 | 最大关键帧预算 |
| `--no-snap` | 两者 | 关闭稳态帧对齐，直接取变化峰值时刻 |
| `--force` | 两者 | 已有输出目录时强制重跑 |
| `--json` | 两者 | 日志走 `stderr`，`stdout` 仅输出干净的结构化 JSON |
| `--no-frames` | `video_digest.py` | 只取平台字幕与信息，不抽帧（无需 `ffmpeg`） |
| `--no-comments` | `video_digest.py` | 不抓取 B 站置顶与高赞评论 |
| `--no-summary` | `video_digest.py` | 不抓取 B 站官方 AI 总结与章节目录 |
| `--subtitle-strip auto\|on\|off` | 两者 | 底部硬字幕校对条带拼图（`video_digest.py` 默认 `auto`：检测到硬字幕时从 360p 探路流零流量拼出，最多 3 张；可用 `--no-subtitle-strip` 关闭） |
| `--whisper` | `video_digest.py` | 平台无字幕时调用本地 `faster-whisper` 转录（保留时间轴） |
| `--at "02:40,165.5"` | `video_scene_frames.py` | 按指定时间点直接补抽原图（支持秒数或 `mm:ss`），跳过探路扫描 |
| `--find "词1,词2"` | `video_scene_frames.py` | 从已归档 `meta.json` 字幕反查精确秒数，优先复用已有截图或按需补抽原帧 |
| `--pad 1.5` | `video_scene_frames.py` | 配合 `--at` 或 `--find` 在目标时刻前后扩展 `±N` 秒包络帧 |
| `--crop bottom` | `video_scene_frames.py` | 配合 `--at` 或 `--find` 裁切放大局部区域（支持 `bottom/top/center/left/right` 或 `x,y,w,h`） |
| `--dry` | `video_scene_frames.py` | 仅在探路流上试跑选点，不拉取 1080p 帧 |

---

## 工程边界与许可

- 本工具生成的 `index.md` 会明确标注「原始材料 / 机械加工 / AI 推断」边界，避免后续总结混淆来源。
- 探路流在低分辨率下做分块差分，对翻页、切界面、圈画重点、动作切换非常敏感；但对于“1080p 静止画面仅改动极小一两个字”的场景，建议配合 `--at` 按秒抽原图或专门 OCR 工具核对。
- License: [MIT](LICENSE)
