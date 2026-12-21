---
name: video-digest
description: >-
  让 AI Agent 静默「看懂」视频：提取元数据、简介、章节、置顶热评、平台字幕与关键画面帧联系表，输出结构化 Markdown 档案与 JSON 路径清单。
  只要用户发来 B 站（含 b23.tv / ?p=N）、抖音（分享口令 / v.douyin.com / 视频或免 ffmpeg 图文）、本地视频或其他视频链接，且需要了解或引用视频内信息（即使未直说“看视频”，如照视频安装工具或整理要点），优先使用本技能静默提取，不要用浏览器打开播放页面。
  默认免转录、免登录即可运行公开视频；扫码登录可解锁 B 站 AI 字幕与 1080p 流。
  Triggers: 看这条视频, 看视频, 视频档案, 这条视频讲了什么, 视频总结, 抽帧, 画面帧, 视频截图, 关键帧, 联系表, 字幕提取, bilibili, douyin, video digest, analyze video, watch video
---

# Video Digest

把一条视频变成 AI Agent 可直接阅读与视觉检查的本地档案：**平台字幕 + 原尺寸画面帧 + 拼图联系表 + `index.md`**。

音频/字幕看不到 PPT、代码界面、参数面板、穿搭与镜头语言；只做纯抽帧或只做纯转录又容易丢上下文。本技能用低码率探路流找变化时刻，再按需截取高清关键帧并拼成带时间戳的联系表，让多模态 Agent 用极少读图次数看清整条片子。

## 1. 先选入口

| 需求类型 | 命令入口 | 说明 |
|---|---|---|
| **只看画面**（穿搭、舞蹈、动作、镜头构图、UI 操作录屏） | `python scripts/video_scene_frames.py <src> --json` | 不取字幕，直接分块差分抽帧 + 拼联系表 |
| **既听内容又看画面**（教程、评测、知识讲解、资讯） | `python scripts/video_digest.py <src> --json` | 平台字幕 + 画面帧 + 字幕对齐的 `index.md`（支持 `?t=` 焦点、多 P/合集、简介/评论区时间轴与弹幕高能；重跑 `--no-frames` 档案或登录后重跑自动最小补缺） |
| **只查 B 站多 P / 合集或外部播单目录** | `python scripts/video_digest.py <src> --list-pages --json` 或 `--no-frames --json` | 免 `ffmpeg` 快速看多 P / 合集 / Playlist 清单，或只拉字幕整理 `index.md`（纯合集/播单链会自动转目录模式） |
| **校对 AI 字幕错字 / 看清小字** | `python scripts/video_scene_frames.py <档案目录或原链> --find "词1,词2" --crop bottom --json` | 忽略标点反查（默认跨片均匀取 `3` 处，可用 `--max-hits` 调整，并返回 `total_hits` 与上下句）；复用或补抽高清帧，`≥2` 张同步拼竖向条带放大图 |
| **局部区间高密度下钻** | `python scripts/video_scene_frames.py <档案目录或原链> --range 35:00-55:00 --json` | 零整片重下，仅通过远程 Range 局部扫描指定时间段，复用已有帧并输出独立区间联系表 |
| **按时间点补抽原图** | `python scripts/video_scene_frames.py <src> --at 02:40,02:45 --crop bottom --json` | 跳过全片探路，直接截取指定 1080p 原帧（`≥4` 张默认自动拼 `sheets/at_*.jpg` 联系表，可用 `--sheet on/off` 或 `--no-sheet` 控制） |

判断原则：**如果把视频静音播放，我还需要看画面吗？**
- 只需要看画面 → `video_scene_frames.py`
- 既看画面又看讲解 → `video_digest.py`

> **轻量免转录原则**：默认只获取平台或本地文本字幕（B 站 CC/AI 字幕、`yt-dlp` 人工优先字幕、本地同目录 `.srt`/`.vtt`/`.ass` 外挂与内封软字幕）；无字幕时，Agent 可以直接通过联系表和画面帧读取屏幕内嵌字幕与图文信息。仅当用户明确要求语音转文字、且本机已安装 `faster-whisper` 时，才追加 `--whisper`。

## 2. Agent 标准工作流

