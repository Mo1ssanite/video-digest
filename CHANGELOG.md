# Changelog

All notable changes to `video-digest` are documented in this file.

## [v1.4.1] - 2026-12-13

### Fixed & Refined
- **缓存命中 + `?t=` 焦点时间局部刷新**：重复传入带 `?t=` 的已归档链接时，若现有 `frames/` ±3s 内已有帧则零网络跳过并回传 `focus_time` 与 `focus_frame`；若缺失则仅补抽 1 帧并刷新 `index.md`、`meta.json` 与联系表（`focus_updated: true`）。
- **弹幕高能克制分档**：有字幕的 ≥3 分钟视频精简为最多 3 条高能时段且仅作软加权；无字幕视频保持最多 5 条（无官方章节时前 3 点保底入帧）。
- **课代表时间轴双向解析**：`extract_comment_timeline()` 兼容「标题在前，时间在后」与「时间在前，标题在后」两种评论写法。
- **`--find` 章节落点防黑场微偏**：回退命中章节/课代表时间轴且未传 `--pad`（跨度 ≥6s）时，自动向后微偏 `+1.5s` 避开转场黑场；若起点附近已有帧仍直接复用。
- **`--at` 搭配 `--crop` 智能拼图**：细长裁切（宽高比 >2.5，如 `bottom`/`top`）自动拼成竖向条带图（宽 960px 不缩糊，`mode: "crop_strips"`），常规方框裁切拼成网格联系表（`mode: "crop_grid"`）。
- **外部播单 `--list-pages` 与直链目录防撞名**：显式 `--list-pages` 现在支持 `watch?v=...&list=PL...` 播单链接；HTTP 直链目录名加入 8 位规范化 URL 哈希（忽略 `t`/`start` 等时间戳参数），避免不同站点同名文件互相覆盖。
- **`pyproject.toml` 清理**：从 `py-modules` 中移除开发回归脚本 `smoke_local`。

## [v1.4.0] - 2026-12-13

### Added
- **链接焦点时间戳识别**：解析 URL query/fragment 中的 `t` / `start` / `time_continue` / `start_progress`（支持 `123`、`2m10s`、`1h02m03s`、`02:10`、`#t=90`），在 `index.md` 元信息中标注并确保该时刻附近强制入帧。
- **B 站热评“课代表时间轴”自动提取**：零额外请求从已抓取的置顶/高赞评论中保守提取递增时间轴（≥3 条），无官方章节时在 `index.md` 展示「评论区时间轴」、接入长视频导读与选帧加权，并支持 `--find` 回退检索章节/课代表时间轴。
- **B 站弹幕高能锚点**：免登录读取公开弹幕 XML，按自适应时间桶检测高能密度尖峰（过滤片头噪声，提取代表短语），在无字幕或 ≥3 分钟视频中作为软加权信号与 `index.md` 参考段落（可用 `--no-danmaku` 关闭）。
- **HTTP 直链视频 Range 直拉与纯音频优雅降级**：直链 `.mp4`/`.webm`/`.mkv`/`.mov` 免 `yt-dlp` 直接走 64KB Range 探测与单流/双流取帧；本地或直链纯音频（含带专辑封面 `attached_pic` 的 `.mp3`）在 `video_digest.py` 中自动跳过抽帧并输出 `media_kind: "audio"`。
- **B 站合集 / YouTube Playlist 目录识别**：`--list-pages` 扩展支持 B 站独立合集 URL 与外部播单 URL；纯合集/纯播单链接可自动识别并输出目录；单条 B 站视频在 `index.md` 标注所属合集信息。
- **`--at` 多点自动拼联系表**：新增 `--sheet auto|on|off` 与 `--no-sheet`，默认 `≥4` 张定点帧自动拼成独立 `sheets/at_*.jpg` 联系表，不覆盖主档案 `sheet_01.jpg`。
- **工程门面与本地回归**：新增可选 `pyproject.toml`（保留零安装直接运行 `python scripts/...` 默认方式）、`CHANGELOG.md` 与 `scripts/smoke_local.py` 本地固定样本回归（含合成纯音频用例）。

### Changed
- **模块二期瘦身与平台管线统一**：新增 `scripts/media_source.py`、`scripts/sheet_renderer.py` 与 `scripts/ytdlp_source.py`，精简 `scripts/video_scene_frames.py` 并保持外部符号与既有单测 mock 契约兼容；拆分 `tests/` 为 3 个模块。
- **B 站字幕 `wbi/v2` 优先早停与输出目录保护**：优先请求 `x/player/wbi/v2`（权威返回空列表早停，无字幕省约 7s，避免旧接口串台），`-352` 立即透传；在技能目录内未传 `-o` 时自动改落 `~/video-digest-out`。

## [v1.3.0] - 2026-12-10
- **YouTube / `yt-dlp` 双流省流与章节接入**：过滤 HLS/DASH，有直链时自动走低清探路 + 高清 Range seek 及 `--range` 远程下钻，失败自动回退整段下载。
- **B 站多 P 目录与 `--list-pages`**：`index.md` 自动渲染分 P 目录（>30 P 智能省略），新增免 `ffmpeg` 的 `--list-pages --json`。
- **一键离线体检 `--doctor [--json]`**：只读检查 Python、必需依赖、`ffmpeg`/`ffprobe`、可选扩展及本地凭证状态（零密钥泄露）。
- 新增原创合成预览图 `docs/assets/preview-output.png` 与英文 `README_EN.md`。

## [v1.2.1] - 2026-12-07
- 将 `pick_points()` 分段局部归一化门槛从 `>=20m` 下探至 `>=3m（180s）`，采用动态自适应窗口与跨窗口轮转取点，避免“高能混剪 + 安静讲解”混排时讲解段画面不足。

## [v1.2.0] - 2026-12-07
- 全时长自适应帧预算与探路 fps（60s 内 8–18 帧、20m+ 阶梯 54/72/90 帧）。
- 全长度视觉指向词软加权、`index.md` 精确 `Lx–Ly` 分段导读表、远程 `--range` 局部下钻。

## [v1.1.2] - 2026-12-07
- B 站小体积/近体积短片复用单流高清直拉快路径，免去逐帧远程 seek。

## [v1.1.1] - 2026-12-06
- 短视频帧预算封顶、抖音并发探流、单流快路径与竖屏硬字幕带校准。

## [v1.1.0] - 2026-12-06
- 新增免登录抖音视频（双流/单流直拉）与免 `ffmpeg` 图文支持。

## [v1.0.4] - 2026-12-06
- 新增无 OCR 自动底部硬字幕探测与零额外流量 `360p` 字幕条带拼图（`≤3` 张）。

## [v1.0.3] - 2026-12-06
- 新增 `--find` 字幕反查帧、`--pad` 包络扩展、`--crop` 局部放大与 AI 字幕互校指引。

## [v1.0.2] - 2026-12-06
- 非 UTF-8 控制台安全输出（`safe_print`）及离线单测 `ffmpeg` 隔离。

## [v1.0.1] - 2026-12-06
- B 站设备指纹自动补齐（`buvid3`/`buvid4`/`b_nut`）、`-352` 识别与可移植性改进。

## [v1.0.0] - 2026-12-05
- 首个公开版本：B 站 / 外部 URL / 本地视频分块差分抽帧、稳态对齐、自适应横竖屏联系表、平台字幕与扫码登录。
