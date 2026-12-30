# ASMR.one Downloader

**A macOS automation pipeline for downloading works from an ASMR.one Marked playlist, preparing Apple Music metadata, and monitoring Apple Music cloud uploads.**

这是一个面向 macOS 的 ASMR.one Marked → 本地音频 → Apple Music 云端资料库自动化工具。仓库只包含程序、公开配置模板和测试，不包含音声文件、账号凭据或个人播放列表资料。

## 功能概览

- 按指定 Marked 播放列表顺序读取作品，并核验作品列表和分页快照的一致性。
- 按配置的音频格式优先级选择完整音轨；默认排除名称或目录明确标注为 no-SE / no-BGM 的版本。
- 通过 ASMRManager 与 aria2 下载，并检查实际落盘文件；支持识别已有 aria2 任务、断点续传和下载资源恢复，避免重复提交同一音轨。
- 依据作品年龄分级设置 Apple Music Genre；写入专辑、艺人、曲目序号、封面和可选注释。
- WAV、FLAC 等来源转换为 M4A；MP3 默认保留 MP3。已有 M4A 在单文件阈值内时保留音频流，仅写入元数据。
- 对可无损转换的来源优先尝试 ALAC，并通过解码后 PCM SHA-256 比对验证音频内容；无法通过无损验证时回退 AAC。
- 分小批次导入 Music.app，逐首保存导入回执，并持续查询 iCloud Music Library 状态。
- 只有所有登记音轨都确认处于 Uploaded/Matched 等成功状态后，才释放本地文件并从 Marked 移除相应作品。
- 对无法确认的曲目保留本地文件和 Marked 条目，标记为需要人工检查，不把未知状态当成成功。

## 工作流程

1. 读取配置的 Marked 列表，并按列表顺序处理作品。
2. 获取作品详情和音轨清单，应用 no-SE / no-BGM 与格式优先级规则。
3. 下载完整音轨到暂存目录；发现已有任务时先复用，不盲目创建重复任务。
4. 检查实际下载结果，转换或保留音频格式，并写入、回读验证元数据。
5. 将正式目录中的文件按导入批次送入 Music.app。
6. 逐首核验 Music 曲目的 persistent ID 和云端状态。正常的 Uploading/Pending 状态会继续轮询；失败、未知或无法唯一识别的记录会被隔离。
7. 每部作品的音轨都确认云端上传成功后，程序才执行本地作品目录清理，并按配置从 Marked 移除该作品。

### 重要：本程序会删除本地文件并修改云端状态

默认配置会把作品的 ASMR.one 个人评分设为 **3 星**，随后将收听进度标记为 **listened**。当 Apple Music 云端状态全部确认成功后，程序会删除对应的本地作品目录，并从指定 Marked 列表移除该作品。

这不是仅下载或只读脚本。请先备份重要音频，并确认 Apple Music 已启用“同步资料库”。云端状态未确认、出现重复曲目、路径冲突或需要人工核验时，程序应保留源文件和 Marked 条目，而不是强行清理。

## 运行平台与测试环境

### 实际工作环境

本项目主要面向 macOS。当前开发/运行设备记录的环境如下：

| 项目 | 环境 |
|---|---|
| 操作系统 | macOS，Darwin 27.0 |
| CPU 架构 | Apple Silicon / arm64 |
| Python | Homebrew Python 3.12.16 |
| ASMRManager | 2.10.2，使用 aria2 extra；保持 2.x 兼容分支 |
| 下载器 | aria2，本机 JSON-RPC，默认端口 6800 |
| 音频工具 | FFmpeg 与 ffprobe |
| ASMR.one CLI | `asmrone`（独立命令行工具；本机版本号未在发布记录中固定） |
| Apple Music | macOS Music.app、AppleScript / Apple Events |
| Shell | zsh |

这张表记录的是项目开发机的实际环境，不代表所有 macOS 版本或硬件都完成了兼容性测试。尤其是 Music.app 云端同步，只能在真实 macOS 用户资料库中验证。

