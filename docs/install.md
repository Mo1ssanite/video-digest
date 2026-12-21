# video-digest 安装与升级指南（面向 AI Agent 与用户）

如果你是 AI Agent，收到用户发来的安装/升级请求时，请按以下 5 步执行，不要擅自安装重型本地模型。

## 1. 获取或升级仓库

优先方式（支持 `skills` CLI 时）：

```bash
npx skills add Mo1ssanite/video-digest
```

若无 `npx` 或宿主使用自有技能目录，则克隆或拉取到对应 `skills/video-digest` 目录（例如 `~/.agents/skills/video-digest`、`~/.claude/skills/video-digest` 等）：

```bash
# 首次安装
git clone https://github.com/Mo1ssanite/video-digest.git

# 升级已有安装
git -C <skill_dir> pull --ff-only
```

如需要全局 CLI 命令（`video-digest` / `video-scene-frames` / `bili-login`），可选执行：

```bash
# 在仓库目录内
pip install -e .
# 或使用 uv tool / pipx（从 GitHub 安装）
uv tool install "git+https://github.com/Mo1ssanite/video-digest.git"
```

## 2. 安装轻量依赖（仅 3 个包）

```bash
pip install -r requirements.txt
```

仅包含 `numpy`、`Pillow`、`qrcode`。  
**不要默认安装 `faster-whisper` 或 `yt-dlp`**——日常读取 B 站、抖音、本地文件与直链均不需要二者；仅在用户明确需要本地语音转录或解析 YouTube 等站点时按需安装（`pip install yt-dlp` / `pip install faster-whisper`）。

## 3. 检查 `ffmpeg` / `ffprobe`（必检）

除抖音图文笔记、`--list-pages`、`--no-frames` 外，视频抽帧**必须**安装 `ffmpeg` 和 `ffprobe`：

- Windows：`winget install Gyan.FFmpeg`（安装后重开终端以刷新 `PATH`）
- macOS：`brew install ffmpeg`
- Ubuntu / Debian：`sudo apt install ffmpeg`

缺失时应先征得用户同意，再执行对应安装命令。

## 4. 环境自检与离线测试

```bash
python scripts/video_digest.py --doctor --json
python -m unittest discover -s tests
```

macOS / Linux 若无 `python` 命令，请改用 `python3`。  
确认 `--doctor --json` 返回 `schema_version: "1.0"` 且 `required_packages`、`ffmpeg.ok` 符合预期，且离线单元测试全部通过。

## 5. 首次配置后主动引导 B 站扫码登录（强烈建议，可跳过）

完成第 4 步 `--doctor --json` 后，若看到 `bilibili_credential.configured: false`，请**主动告知用户**：扫码登录 B 站可解锁官方 AI 字幕与稳定 `1080p` 画质（否则多数 B 站讲解类视频会无字幕），凭证仅保存在本机并支持自动续期、不经云端、无需提供密码或粘贴 Cookie，并询问用户是否现在扫码登录。用户同意则按下方命令执行（**严禁**让用户在聊天中粘贴 Cookie/密钥，也**严禁**回显任何凭证内容）；用户选择跳过则尊重决定，以匿名模式继续。

```bash
python scripts/bili_login.py --check --json
python scripts/bili_login.py --start --json          # 纯文本/远端环境可加 --ascii
python scripts/bili_login.py --poll <qrcode_key> --qr-path <qr_path> --json
```

凭证会本地写入 `~/.bilibili-cli/credential.json`（可用环境变量 `BILIBILI_CRED_PATH` 覆盖）。日常调用规范请阅读仓库根目录的 `SKILL.md`。