> **0. 首次使用 / 首次配置必检（先核对 B 站登录态）**：首次配置本技能，或本会话**第一次**使用本技能（尤其是 B 站视频）前，先运行一次离线只读的 `python scripts/video_digest.py --doctor --json`（macOS/Linux 若无 `python` 请用 `python3`）：
> - **B 站登录态引导**：只要检测到 `bilibili_credential.configured: false`（或跳过 `--doctor` 直接运行后 JSON 返回 `anonymous_bili: true`），**必须主动向用户说明**：扫码登录 B 站对看懂 B 站视频非常关键（可解锁官方 AI 字幕与稳定 1080p，否则大多数讲解类视频会无字幕），凭证仅保存在本机 `~/.bilibili-cli/credential.json` 并支持自动续期、不经云端、无需提供密码或粘贴 Cookie，**并询问用户是否现在扫码登录**。用户同意则按第 4 节运行 `python scripts/bili_login.py --start --json` 展示二维码并 `poll` 落盘（登录后重跑同链接会自动增量补字幕、不重抽已有帧）；用户明确拒绝则尊重选择以匿名模式继续，本会话不再重复追问。
> - **依赖与 `ffmpeg` 自检**：缺依赖时在技能目录运行 `python -m pip install -r requirements.txt`（仅装 `numpy`/`Pillow`/`qrcode`，**不要默认装 `faster-whisper`**）；若报错缺 `ffmpeg`，征得用户同意后代装（Windows: `winget install Gyan.FFmpeg` 后开新终端刷新 PATH；macOS: `brew install ffmpeg`；Linux: `sudo apt install ffmpeg`）。

1. **执行脚本（加 `--json`）**（支持 B 站 `?p=N`/`?t=`、合集、App 分享口令、抖音视频与免 `ffmpeg` 图文、HTTP 直链音视频、本地视频/音频；建议用 `-o` 指定当前工作区，在技能目录内未传 `-o` 时自动改落 `~/video-digest-out`）：
   ```bash
   python scripts/video_digest.py "https://www.bilibili.com/video/BVxxxx" --json      # 分集加 ?p=N
   python scripts/video_digest.py "https://v.douyin.com/Example123/" --json           # 或整段分享口令
   python scripts/video_digest.py "/path/to/video.mp4" --json
   ```
   全时长参数自动适配（短片封顶 8～18 帧且小体积直拉，20m+ 长片阶梯扩至 54～90 帧并降探路 fps）。外链站点仅在显式传入 `--cookies-from-browser` / `--cookies` / `--proxy`（或设置 `VIDEO_DIGEST_YTDLP_*` / `VIDEO_DIGEST_PROXY`）时启用认证或代理，绝不自动读取浏览器 Cookie。

2. **解析 stdout JSON**：进度日志走 `stderr`，`stdout` 仅输出单行 JSON（含 `schema_version: "1.0"`），重点关注 `index_md`、`contact_sheets`、`subtitle_strips`、`frame_count`、`subtitle_source`、`is_long_video`、`sections`、`media_kind`、`scout_mode`、`focus_time`、`warnings`（如 `bili_subtitle_mismatch` 串台丢弃、`anonymous_bili_no_subtitles`）、`cache_upgraded`。

3. **渐进式阅读与画字互校**：
   - **看图顺序**：先看 `contact_sheets` 把握全片节奏，再按需读 `frames/` 中对应秒数原图；若返回 `subtitle_strips` 可顺手通扫硬字幕（误触装饰条忽略即可，下次加 `--no-subtitle-strip`）。
   - **长视频（`is_long_video: true`）**：先读 `--json` 中的 `sections` 映射或 `index.md` 头部导航表，**按关注段落只读对应 1～2 张联系表**并按标注 `Lx–Ly` 行号分段读字幕（避免一次吞全部大图和数万字浪费 Token）；高密或稀疏段用 `--range 35:00-55:00 --json` 零整片重下局部加密。
   - **AI 字幕互校红线（`subtitle_source == "AI字幕"`）**：凡遇①同音生造/语意突兀词、②中英混拼/专有名词疑似误识、③关键数字/命令/公式/人名、④置顶热评勘误，**优先核对画面不得脑补**；将通篇 2～5 个可疑词合并为**一次**批量调用（或已知秒数用 `--at 02:40 --pad 1.0 --crop bottom --json`）：
     ```bash
     python scripts/video_scene_frames.py <out_dir_或_src> --find "词1,词2,词3" --crop bottom --json
     ```

