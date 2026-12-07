---
name: video-digest
description: |
  让 AI Agent 真正「看懂」视频：提取元数据 + 平台字幕 + 关键画面帧与自适应横竖屏联系表，输出结构化 Markdown 档案与 JSON 路径清单。
  支持 B 站（含 ?p=N 分集，360p 探路 + 1080p 按需 Range 取帧）、抖音（免登录支持分享口令 / v.douyin.com / 视频双流 / 图文笔记免 ffmpeg）、本地视频、以及其他视频站点（需 yt-dlp）。
  默认免转录、免登录即可运行公开视频：优先读平台字幕与画面内嵌硬字幕；扫码登录可解锁 B 站 AI 字幕与 1080p 流。
  Triggers: 看这条视频, 看视频, 视频档案, 这条视频讲了什么, 视频总结, 抽帧, 画面帧,
  视频截图, 关键帧, 联系表, 字幕提取, video digest, analyze video, watch video
---

# Video Digest

把一条视频变成 AI Agent 可直接阅读与视觉检查的本地档案：**平台字幕 + 原尺寸画面帧 + 拼图联系表 + `index.md`**。

音频/字幕看不到 PPT、代码界面、参数面板、穿搭与镜头语言；只做纯抽帧或只做纯转录又容易丢上下文。本技能用低码率探路流找变化时刻，再按需截取高清关键帧并拼成带时间戳的联系表，让多模态 Agent 用极少读图次数看清整条片子。

## 1. 先选入口

| 需求类型 | 命令入口 | 说明 |
|---|---|---|
| **只看画面**（穿搭、舞蹈、动作、镜头构图、UI 操作录屏） | `python scripts/video_scene_frames.py <src> --json` | 不取字幕，直接分块差分抽帧 + 拼联系表 |
| **既听内容又看画面**（教程、评测、知识讲解、资讯） | `python scripts/video_digest.py <src> --json` | 平台字幕 + 画面帧 + 字幕对齐的 `index.md` |
| **只要字幕不要图** | `python scripts/video_digest.py <src> --no-frames --json` | 只拉平台字幕并整理成带 `[mm:ss]` 分段的 `index.md` |
| **校对 AI 字幕错字 / 看清小字** | `python scripts/video_scene_frames.py <档案目录或原链> --find "词1,词2" --crop bottom --json` | 从归档字幕反查精确秒数，复用或补抽高清帧并输出底部放大裁切图 |
| **局部区间高密度下钻** | `python scripts/video_scene_frames.py <档案目录或原链> --range 35:00-55:00 --json` | 零整片重下，仅通过远程 Range 局部扫描指定时间段，复用已有帧并输出独立区间联系表 |
| **按时间点补抽原图** | `python scripts/video_scene_frames.py <src> --at 02:40,02:45 --crop bottom --json` | 跳过全片探路，直接截取指定 1～2 秒的 1080p 原帧（可选局部放大） |

判断原则：**如果把视频静音播放，我还需要看画面吗？**
- 只需要看画面 → `video_scene_frames.py`
- 既看画面又看讲解 → `video_digest.py`

> **轻量免转录原则**：默认只获取平台字幕（B 站 CC/AI 字幕，或 `yt-dlp` 拉取站点字幕）；无字幕时，Agent 可以直接通过联系表和画面帧读取屏幕内嵌字幕与图文信息。仅当用户明确要求语音转文字、且本机已安装 `faster-whisper` 时，才追加 `--whisper`。

## 2. Agent 标准工作流

> **首次运行前自检**：
> 1. **轻量 Python 依赖**：在技能目录执行 `python -m pip install -r requirements.txt`（仅安装 `numpy`、`Pillow`、`qrcode` 三个轻量包；**不要默认安装 `faster-whisper`**）。
> 2. **`ffmpeg` / `ffprobe`**：如果执行脚本时报错提示缺少 `ffmpeg`（普通用户的电脑默认通常未预装），先征得用户同意，再按系统代跑一行安装命令（Windows 装完后如提示找不到，开新终端窗口刷新 `PATH` 即可）：
>    - Windows：`winget install Gyan.FFmpeg`
>    - macOS：`brew install ffmpeg`
>    - Linux：`sudo apt install ffmpeg`

1. **运行脚本并加 `--json`**（相对本 Skill 目录执行）：
   ```bash
   python scripts/video_digest.py "https://www.bilibili.com/video/BVxxxx" --json
   ```
   多 P 视频直接带 `?p=N`：
   ```bash
   python scripts/video_digest.py "https://www.bilibili.com/video/BVxxxx?p=2" --json
   ```
   本地视频、抖音（支持视频与图文笔记，其中图文无需 `ffmpeg`）或其它平台链接：
   ```bash
   python scripts/video_digest.py "https://v.douyin.com/Example123/" --json
   python scripts/video_digest.py "/path/to/video.mp4" --json
   ```
   支持传入手机 App 直接复制的**整段分享口令**（含标题、emoji 与短链文本），脚本会自动提取其中的视频/图文链接；系统按全时长自适应调节参数（60s 内短片封顶 8～18 帧且小体积自动单流直拉，20m+ 长片阶梯放宽至 54/72/90 帧并降低探路采样 fps、分段局部归一化防后半段漏帧）。
   可用 `-o <输出根目录>` 或环境变量 `VIDEO_DIGEST_OUT` 指定输出位置（默认 `./video-digest-out`）。

