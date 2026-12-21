# Changelog

All notable changes to `video-digest` are documented in this file.

## [v1.6.3] - 2026-12-21

### Improved
- **首次使用 B 站登录引导**：在 `SKILL.md` 工作流开头新增首次使用/首次配置必检说明（先跑 `--doctor --json`，未配置本地凭证或返回 `anonymous_bili: true` 时主动告知用户扫码登录可解锁 B 站官方 AI 字幕与稳定 1080p，并尊重用户匿名跳过），同步更新 `docs/install.md` 第 5 节与 `video_digest.py` 的 `run_doctor()` 提示文本。

## [v1.6.2] - 2026-12-20

### Fixed
- **裸 BV 号识别**：`bili_common.is_bili()` 识别 `BVxxxxxxxxxx` 及带查询参数（如 `?p=2`）的裸 BV 输入（排除本地同名文件），避免落入本地文件分支并污染缓存；`--list-pages` 同步支持裸 BV 号。
- **本地路径前置校验**：`video_digest.py` 在缓存检查前与 `gather_local()` 开头校验路径存在且非目录，缺失文件抛出 `FileNotFoundError`，目录抛出 `IsADirectoryError`，不再生成 0 秒空档案。
- **`--at` 档案目录兼容与空帧报错**：`video_scene_frames.py` 的 `grab_at()` 支持传入含 `meta.json` 的已归档目录（读取原始来源并直接复用该目录输出），拒绝普通目录，且未抽取到任何帧时显式报错。

## [v1.6.1] - 2026-12-20

### Added & Improved
- **B 站 `ai-zh` 字幕串台与极端语速拦截**：新增 `validate_subtitle_segments()`，不再受 `cid_in_url` 限制，统一拦截时长显著越界（`> max(dur*1.15+15, dur+20)`）与 AI 字幕密度异常（≥80 单元且 `>16 词/秒`）；`get_subtitles_full()` 新增可选 `warnings_out`（含 `-352` 风控告警），异常丢弃时在 `index.md` 与 `--json` 中明确提示。
- **`--json` 稳定契约与全覆盖回跳时间戳**：全部 `--json` 出口统一新增 `schema_version: "1.0"`、归一化 `warnings[]`（`[{"code", "message"}]`）与 `scout_mode`；强化 `bili_jump()` 在拼接新时间戳前移除旧 `t=` 参数，并为 `index.md` 焦点时间与官方 AI 总结大纲/要点补齐可点击跳转链接。
- **Agent 自装与分发完善**：新增 `docs/install.md` 与 `llms.txt`，完善 `pyproject.toml` PyPI 元数据，并在中英文 README 增补平台支持状态与常见问答。

## [v1.6.0] - 2026-12-18

### Added & Improved
- **简介时间轴自动提取**：抽离通用 `extract_text_timeline()`，在 B 站、抖音、YouTube/`yt-dlp` 无官方章节时按「官方章节 > 作者简介 > 评论区课代表」优先级自动从简介提取时间轴，标注 `## 视频章节（提取自简介）` 并接入选帧加权与导读导航。
- **章节锚点避黑场与去重保护**：新增 `_settle_chapter_anchor()` 在开启稳态对齐时将落在片头黑屏或淡入转场的章节锚点微移至 `<= +2.5s` 首个清晰稳态帧（`?t=` 焦点时间严格保持原秒数）；`dedupe_frames()` 新增 `protected_times`，强制保护 `?t=` 焦点帧与章节锚点不被重复帧过滤或 `max_keep` 裁剪丢弃。
- **`--find` 精度与拼图增强**：检索归一化忽略标点与空白（如 `CUDA-12.4` / `CUDA 12.4`）；长视频高频命中默认全片首/中/尾均匀代表抽样（可用 `--max-hits` 调整），`--json` 返回 `term_summary`（含 `total_hits`、`all_hit_times`、`truncated`）及每条命中的 `context_before`/`context_after`；搭配 `--crop bottom` 命中 `≥2` 帧自动拼出竖向放大条带图。
- **缓存最小增量升级与统一 JSON 契约**：重跑命中缓存时按需仅补缺失部分——旧档 `--no-frames` 缺帧时只补帧，上次匿名无字幕而本次登录后拿到字幕或追加 `--whisper` 时只补字幕并刷新索引，已有帧不重抽（`--json` 返回 `cache_upgraded` 并统一 4 类出口字段）。
- **外链排雷与显式认证/代理**：修复非直链外链 `--no-frames` 误强检查 `ffmpeg` 及命中缓存前提前拉字幕的问题；新增显式 `--cookies-from-browser`、`--cookies`、`--proxy` 及环境变量支持（默认绝不自动读浏览器 Cookie），增强风控/超时诊断并在 `--doctor` 输出只读脱敏配置状态。

## [v1.5.0] - 2026-12-14

### Added & Improved
- **多语种字幕自适应排版 & `.ass` 解析**：英文/拉丁语字幕不再插入中文全角 `，` 和 `。`，段间按词补空格、按句末或停顿分段；新增 `.ass`/`.ssa` 字幕解析（清理样式标签）。
- **YouTube 人工字幕优先于机翻 & 原语种兜底**：区分人工 `subtitles` 与自动 `automatic_captions`，优先人工原语种/中英并直接拉取直链减少一次 `yt-dlp` 启动；无人工时保留原语种自动字幕（如 `en-orig`）并标为 `AI字幕` 触发互校，日/韩/德/法等原声无中英时不再丢弃原字幕。
- **本地视频外挂 & 内封软字幕读取**：自动优先读取同目录同名 `.srt`/`.vtt`/`.ass`/`.ssa` 外挂字幕；未命中时通过 `ffprobe` + `ffmpeg` 提取容器内封文本软字幕流（自动跳过 PGS/VobSub 等图形字幕）。
- **竖屏 `144×256` 采样 & 去重 `4×4` 局部块保护**：竖屏视频改用 `144×256` 分块扫描，恢复 9:16 网格比例；`dedupe_frames` 在 16×16 全局均值基础上增加 4×4 局部块最大差保护（默认阈值 `12.0`），避免 PPT/代码录屏局部弹窗变化被误去重。
- **B 站 `wbi/v2` 去重合并 & 动态算账单流快路径**：`gather_bili` 单次调用 `x/player/wbi/v2` 同时拿齐字幕与章节；`should_prefer_single_high()` 新增帧数驱动的流量对比模型（高清 ≤45MB 且总成本接近低清探路+N 次远程 seek 时自动走单流本地秒截）。
- **长视频 `--json` 精简 `sections` & `?t=` 缓存收紧至 `±1.0s`**：长视频 `--json` 输出每段 `start`/`end`/`label`/`lines`/`frame_count`/`sheets` 映射，按需读对应联系表即可；重复带 `?t=` 的缓存命中复用窗口收紧至 `±1.0s`。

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