### 自动化测试环境

GitHub Actions 使用 `ubuntu-latest` 和 Python 3.12 执行 Python 编译检查及 unittest。单元测试主要 mock 外部 CLI、aria2 和 Music 行为；Linux CI **不**代表支持 Linux，也不能代替 macOS 上的 Music.app、Apple Events、ASMR.one 登录及 iCloud 上传实测。

## 平台与依赖限制

- **仅面向 macOS。** 主程序使用 macOS AppleScript / `/usr/bin/osascript`、Music.app 和文件锁；Windows、Linux 未作为运行平台支持。
- Python 3.12 推荐作为统一运行版本。主程序使用标准库 `tomllib`，并依赖 Mutagen 处理 MP3/M4A 元数据。
- 需要可用的 `asmr`、`asmrone`、`aria2c`、`ffmpeg` 和 `ffprobe` 命令。
- ASMRManager 需使用 2.x 兼容分支；本项目工作环境为 2.10.2。ASMRManager 3.x 对模块进行了大幅重构，不应假定与本项目兼容。参见 [ASMRManager on PyPI](https://pypi.org/project/ASMRManager/)。
- `asmrone` 是独立 CLI。可参考 [asmrone-rs](https://github.com/fireinrain/asmrone-rs) 的安装说明；使用前请确认命令版本仍支持本程序调用的登录、播放列表、作品详情及评分接口。
- 需要有效的 ASMR.one 账号、目标 Marked 列表的访问权限，以及正确的本地 CLI 登录状态。
- 需要本机 Music.app 已登录 Apple 账户并开启“同步资料库”；首次运行时，macOS 可能要求允许终端或快捷指令控制 Music.app。
- ASMR.one API、镜像、下载地址和 Apple Music 云端状态可能变化；限流、网络波动或云端处理延迟会影响运行时长。

## macOS 安装

先安装系统级工具：

```bash
brew install python@3.12 pipx aria2 ffmpeg
```

安装 ASMRManager 2.x：

```bash
pipx ensurepath
pipx install --python "$(brew --prefix python@3.12)/bin/python3.12" 'ASMRManager[aria2]<3'
```

另外安装并配置独立的 `asmrone` CLI，确认以下命令都能在终端执行：

```bash
command -v asmr
command -v asmrone
command -v aria2c
command -v ffmpeg
command -v ffprobe
python3.12 --version
```

克隆项目并创建隔离 Python 环境：

```bash
mkdir -p "$HOME/bin"
cd "$HOME/bin"
git clone https://github.com/trustps0912-ux/asmr-one-downloader.git
cd asmr-one-downloader

python3.12 -m venv .venv
.venv/bin/python -m pip install --upgrade pip
.venv/bin/python -m pip install -r requirements.txt

cp config.example.py config.py
chmod 700 config.py
```

编辑本地配置：

```bash
nano config.py
```

至少需要设置：

- `PLAYLIST_ID`：你自己的 Marked 列表 ID。公开模板故意不包含任何真实 ID。
- `PLAYLIST_NAME`：该列表在账号中的准确名称；系统 Marked 列表通常为 `__SYS_PLAYLIST_MARKED`。
- `CAPACITY_LIMIT_GB`：正式下载目录的容量上限，单位为十进制 GB。
- 其他音频格式、Genre、注释及导入批次参数按自己的资料库习惯调整。

默认使用本机 ASMRManager / asmrone 凭据。不要把账号密码、访问令牌、aria2 RPC secret 或个人播放列表 ID 提交到 Git。

## ASMRManager 与 aria2 配置

程序会读取以下本机配置文件：

- `~/Library/Application Support/asmrmanager/config.toml`
- `~/Library/Application Support/asmrone/config.toml`

ASMRManager 配置至少需要满足以下条件：

| 配置项 | 要求 |
|---|---|
| `download_path` | 与 `config.py` 中的 `STAGING_PATH` 相同 |
| `storage_path` | 与 `config.py` 中的 `TARGET_PATH` 相同 |
| `download_method` | `aria2` |
| `fetch_cover` | `false`；封面由本程序单独获取 |
| `aria2_config.host` | 本机地址：`http://localhost` 或 `http://127.0.0.1` |
| `aria2_config.port` | 默认 `6800` |
| `aria2_config.secret` | 你自己的 RPC 密钥；不得公开 |

`asmrone` 的镜像配置需要与本项目实际调用的 API 地址一致。开发环境使用 `mirror-200`；切换镜像前应先确认登录令牌、API 地址和 CLI 输出兼容。

程序会检查 ASMRManager 的 `filename_filters`。只有识别到旧版已知规则或本程序生成的规则时，才会同步音频格式优先级和 no-SE/no-BGM 排除条件；未知的自定义规则会触发停止，不会静默覆盖。修改前会在原配置旁生成备份文件。

## 使用

先进行只读检查：

```bash
cd "$HOME/bin/asmr-one-downloader"
.venv/bin/python asmr_marked.py --dry-run
```

确认账号、播放列表、队首作品和格式筛选结果正确后，再开始实际运行：

```bash
./run_in_terminal.command
```

常用模式：

| 命令 | 用途 |
|---|---|
| `--dry-run` | 检查 Marked 队列和队首作品，不下载、评分、导入或移除 |
| `--once` | 只执行一个容量批次后退出 |
| `--max-works N` | 调试限制，最多处理指定作品数 |
| `--resume-cleanup-only` | 只恢复既有 Music 上传确认、本地释放及 Marked 收尾，不下载新作品 |
| `--mark-rated-listened` | 预览账号中已有评分但尚未听过的作品；默认不写入 |
| `--mark-rated-listened --apply` | 实际把上述作品标记为 listened，并保留原评分 |
| `--repair-artists WORK_ID` | 修复指定作品的艺人元数据，不执行新作品下载或评分 |

例如：

```bash
.venv/bin/python asmr_marked.py --once
.venv/bin/python asmr_marked.py --max-works 1
.venv/bin/python asmr_marked.py --resume-cleanup-only
.venv/bin/python asmr_marked.py --mark-rated-listened
```

`--dry-run` 不会执行云端写入或音频处理，但会创建/更新本地日志和运行状态目录，并进行必要的账号、队列及作品读取操作。

## 配置参数与默认行为

主要参数集中在 `config.py`：

| 参数 | 模板默认值 | 说明 |
|---|---:|---|
| `CAPACITY_LIMIT_GB` | 20 | 正式目录容量上限；按实际文件字节数计算 |
| `CLOUD_RATING` | 3 | 新处理作品写入的个人评分 |
| `REQUIRE_SE` | `True` | 排除明确标注 no-SE 的版本 |
| `EXCLUDE_NO_BGM` | `True` | 排除明确标注 no-BGM 的目录/文件 |
| `AUDIO_FORMAT_PRIORITY` | WAV > MP3 > FLAC… | 每部作品只选第一个可用格式优先级组 |
| `APPLE_SYNC_FILE_LIMIT_MB` | 2048 | 单个 M4A 的阈值；不是音频切割大小 |
| `APPLE_MUSIC_UPLOAD_BATCH_MAX_TRACKS` | 10 | 单次导入最多曲目数 |
| `APPLE_MUSIC_UPLOAD_BATCH_MAX_GB` | 2 | 单次导入目标总量；单首超过时会单独处理 |
| `UPLOAD_POLL_SECONDS` | 120 | Apple Music 云端状态轮询间隔 |
| `REMOVE_MARKED_AFTER_UPLOAD` | `True` | 所有音轨确认上传并释放后移除 Marked 条目 |

模板中的 `GENRE_R18`、`GENRE_OTHER` 和注释规则只是默认示例，可在本地修改。

## 本地数据与日志

默认目录：

| 用途 | 路径 |
|---|---|
| 下载暂存 | `~/Music/.asmr-staging` |
| Apple Music 成品目录 | `~/Music/asmr` |
| 状态与导入清单 | `~/Library/Application Support/asmr-marked-automation/` |
| 主日志 | `~/Library/Logs/ASMRMarkedAutomation.log` |
| 批次日志 | `~/Library/Logs/ASMRMarkedBatch.log` |

状态文件用于恢复下载、导入和云端同步流程。不要在程序运行时手动删除状态目录、暂存目录或仍待上传的成品文件。项目更新脚本会保留本地 `config.py` 和 `.venv`，并在项目目录下建立 `.update-backups/` 备份。

## 已知限制与风险

1. **非官方 API 自动化。** 本项目依赖 ASMR.one 的接口、镜像以及两个外部 CLI 的行为；上游更新可能导致接口或命令输出变化。
2. **Apple Music 状态并非即时。** Uploading、Pending 等状态需要等待；网络、账号、地区、资料库匹配和 Apple 服务状态都会影响完成时间。
3. **异常状态需要人工处理。** 对未知、错误、重复或无法唯一对应的曲目，程序会尽量保留音频与 Marked 条目；不要把退出码为 0 单独视为云端成功。
4. **API 重试可能持续较久。** 瞬时错误按退避策略重试；模板中的最大尝试次数为 0，表示不设自动重试次数上限。可用 Ctrl+C 停止当前运行。
5. **音频编码存在格式限制。** 不支持的编码、损坏的来源文件、无法解码或超过配置大小的文件可能停止或进入异常恢复流程。AAC 是有损编码；只有通过 PCM 校验的无损来源才会按 ALAC 路径保留无损数据。
6. **Music.app 需要交互权限。** 需要允许运行脚本的终端或快捷指令向 Music.app 发送 Apple Events。锁屏、系统弹窗或 Music.app 未登录可能影响自动化。
7. **删除行为不可逆。** 程序最终会删除已确认云端上传的本地作品目录。云端同步或账号关联错误仍可能造成数据风险；重要文件请自行保留独立备份。
8. **不支持并行操作同一资料库。** 程序使用单实例锁，但不要通过多个用户会话或不同副本并发操作同一 Music 资料库。

## 隐私与安全

- `config.py`、状态 JSON、日志、下载文件和令牌缓存均应留在本机。
- `config.example.py` 是无账号信息模板；请勿把个人播放列表 ID、用户名、密码、token、Cookie 或 aria2 RPC secret 放进公开仓库。
- 如果凭据意外提交到 Git，单纯删除文件或后续提交不能保证历史记录中的值消失。应立即轮换对应密码/令牌/RPC secret，并按需清理 Git 历史。
- 本仓库不包含音频作品或封面缓存。
- 当前仓库尚未声明开源许可证。**公开可见不等于授予复制、修改、分发或商用许可**；在添加许可证前，请勿假设该代码可按任意开源许可证使用。

## 项目文件

```text
.
├── asmr_marked.py
├── config.example.py
├── run_in_terminal.command
├── update_from_github.command
├── requirements.txt
├── README.md
├── SECURITY.md
├── .gitignore
├── .github/
│   └── workflows/
│       └── python-recovery-tests.yml
└── tests/
    ├── test_apple_music_error_recovery.py
    ├── test_download_recovery.py
    ├── test_small_music_upload_batches.py
    └── test_user_library_removal.py
```

## 维护与更新

更新本地 Git clone：

```bash
cd "$HOME/bin/asmr-one-downloader"
git pull --ff-only
```

也可以运行 `./update_from_github.command`。该脚本从公开仓库获取文件，先备份本地项目文件，再更新程序；不会覆盖本地 `config.py` 或 `.venv`。

## 上游项目

- [ASMR.one](https://asmr.one/)
- [ASMRManager](https://github.com/slqy123/ASMRManager)
- [asmrone-rs CLI](https://github.com/fireinrain/asmrone-rs)