2. **解析 stdout JSON**：
   脚本会把所有人类进度日志打印到 `stderr`，`stdout` 只输出一行干净的 JSON，包含：
   - `index_md`：完整档案路径
   - `contact_sheets`：联系表图片路径列表（自动识别横屏 / 竖屏；默认限制横屏最高 `3×3` ≤ `1920×1080`、竖屏最高 `3×2` ≤ `1350×1600`，尾页自动收紧且带大号 `mm:ss.s` 时间戳，对 Flash 档位视觉模型同样清晰）
   - `sheet_layout`：联系表布局（`orientation` / `cols` / `rows`）
   - `subtitle_strips`：可选硬字幕校对条带竖拼图路径列表（仅当无人工字幕且本地探路流检测到底部硬字幕时自动生成，0 额外流量，最多 3 张）
   - `frame_count`、`subtitle_source`、`subtitle_chars`

3. **先读联系表，再按需回读高清原帧**：
   - 先用读图工具读取 `contact_sheets` 中的拼图，快速浏览全片视觉节奏，并记住需要看清小字的格子的时间戳。
   - **若返回了 `subtitle_strips`**（仅在 AI 字幕或无字幕且检测到画面底部有烧录硬字幕时，由本地 360p 探路流零额外流量自动拼出，每张装 ≤ 16 句、最多 3 张），可直接顺手通扫完成整片双字幕互校；若原片底部实为静态/装饰文字误触，忽略即可（或下次传 `--no-subtitle-strip` 关闭）。发现极小字号发糊时再走下方 `--find --crop bottom` 从 1080p 流按需补抽。
   - 再去 `frames/` 目录读取对应时间戳的原尺寸图片（如 `f00157.67s.jpg`），避免把几十张大图一次性塞进上下文。
   - **长视频（`≥ 20 分钟` 或字幕 `≥ 8000 字`，JSON 返回 `is_long_video: true`）渐进式精读 SOP**：
     1. 先只读 `index.md` 头部与自动生成的 `## 分段导航（长视频导读）` 表格（按章节或 10/15 分钟切片，标注每段对应联系表文件名、帧数与精确字幕行号 `Lx–Ly`）；
     2. 用文件行范围读取逐段消化长字幕并对照该段联系表，避免一次性吞下数万字发生“中间遗忘”；
     3. 发现导航表中某段标注了 `可 --range 下钻`，或正文提到高密度推导/代码演示但首遍仅少数帧覆盖时，调用 `--range 35:00-55:00 --json` 零整片重下对该区间局部高密度补抽，直接看新生成的 `sheets/range_*.jpg` 与返回的 `transcript_excerpt`。
   - 配合读取 `index_md` 获取分段字幕、简介、视频章节目录、评论区精选（置顶/高赞常含课代表总结与勘误）、B 站官方 AI 总结（已单独标注来源，引用前需核对原片）以及带时间戳的帧上下文。
   - **AI 字幕画字互校红线（`subtitle_source == "AI字幕"` 时适用）**：
     - 凡遇以下 **4 类高危信号** 之一，在向用户下结论或引用专有信息前，**优先核对画面、不得凭空脑补**：
       1. 明显同音生造词或语意突兀词（如「蓝牙版式」「万元辅」）；
       2. 畸形中英混拼或疑似英文专有名词误识（如「就想要这ROPIC」）；
       3. 影响结论的关键数字、命令参数、公式、项目名或人名；
       4. 评论区置顶或高赞提示的 UP/课代表勘误。
     - **省 Token 批处理原则**：不要逐句校对；将通篇发现的 2～5 个可疑词合并进**一次** `--find` 调用批量取证（附近 `≤ 2s` 已有截图时 0 流量秒级复用，可配合 `--crop bottom` 看清底部硬字幕、或 `--pad 1.5` 防翻页扑空）：
       ```bash
       python scripts/video_scene_frames.py <out_dir_或_src> --find "词1,词2,词3" --crop bottom --json
       ```
     - 若已知确切秒数或核对无字幕画面，也可用 `--at 02:40,02:45 --pad 1.0 --crop bottom --json` 定点补抽（约 2 秒完成，不重扫全片）。

4. **多条 B 站视频必须串行处理**：
   B 站 CDN 对同一 IP 的并发 Range seek 敏感，并发容易触发限流或变慢。需要看多条视频时，逐条串行调用。

## 3. 输出结构

```text
<out_dir>/<视频目录>/
├── index.md         # 元数据 + 材料分级说明 + 分段字幕 + 带时间戳与字幕对齐的帧清单
├── meta.json        # 完整参数、点位、联系表布局、代表帧与被去重帧记录
├── frames/          # 原尺寸关键帧 JPEG（按时间戳命名，如 f00015.33s.jpg）
└── sheets/          # 自适应横竖屏网格联系表（sheet_01.jpg ...）
```

## 4. B 站扫码登录（可选，获取 1080p 与 AI 字幕）

公开 B 站视频无需登录即可抽帧；但 B 站的 AI 字幕和更高清流通常需要登录。当遇到 `anonymous_bili: true` 且无字幕、或用户希望登录 B 站时，**绝不要让用户把 `SESSDATA` / Cookie 粘贴进聊天框**，而是走官方扫码登录把凭证直接落盘到本地：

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
