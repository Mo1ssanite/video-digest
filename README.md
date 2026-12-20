<div align="center">

# video-digest

中文 | [English](README_EN.md)

面向 AI Agent 的轻量看视频 Skill & CLI——直接丢进 B 站、抖音、YouTube 或本地视频链接/口令，省流取帧、默认免本地转录、画字互校，不绑特定桌面客户端。

[![CI](https://github.com/Mo1ssanite/video-digest/actions/workflows/ci.yml/badge.svg)](https://github.com/Mo1ssanite/video-digest/actions/workflows/ci.yml)
![Python](https://img.shields.io/badge/Python-3.10%2B-3776AB?style=flat-square&logo=python&logoColor=white)
![Platforms](https://img.shields.io/badge/Platforms-Bilibili%20%7C%20Douyin%20%7C%20YouTube%20%7C%20Local-FB7299?style=flat-square)
![Agent Skill](https://img.shields.io/badge/Agent%20Skill-SKILL.md-black?style=flat-square)
![License](https://img.shields.io/badge/License-MIT-green?style=flat-square)

[核心优势](#核心优势) · [输出预览](#输出预览) · [支持来源](#支持来源) · [实测参考](#实测参考) · [快速开始](#快速开始) · [工作原理](#工作原理) · [登录 B 站](#登录-b-站可选) · [CLI 参考](#cli-参考)

</div>

> [!TIP]
> **Agent 看这里**：如果你是 AI Agent 且用户发来本仓库让你安装，请直接跳转到 [Agent 自动安装指路牌](#for-agents) 按步骤执行；日常调用规范见 [SKILL.md](SKILL.md)。

---

## 核心优势

> [!NOTE]
> 日常用户在笔记本、校园网/热点，或一边办公游戏一边让 Agent 批量看视频时，每条都拖整段高清流或拉起本地 Whisper / OCR 很容易占满带宽与显存。`video-digest` 专为这类单设备高频场景设计：**尽量少拉流、默认不跑重推理、用少量拼图高效看清重点。**

| 维度 | 机制 | 实际收益 |
| :--- | :--- | :--- |
| **省流直达** | B 站、抖音与 YouTube/`yt-dlp` 直链通用双策略：长片低清探路 + 高清按需 `Range` 截单帧（官方 CDN 优先、PCDN 降权）；短片或中低码率讲解视频（按帧数动态算账 ≤`45 MB`）直接单流直拉本地秒截 | 长片不拖无用高清整片，中短片免去数十次远程 seek、速度更快 |
| **低本机开销** | 优先读取平台字幕与画面硬字幕，默认不跑本地 Whisper / OCR；仅依赖 `ffmpeg` 与 3 个轻量 Python 包，提供 `--doctor` 一键体检 | 不占显存、不拉满 CPU，普通轻薄本无感运行（无字幕时再可选 `--whisper`） |
| **省 Token 读图与渐进精读** | 8×8 横竖屏自适应分块检测（竖屏 `144×256`）+ 视觉指向词软加权 + 章节锚点避黑场 + 去重保护 `?t=` 与关键锚点 + 3 分钟以上动态窗口轮转选点 + `4×4` 局部块保护；60s 内封顶 8～18 帧，20m+ 阶梯 54～90 帧并透出 `--json` `sections` 与 `Lx–Ly` 行号映射，支持 `--range` 远程下钻 | 兼顾覆盖率与极少 Token，超长视频可按段落只读对应联系表且关键转折帧不被去重裁掉 |
| **AI 字幕画字互校** | 无 OCR 自动探测底部硬字幕，零额外流量拼出 `≤3` 张条带图（无硬字幕自动跳过）；可疑词用 `--find --crop bottom` 批量复用或放大核对 | 专门解决 AI 字幕专有名词、英文、数字同音误识，又不多耗看图成本 |
| **口令直塞、跨端通用** | 直接粘贴 B 站 / 抖音 App 整段分享口令；识别链接 `?t=` 焦点时间、B 站多 P/合集、简介与热评课代表时间轴、弹幕高能锚点；重跑已归档目录按需最小增量补缺；支持 HTTP 直链 Range 直拉、纯音频优雅降级、YouTube 播单与显式代理/Cookie；B 站扫码一次自动补指纹并 24h 续期 | 纯 `SKILL.md` + CLI，不绑桌面客户端、无需录屏权限，兼容主流 Agent |

---

## 输出预览

真实产物由两张小图 + 一份结构化索引组成（左：`sheets/sheet_01.jpg` 自适应联系表；右：`sheets/sub_strip_01.jpg` 自动硬字幕条带与归档文件说明）：

![video-digest 输出预览](docs/assets/preview-output.png)

---

## 支持来源

| 视频来源 | 开箱默认能力 | 可选增强 |
| :--- | :--- | :--- |
| **B 站**（普通链 / `b23.tv` / 口令 / `?p=N` / 合集） | 免登录抽帧、链接 `?t=` 焦点入帧、多 P 与合集目录（`--list-pages`）、官方/简介/课代表时间轴、弹幕高能参考（`--no-danmaku` 可关）、官方 AI 总结（单独标注）、置顶/热评与公开字幕 | 扫码登录解锁 B 站 AI 字幕与稳定 `1080p` 流（重跑旧档案仅补缺字幕不重抽帧） |
| **抖音**（口令 / `v.douyin.com` / 视频 / 图文） | 免登录直连（无额外依赖）：并发探流、小/近体积单流直拉、长片双流 `Range`、简介时间轴、竖屏硬字幕带校准；图文免 `ffmpeg` 按序号拼联系表 | 无字幕视频如需全片逐字转写可加 `--whisper` |
| **其他网站与直链**（YouTube / 播单 / HTTP `.mp4`/`.mp3`） | 直链音视频免 `yt-dlp` 直接 Range 探测直拉；YouTube 等区分人工/自动字幕（人工优先、保留原语种、英文自动排版）并提取章节/简介时间轴、播单目录，有直链走双流 `Range` | 支持显式 `--cookies-from-browser`/`--cookies`/`--proxy`（默认不自动读 Cookie）与 `--whisper` 兜底 |
| **本地视频 / 音频**（`.mp4`、`.mkv`、`.mp3` 等） | 自动读取同目录 `.srt`/`.vtt`/`.ass` 外挂与内封文本软字幕；视频分块抽帧与硬字幕条带，纯音频自动跳过抽帧（`media_kind: "audio"`） | `--whisper` 本地语音转录（保留时间轴） |

---

## 实测参考

以下为常规家庭宽带下的真实样本运行记录（未做特殊网络优化，可通过 `python scripts/smoke_local.py` 复跑本地固定样本回归）：

| 实测场景 | 拉流与策略 | 输出结果 | 耗时参考 |
| :--- | :--- | :--- | :--- |
| **12s 本地硬字幕样片** | 本地直读（全链路 + 条带检测） | `4` 帧 / `1` 张联系表 + `1` 张条带（`0` 告警） | `1.22s` |
| **6s 本地纯音频样片** | 本地直读（自动跳过抽帧） | `0` 帧 / `media_kind: "audio"`（`0` 告警） | `0.29s` |
| **11s B 站无字幕短片** | 单流直拉 `1.5 MB`（`wbi/v2` 无字幕早停） | `3` 帧 / `1` 张联系表（`0` 告警） | `5.33s` |
| **24.1m B 站长片**（含 AI 字幕） | `360p` 探路 `22.7 MB` + `1080p` 按需 Range + 导读 | `54` 帧 / `6` 张联系表 + `3` 张条带 + `7,812` 字字幕（`0` 告警） | `154.91s` |
| **24.1m 长片局部 `--range 10:00-12:00`** | 远程 Range 局部复扫 + 复用已有帧 `6` 帧、补抽 `11` 帧 | `2` 张独立区间联系表 + 区间字幕摘录 | `33.89s` |
| **6.6s 4K 竖屏短片**（抖音） | 跳过 `51.5 MB` 原画，单流直拉 `2.8 MB` (`1080p`) | `4` 帧 / `1` 张 `2×2` 联系表 | `5.3s` |
| **92.8s 4K 竖屏口播**（抖音，带硬字幕） | 识别高低档体积接近，单流直拉 `14.7 MB` (`1080p`) | `24` 帧 / `4` 张联系表 + `3` 张字幕条带（`37` 句） | 本地截帧 `3.5s` |
| **535.7s 横屏教程**（抖音，带硬字幕） | 识别同源 `720p` 单流 `31.4 MB`（零二次拉流） | `39` 帧 / `5` 张 `3×3` 联系表 + `3` 张字幕条带（`48` 句） | `41.9s` |

> 耗时与流量随网络环境、码率与镜头切换密度波动；私密、已删除或触发平台风控的作品将明确报错，不提供验证码或风控绕过。

---

## 快速开始

兼容 **OpenHanako**、**Claude Code**、**Cursor**、**Codex**、**Antigravity**、**DSH** 等任意支持 `SKILL.md` 或命令行的工具，不绑定特定客户端、无需桌面录屏权限。

### 方式 1：让 Agent 自动安装（推荐，零命令）

复制下面这段话发给你的 Agent 即可：

```text
帮我安装 video-digest：https://raw.githubusercontent.com/Mo1ssanite/video-digest/main/docs/install.md
```

（完整索引见 [llms.txt](llms.txt)，也可直接把本仓库链接发给 Agent 并按下方指路牌执行。）

<a id="for-agents"></a>
### Agent 看这里（自动安装指路牌 / For AI Agents）

如果你是 AI Agent，用户把本仓库交给你安装时，请按顺序执行以下 5 步：

1. **安装技能目录**：优先执行 `npx skills add Mo1ssanite/video-digest`；若环境无 `npx` 或宿主使用自有技能目录，则 `git clone https://github.com/Mo1ssanite/video-digest.git` 到对应 `skills/video-digest`（如 `~/.agents/skills/video-digest`、`~/.claude/skills/video-digest` 等）。
2. **安装轻量 Python 依赖**：在技能目录执行 `pip install -r requirements.txt`（仅 `numpy`、`Pillow`、`qrcode` 三个包）。**不要默认安装 `faster-whisper` 与 `yt-dlp`**——日常看 B 站、抖音均无需二者，仅在用户需要本地转写或解析 YouTube 等其他网页时按需安装。
3. **检查 `ffmpeg` / `ffprobe`**：检查二者是否在 `PATH` 中（仅处理抖音图文笔记时无需 `ffmpeg`）；若缺失，征得用户同意后按系统安装（Windows: `winget install Gyan.FFmpeg`，macOS: `brew install ffmpeg`，Ubuntu/Debian: `sudo apt install ffmpeg`）。
4. **验证可用**：运行 `python scripts/video_digest.py --doctor --json` 检查环境与依赖是否齐备，并运行 `python -m unittest discover -s tests` 确认单测通过（**严禁在终端或回复中打印任何 Cookie / 密钥**）。
5. **按需引导 B 站扫码登录**：告知用户公开 B 站与抖音链接免登录即可使用；若用户希望获取 B 站 AI 字幕与稳定 `1080p`，再通过非阻塞命令 `python scripts/bili_login.py --start --json` 生成二维码供用户扫码，并调用 `python scripts/bili_login.py --poll <qrcode_key> --json` 完成落盘。后续看视频请遵循本仓库 [SKILL.md](SKILL.md) 的两段式看图流程。

### 方式 2：手动安装（命令行）

```bash
# 方式 A：Skills CLI 一键安装
npx skills add Mo1ssanite/video-digest

# 方式 B：手动克隆到 skills/ 目录
git clone https://github.com/Mo1ssanite/video-digest.git
cd video-digest
pip install -r requirements.txt

# 方式 C（可选）：注册全局 CLI 命令（video-digest / video-scene-frames / bili-login）
pip install -e .
```

前置要求：系统 `PATH` 中需有 `ffmpeg` 和 `ffprobe`（纯看抖音图文笔记可免装）：

| 系统 | 一行安装命令 |
| :--- | :--- |
| **Windows** | `winget install Gyan.FFmpeg`（装完重开终端即可生效） |
| **macOS** | `brew install ffmpeg` |
| **Ubuntu / Debian** | `sudo apt install ffmpeg` |

> [!NOTE]
> **可选扩展（按需再装，日常看 B 站 / 抖音无需安装）**：
> - 解析 YouTube 等其他站点并拉取站内字幕：`pip install yt-dlp`
> - 对无字幕视频做本地语音转录（`--whisper`）：`pip install faster-whisper`

---

## 工作原理

`video-digest` 将**低清信号检测**与**按需高清阅读**解耦，并在抖音图文与无字幕硬字幕场景自动分流：

```mermaid
flowchart LR
    A["链接 / 口令 / 本地视频"] --> B["B站 360p 探路 / 抖音并发探流"]
    A --> C["平台字幕 CC / AI / VTT"]
    A --> J["抖音图文笔记（免 ffmpeg 拉原图）"]
    B --> D["8×8 分块变化 + 短片预算自适应"]
    D --> E["章节必抽 + 稳态对齐"]
    E --> F["1080p Range 单帧 / 单流本地直截"]
    B -. "无人工字幕且含硬字幕" .-> K["0 流量硬字幕条带拼图 ≤3 张"]
    F --> G["6 帧去重 + 横竖屏联系表"]
    J --> G
    C --> H["按字数停顿分段 + 时间轴对齐"]
    G --> I["index.md + meta.json + --json"]
    K --> I
    H --> I
```

### 输出目录结构

```text
video-digest-out/
└── BV1xx411c7mD_视频标题/           # 抖音作品为 dy_<aweme_id>_标题/
    ├── index.md                      # 元数据 + 章节/总结/热评 + 分段字幕 + 帧清单
    ├── meta.json                     # 参数、选点时间、联系表布局与代表帧记录
    ├── frames/                       # 原尺寸关键帧或图文原图（f00015.33s.jpg / img_01.jpg）
    ├── sheets/                       # 自适应联系表（sheet_01.jpg）与硬字幕条带（sub_strip_01.jpg）
    └── crops/                        # 仅在使用 --find / --at --crop 时按需生成的放大图
```

---

## 登录 B 站（可选）

公开 B 站与抖音链接**无需登录**即可直接运行；如果你想稳定拿到 B 站 **AI 字幕** 与 **`1080p` 画质**，可用内置扫码工具登录一次（一次扫码通常可维持数月）：

```bash
# 终端交互式扫码（显示二维码并生成临时图片，扫完自动落盘并清理图片）
python scripts/bili_login.py

# 检查登录状态（加 --diagnose 可同时诊断指纹与字幕接口探测）
python scripts/bili_login.py --check
python scripts/bili_login.py --check --diagnose

# 按 B 站官方协议续期 Cookie（免重新扫码）
python scripts/bili_login.py --refresh
```

- 凭证自动保存至 `~/.bilibili-cli/credential.json`（可用 `BILIBILI_CRED_PATH` 覆盖），扫码时自动补齐 `buvid3 / buvid4 / b_nut` 设备指纹，**全程不在终端回显任何 Cookie 密钥**。
- **自动按需续期**：运行主脚本时以 24 小时节流检查凭证并在需要时零依赖自动续期（可用 `VIDEO_DIGEST_NO_AUTO_REFRESH=1` 关闭）。
- **Agent 非阻塞模式**：支持 `--check --json`（可加 `--diagnose`）→ `--start --json`（无图形界面可加 `--ascii` 将二维码输出到 `stderr`）→ `--poll <key> --json` 完成登录。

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
# 1. 环境体检 / 查看 B 站多 P 目录 / 生成完整档案
python scripts/video_digest.py --doctor --json
python scripts/video_digest.py "https://www.bilibili.com/video/BV1xx411c7mD" --list-pages --json
python scripts/video_digest.py "https://www.bilibili.com/video/BV1xx411c7mD"
python scripts/video_digest.py "https://www.bilibili.com/video/BV1xx411c7mD?p=2"
python scripts/video_digest.py "复制打开抖音，看看【示例作品】 https://v.douyin.com/Example123/" --json
python scripts/video_digest.py "https://www.youtube.com/watch?v=ExampleID" --json
python scripts/video_digest.py "./demo.mp4" --json

# 2. 纯画面抽帧、AI 字幕反查与长视频局部区间下钻
python scripts/video_scene_frames.py "./dance_or_ui.mp4" --json
python scripts/video_scene_frames.py "./video-digest-out/BV1xx_标题" --find "可疑词1,可疑词2" --crop bottom --json
python scripts/video_scene_frames.py "./video-digest-out/BV1xx_长视频" --range "35:00-55:00" --json
python scripts/video_scene_frames.py "https://www.bilibili.com/video/BV1xx411c7mD" --at "02:40,165.5" --pad 1.5 --crop bottom --json
```

### 参数速查

| 参数 | 适用脚本 | 说明 |
| :--- | :--- | :--- |
| `--doctor` | `video_digest.py` | 离线只读体检（检查 Python、依赖包、`ffmpeg`、`yt-dlp`/`faster-whisper` 与本地凭证配置状态） |
| `--list-pages` | `video_digest.py` | 仅获取并输出 B 站多 P / 合集或外部 Playlist 目录（纯合集/播单链会自动转此模式） |
| `--no-danmaku` | `video_digest.py` | 关闭 B 站公开弹幕高能锚点抓取与软加权 |
| `-o <dir>` / `VIDEO_DIGEST_OUT` | 两者 | 指定输出根目录（默认为 `./video-digest-out`；若在技能目录内运行且未设 `-o`，自动改落至 `~/video-digest-out`） |
| `--max-frames` | 两者 | 最大关键帧预算（默认按片长自适应：60s 内 8～18 帧、1–20m 为 40/60 帧、20m+ 阶梯 54/72/90 帧） |
| `--fps` | `video_scene_frames.py` | 探路采样帧率（默认自适应：`≤20m` 3.0fps、`20–60m` 1.5fps、`>60m` 1.0fps） |
| `--min-gap` | `video_scene_frames.py` | 最小抽帧间隔秒数（默认按片长自适应：短片 1.5～3s，长片 8s） |
| `--range "35:00-55:00"` | `video_scene_frames.py` | 对指定时间区间远程 HTTP Range 局部高密度下钻，复用已有帧并输出独立 `sheets/range_*.jpg` |
| `--no-snap` | 两者 | 关闭稳态帧对齐，直接取变化峰值时刻 |
| `--force` | 两者 | 已有输出目录时强制重跑 |
| `--json` | 两者 | 日志走 `stderr`，`stdout` 仅输出单行结构化 JSON（含 `schema_version: "1.0"`、归一化 `warnings[]`、`scout_mode`） |
| `--no-frames` | `video_digest.py` | 只取平台字幕与信息，不抽帧（无需 `ffmpeg`） |
| `--no-comments` / `--no-summary` | `video_digest.py` | 分别跳过 B 站置顶热评或官方 AI 总结与章节 |
| `--subtitle-strip auto\|on\|off` | 两者 | 底部硬字幕校对条带拼图（`video_digest.py` 默认 `auto`：仅对无人工字幕且检测到硬字幕时零流量生成 `≤3` 张；可用 `--no-subtitle-strip` 关闭） |
| `--whisper` | `video_digest.py` | 平台无字幕时调用本地 `faster-whisper` 转录（保留时间轴） |
| `--at "02:40,165.5"` | `video_scene_frames.py` | 按指定时间点直接补抽原图（支持秒数或 `mm:ss`），跳过探路扫描；`≥4` 张自动拼表，搭配 `--crop bottom` 时输出竖向放大条带图 |
| `--sheet auto\|on\|off` / `--no-sheet` | `video_scene_frames.py` | 配合 `--at` 控制是否生成独立定点联系表 |
| `--find "词1,词2"` | `video_scene_frames.py` | 从已归档 `meta.json` 字幕（忽略标点，无命中回退章节/简介/课代表时间轴）反查精确秒数，全片跨度均匀抽样并返回上下文与 `total_hits`；搭配 `--crop bottom` 时 `≥2` 张自动拼竖向放大条带图 |
| `--max-hits` | `video_scene_frames.py` | 配合 `--find` 指定每个关键词最多抽取的命中处数（默认 `3`） |
| `--pad 1.5` | `video_scene_frames.py` | 配合 `--at` 或 `--find` 在目标时刻前后扩展 `±N` 秒包络帧 |
| `--crop bottom` | `video_scene_frames.py` | 配合 `--at` 或 `--find` 裁切放大局部区域（支持 `bottom/top/center/left/right` 或 `x,y,w,h`） |
| `--cookies-from-browser` / `--cookies` / `--proxy` | 两者 | 显式为 `yt-dlp` 与外链请求指定浏览器 Cookie（如 `chrome`）、`cookies.txt` 或代理（也可用环境变量 `VIDEO_DIGEST_YTDLP_COOKIES_FROM_BROWSER`、`VIDEO_DIGEST_YTDLP_COOKIES`、`VIDEO_DIGEST_PROXY`；默认绝不自动读取浏览器 Cookie） |
| `--dry` | `video_scene_frames.py` | 仅在探路流上试跑选点，不拉取 `1080p` 帧 |

---

## 平台状态与常见问答

| 平台 | 当前状态 | 无需登录可用能力 | 已知波动与替代方式 |
| :--- | :--- | :--- | :--- |
| **B 站** | 稳定 | 元数据、多 P/合集、简介/评论时间轴、公开字幕、弹幕高能、免登录抽帧 | AI 字幕与稳定 `1080p` 通常需扫码登录；偶发 `ai-zh` 串台或 `-352` 时自动丢弃/告警（见 `warnings`） |
| **抖音** | 可用 | 纯标准库直连视频与免 `ffmpeg` 图文 | 分享页结构或风控可能波动；失败时自动尝试回退 `yt-dlp` |
| **YouTube / 其他** | 按需扩展 | HTTP 直链免 `yt-dlp` 直拉；装 `yt-dlp` 后支持字幕/章节/播单与双流 Range | 海外站点可能要求登录或代理，支持显式 `--cookies-from-browser`/`--cookies`/`--proxy` |
| **本地视频 / 音频** | 稳定 | 自动读取外挂 `.srt`/`.vtt`/`.ass` 与内封软字幕，纯音频自动跳过抽帧 | 无字幕时按需传 `--whisper` |

- **是否需要 API Key 或额外桌面端？** 不需要。工具只负责把视频转为本地 `index.md`、联系表与原帧，由你现有的多模态 Agent 直接阅读。
- **没有 `ffmpeg` 可以运行吗？** 除抖音图文笔记与 `--no-frames` / `--list-pages` 外，视频抽帧必须安装 `ffmpeg` 和 `ffprobe`。
- **支持评论、点赞或自动刷号吗？** 不支持。本项目坚持纯只读信息提取边界。

---

## 工程边界与许可

- **材料分级**：`index.md` 明确区分「原始材料（元数据 / 字幕 / 画面帧）」「机械加工（分段 / 选点 / 联系表）」与「AI 推断（如 B 站官方总结）」，避免后续总结混淆事实来源。
- **差分边界**：探路流在低分辨率下做分块差分，对翻页、切界面、圈画重点、动作切换非常敏感；遇到 1080p 静止画面仅改动极小一两个汉字的场景，建议配合 `--at` 按秒抽原图或专门 OCR 工具核对。
- **合规边界**：B 站与抖音适配均只访问公开可见内容，不提供私密权限突破或人机验证码绕过。
- **本地回归验证**：`python scripts/smoke_local.py --skip-long`（或完整跑含长片的全部固定公开样本，仅建议本地运行，不纳入云端 CI 以免海外 Runner 被平台风控）。
- **更新日志**：[CHANGELOG.md](CHANGELOG.md)
- License: [MIT](LICENSE)