4. **串行约束**：多条 B 站视频必须逐条串行调用，避免同 IP 并发 Range seek 触发限流。

## 3. 输出结构

```text
<out_dir>/<视频目录>/
├── index.md         # 元数据 + 材料分级说明 + 分段字幕 + 带时间戳与字幕对齐的帧清单
├── meta.json        # 完整参数、点位、联系表布局、代表帧与被去重帧记录
├── frames/          # 原尺寸关键帧 JPEG（按时间戳命名，如 f00015.33s.jpg）
└── sheets/          # 自适应横竖屏网格联系表（sheet_01.jpg ...）
```

## 4. B 站扫码登录（可选，获取 1080p 与 AI 字幕）

公开 B 站视频无需登录即可抽帧；但 B 站的 AI 字幕和更高清流通常需要登录。**首次使用未登录**、遇到 `anonymous_bili: true`（尤其无字幕时）、或用户希望登录 B 站时，应主动向用户说明登录价值并询问是否现在扫码；**绝不要让用户把 `SESSDATA` / Cookie 粘贴进聊天框**，而是走官方扫码登录把凭证直接落盘到本地：

1. **检查登录状态与诊断**：
   ```bash
   python scripts/bili_login.py --check --json
   python scripts/bili_login.py --check --diagnose --json
   ```
   若返回 `status: "expired"`，说明本地凭证已失效，需按下面步骤重新扫码；日常使用会每 24 小时节流自动检查并按需调用官方协议续期（也可显式执行 `python scripts/bili_login.py --refresh --json`），尽量只需要首次扫码一次。遇到字幕空或疑似 `-352` 时可加 `--diagnose` 核对设备指纹与接口状态。
2. **生成二维码并交付给用户扫码（按宿主能力选择）**：
   ```bash
   python scripts/bili_login.py --start --json
   ```
   - **宿主支持发图**：直接把返回的 `qr_path` 二维码图片展示给用户。
   - **本地环境但宿主不支持发图**：提示用户直接打开 `qr_path` 路径下的本地图片，或在终端运行交互式 `python scripts/bili_login.py`。
   - **纯文本远端 / 无图形界面**：改用 `python scripts/bili_login.py --start --json --ascii`，从 `stderr` 获取 ASCII 方块二维码并用等宽代码块展示（避免折行变形）。**不要**让用户直接在电脑浏览器打开 `qr_url`（该链接仅供 B 站 App 扫码器或转成二维码图片识别）。
3. **轮询完成登录并落盘**：
   ```bash
   python scripts/bili_login.py --poll <qrcode_key> --qr-path <qr_path> --json
   ```
   登录成功后脚本会把凭证写入 `~/.bilibili-cli/credential.json`（不向终端或模型回显任何 Cookie 密钥），并自动清理临时二维码图片。

## 5. 关键机制说明

- **稳态帧对齐**：针对翻页动画、淡入淡出和转场模糊，检测到变化峰值后自动向前寻找回落稳定的清晰帧（可用 `--no-snap` 关闭）。
- **只标记，不删文件**：滑动窗口去重（压制口播里 A→B→A 反复切回的重复镜头）只将重复帧记为 `representative: false`，原始截图全部保留在 `frames/` 供回查。
- **匿名可用**：未登录时默认匿名请求公开视频，也可通过环境变量 `BILIBILI_COOKIE` 或 `BILIBILI_CRED_PATH` 指定凭证。

## 6. 材料分级与能力边界

- **材料分级**：`index.md` 严格区分「原始材料（平台元数据/字幕/画面帧）」、「机械加工（分段/选点/联系表）」与「AI 推断」，向用户转述视频观点或画面细节时应回查对应时间点证据。
- **能力边界**：探路流基于低分辨率分块差分，能稳定捕捉翻页、切换界面、圈画重点、动作变化与镜头切换；**无法捕捉** 1080p 画面上只改动一两个汉字的静止画面微调（那类场景需要专用 OCR）。
