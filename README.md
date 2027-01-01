# ASMR.one Downloader

**macOS automation for processing an ASMR.one Marked playlist and synchronizing complete works with Apple Music.**

本项目将 ASMR.one Marked 列表中的作品按顺序下载、校验、转换并写入 Apple Music 元数据，再监测 iCloud Music Library 的上传状态。它不是单纯的下载器：它会修改 ASMR.one 评分与收听进度，也会在满足安全条件后删除本地作品文件并从 Marked 列表移除作品。

> **重要：存在云端写入和本地删除行为。** 默认会为新处理作品设置 3 星评分、标记为 listened；只有 Apple Music 曲目确认上传成功且本地释放完成后，才会进行作品收尾。请先备份重要音频，并在首次正式运行前使用 `--dry-run` 检查账号和队列。

## 项目用途

- 自动处理指定的 ASMR.one Marked 播放列表，不需要手动逐部下载。
- 按列表顺序读取作品，并检查列表分页快照是否稳定，避免因队列变化而误处理。
- 只选择配置中第一个可用的音频格式优先级组；默认排除文件名明确表示 no-SE、以及目录/文件明确表示 no-BGM 的版本。
- 通过 ASMRManager 和 aria2 获取完整音轨，识别并复用已有下载任务，支持断点续传、下载资源恢复和实际文件校验。
- 为音轨写入 Apple Music 所需的专辑、艺人、曲目序号、流派、封面和可选注释。
- 将适用的 WAV、FLAC 等音频转换为 M4A；MP3 保持 MP3；已符合条件的 M4A 尽量保留原音频流。
- 对适用的无损来源优先尝试 ALAC，并用解码后的 PCM SHA-256 校验转换前后音频内容；无法满足无损验证条件时按程序策略回退 AAC。
- 逐首完成下载、转换和验证；Music.app 导入采用小批次，并等待 Apple Music 云端状态。
- 为失败、未知、重复或无法唯一匹配的曲目保留必要的本地文件及状态，避免把不确定状态当成上传成功。

## 自动化流程与数据保护

1. 读取本地配置中的 Marked 列表，并按其顺序枚举作品。
2. 获取作品详情和全部音轨清单，应用 no-SE / no-BGM 过滤及音频格式优先级。
3. 逐首下载到暂存区；开始新下载前会先处理已有的完整/部分文件和 aria2 任务，避免重复提交同一音轨。
4. 根据音频格式进行转换或保留，写入并回读验证标签、封面及音频内容。
5. 整个作品准备完成后，将作品目录移入正式音频目录；暂存区位于正式目录下，与正式音频共享容量额度。
6. 为作品设置配置指定的个人评分（模板默认 3 星），之后标记为 listened；标记听过时会保留现有评分，并尽量保留 API 可读取的原评论文字。
7. 将本地音轨送入 Music.app。默认每个 Apple Music 导入批次最多 10 首或 2 GB，先达到的限制生效；超过批次容量目标的单首音轨会独占一个批次。
8. 轮询 iCloud Music Library。只有确认 Uploaded / Matched 且本地文件已安全释放，才认为对应音轨完成；作品全部满足收尾条件后才从 Marked 移除。

### Apple Music 上传期间的退出保护（2027-01-01 更新）

最新版本增加了对 Music.app 全局云端上传队列的退出保护。即使当前脚本登记的曲目已经显示 `Uploaded/Matched`，Music.app 仍可能存在其他云端上传任务。程序因此不会直接假设整个应用已经空闲：

- 请求正常退出前，先检查启动自动化的终端/快捷指令是否具有读取 System Events 界面的辅助功能权限。
- 正常退出请求期间检查 Music.app 界面；只有在明确识别到“退出将取消云端音乐资料库上传”的警告，并且同一界面存在明确的“不退出 / Don't Quit / Cancel”安全按钮时，才会点击该安全按钮。
- 点选“不退出”后保持 Music.app 运行，至少等待 120 秒再重新请求正常退出；会持续检查，直到警告消失且 Music.app 正常退出。
- 若权限不足、界面树不可读取、警告文字或按钮无法可靠识别，程序不会猜测按钮位置、不会点击退出，也不会强制结束 Music.app；它会保留 Music.app 运行并暂停后续批次。

这项功能依赖 macOS 辅助功能 UI 脚本权限。请在 **系统设置 → 隐私与安全性 → 辅助功能** 中，允许实际启动程序的应用（例如 Terminal、iTerm 或“快捷指令”）访问辅助功能；并在 **系统设置 → 隐私与安全性 → 自动化** 中，允许该应用控制 System Events。根据系统弹窗，也需要允许它控制 Music。

辅助功能权限与 Apple Events 自动化权限是两项不同的授权。若从快捷指令启动，请授权“快捷指令”本身，而不是只授权 Terminal。不同 macOS 版本、Music.app 语言和界面层级可能影响弹窗识别；当前代码只对已知的警告文字和明确安全按钮采取动作。遇到不认识的本地化弹窗时会安全停止，不会自动点击任何未知按钮。

**不会把“命令退出码为 0”单独视为上传成功。** 对仍在上传、云端状态不明、路径冲突、曲目重复或无法准确识别的情况，程序会保留待处理数据并停止相应后续批次或交由人工检查。程序还包含针对旧状态记录和用户手动从 Music 资料库移除曲目的恢复逻辑；被用户排除的曲目不会被简单当成普通上传成功曲目，也不会为完成清理而擅自删除仍需保留的本地音频。

## 平台与实际工作环境

本项目的运行目标是 macOS。下面列出的是开发/日常工作设备使用过的参考环境，不代表已对所有 macOS 版本和设备完成兼容性认证。

| 项目 | 参考工作环境 |
|---|---|
| 操作系统 | macOS；系统内核版本记录为 Darwin 27.0 |
| CPU 架构 | Apple Silicon / arm64 |
| Python | Homebrew Python 3.12.16 |
| ASMRManager | 2.10.2；安装时启用 aria2 extra，使用 2.x 兼容分支 |
| ASMR.one CLI | 独立的 `asmrone` 命令；工作配置曾使用 `mirror-200`，CLI 具体版本未固定 |
| aria2 | 本机 JSON-RPC；工作配置默认端口 6800 |
| 音频工具 | FFmpeg 与 ffprobe |
| Apple Music | macOS Music.app、AppleScript / Apple Events |
| Shell | zsh |

运行时还会读取当前 macOS 用户目录中的 ASMRManager / ASMR.one CLI 配置、状态清单和日志。公开仓库不包含这些本机文件或账号凭据。

### 自动化测试环境

GitHub Actions 在 `ubuntu-latest` 上使用 Python 3.12 执行主程序编译检查和 unittest。测试代码通过临时目录、mock 和模拟响应检查下载恢复、音轨处理、暂存背压、Music 导入批次、上传错误恢复及本地文件清理条件。

**Linux CI 仅用于自动化单元测试，不代表 Linux 是受支持的运行平台。** 它不能替代真实 macOS 上的 Music.app、Apple Events、System Events 辅助功能 UI 权限、ASMR.one 登录、aria2 下载或 iCloud Music Library 端到端测试。本次公开同步以已通过上游自动化测试的当前程序版本为基础；公开同步本身不宣称重新完成了真实 Apple Music 云端上传测试。

## 运行平台、依赖与限制

### 必需运行环境

- macOS（使用 Music.app、Apple Events、`/usr/bin/osascript` 和 macOS 文件锁）。
- Python 3.12，推荐使用单独的虚拟环境。
- ASMRManager 2.x，建议安装 `ASMRManager[aria2]<3`。本项目的参考工作环境为 2.10.2；不应假定 ASMRManager 3.x 兼容。
- 独立的 `asmrone` CLI，必须能够读取作品、访问 Marked 列表并执行评分/收听进度操作。
- aria2 / aria2c，且 JSON-RPC 地址、端口和 secret 与 ASMRManager 配置一致。
- FFmpeg 与 ffprobe。
- Python 依赖：Mutagen（见 `requirements.txt`）。其余主程序依赖主要来自 Python 标准库。
- Git、rsync、zsh 用于项目安装、运行脚本和更新器。

Windows 和 Linux 没有作为实际自动化运行平台支持；尤其是 Music.app 和 Apple Events 不存在跨平台替代。

### 主要限制

1. **依赖非官方服务接口。** ASMR.one API、镜像、下载地址、ASMRManager 和 asmrone CLI 的接口或输出变化都可能影响程序。
2. **需要有效账号与权限。** 账号必须能访问目标 Marked 列表；本地 CLI 必须已经完成登录。公开配置模板不会包含真实账号信息或播放列表 ID。
3. **Apple Music 云端同步不是即时操作。** 上传速度、匹配结果、网络、Apple 账户和资料库状态都会影响等待时间。
4. **必须允许 Apple Events。** macOS 可能要求授权 Terminal 或快捷指令控制 Music.app；系统权限弹窗、Music.app 未登录或资料库不可用会阻止导入。
5. **音频格式并非全部无损。** 程序会按来源格式和校验结果选择保留原流、ALAC 或 AAC；AAC 属于有损编码。无法解码或损坏的文件可能被隔离以便检查。
6. **自动重试可能持续较久。** 对可安全重试的瞬时 API 错误会按退避策略重试；模板中的最大尝试次数为 0 表示不设次数上限。可使用 Ctrl+C 手动中断当前进程。
7. **本地文件清理具有破坏性。** 只有云端状态和本地释放条件得到核验后才会执行相应删除；但云端服务本身仍可能出现账号或匹配异常。重要音频请另行备份。
8. **不要并发操作同一资料库。** 程序有单实例锁，但不要通过多个副本或用户会话同时操作同一个 Music 资料库。
9. **本项目不安装定时任务。** 可在终端手动运行，也可由用户自行配置 macOS 快捷指令或其他调度器；仓库不会擅自创建 LaunchAgent 或安排自动运行时间。

## macOS 安装

### 1. 安装系统工具

~~~bash
brew install python@3.12 pipx aria2 ffmpeg
pipx ensurepath
~~~

安装 ASMRManager 2.x：

~~~bash
pipx install --python "$(brew --prefix python@3.12)/bin/python3.12" 'ASMRManager[aria2]<3'
~~~

另行安装并配置 `asmrone` CLI。安装方式以其项目说明为准：

- ASMRManager：<https://pypi.org/project/ASMRManager/>
- asmrone CLI：<https://github.com/fireinrain/asmrone-rs>

确认以下命令均可正常执行：

~~~bash
command -v asmr
command -v asmrone
command -v aria2c
command -v ffmpeg
command -v ffprobe
python3.12 --version
~~~

### 2. 下载项目并安装 Python 依赖

~~~bash
mkdir -p "$HOME/bin"
cd "$HOME/bin"
git clone https://github.com/trustps0912-ux/asmr-one-downloader.git
cd asmr-one-downloader

python3.12 -m venv .venv
.venv/bin/python -m pip install --upgrade pip
.venv/bin/python -m pip install -r requirements.txt

cp config.example.py config.py
chmod 700 config.py
~~~

### 3. 配置个人账号参数

编辑本地的 `config.py`：

~~~bash
nano config.py
~~~

至少需要将 `PLAYLIST_ID` 改为自己账号中目标 Marked 列表的真实 ID。模板使用占位文字，不包含任何真实用户列表 ID。还需要确认：

- `PLAYLIST_NAME` 与账号中的列表名称一致；系统 Marked 列表通常为 `__SYS_PLAYLIST_MARKED`。
- `CAPACITY_LIMIT_GB` 为正式下载目录及暂存区共享的总容量上限，单位是十进制 GB。
- `TARGET_PATH` 为正式音频目录；`STAGING_PATH` 默认在其下的隐藏目录中。
- `CLOUD_RATING`、音频格式优先级、流派、注释规则和 Apple Music 小批次限制符合自己的需求。

模板默认使用本机 ASMRManager / asmrone CLI 的登录状态。不要把账号密码、访问令牌、Cookie、aria2 RPC secret 或个人播放列表 ID 写入公开仓库。

## ASMRManager、aria2 与本机配置

程序会读取以下本机配置文件：

- `~/Library/Application Support/asmrmanager/config.toml`
- `~/Library/Application Support/asmrone/config.toml`

ASMRManager 配置需要与本地 `config.py` 相互匹配：

| 配置项 | 要求 |
|---|---|
| `download_path` | 与 `config.py` 的 `STAGING_PATH` 相同 |
| `storage_path` | 与 `config.py` 的 `TARGET_PATH` 相同 |
| `download_method` | `aria2` |
| `fetch_cover` | 建议为 `false`；封面由本程序单独获取 |
| `aria2_config.host` | 本机地址，例如 `http://localhost` |
| `aria2_config.port` | 默认 `6800` |
| `aria2_config.secret` | 仅在本机配置的 RPC 密钥，绝不可提交到 Git |

暂存目录应位于正式音频目录内部，两者共享 `CAPACITY_LIMIT_GB`。模板中的暂存比例默认 20%，最低磁盘可用空间安全线默认 8 GB。程序会在无法安全判断旧暂存目录、文件系统或 aria2 任务状态时停止迁移，不会为了继续运行而覆盖冲突数据。

## 使用方式

先执行只读检查：

~~~bash
cd "$HOME/bin/asmr-one-downloader"
.venv/bin/python asmr_marked.py --dry-run
~~~

确认账号、Marked 队列、队首作品和音轨筛选结果正确后，再运行：

~~~bash
./run_in_terminal.command
~~~

常用参数：

| 参数 | 用途 |
|---|---|
| `--dry-run` | 读取账号、队列和队首作品并检查筛选结果；不执行评分、下载、导入或 Marked 写入，但会创建本地日志/状态目录 |
| `--once` | 只执行一个容量批次后退出 |
| `--max-works N` | 调试限制，最多处理 N 部作品 |
| `--resume-cleanup-only` | 只恢复已有上传状态、本地释放和 Marked 收尾，不处理新作品 |
| `--mark-rated-listened` | 预览账号中有个人评分但尚未标记听过的作品；默认不写入 |
| `--mark-rated-listened --apply` | 实际把符合条件的作品标记为 listened，同时保留原评分 |
| `--repair-artists WORK_ID` | 修复指定作品的多艺人元数据，不下载或评分 |

例如：

~~~bash
.venv/bin/python asmr_marked.py --once
.venv/bin/python asmr_marked.py --max-works 1
.venv/bin/python asmr_marked.py --resume-cleanup-only
.venv/bin/python asmr_marked.py --mark-rated-listened
~~~

## 关键配置项

完整配置及注释见 `config.example.py`。常用项目如下：

| 参数 | 公开模板默认值 | 说明 |
|---|---:|---|
| `CAPACITY_LIMIT_GB` | 20 | 正式目录和暂存目录共享的总容量 |
| `STAGING_LIMIT_RATIO` | 0.20 | 暂存区背压比例 |
| `MIN_FREE_DISK_GB` | 8 | 磁盘最低剩余空间安全线 |
| `CLOUD_RATING` | 3 | 新处理作品写入的个人评分 |
| `REQUIRE_SE` | `True` | 排除明确标注 no-SE 的版本 |
| `EXCLUDE_NO_BGM` | `True` | 排除明确标注 no-BGM 的目录/文件 |
| `AUDIO_FORMAT_PRIORITY` | WAV > MP3 > FLAC… | 每部作品只取第一个存在的格式优先级组 |
| `APPLE_SYNC_FILE_LIMIT_MB` | 2048 | 单文件阈值，不是音频切割参数 |
| `APPLE_MUSIC_UPLOAD_BATCH_MAX_TRACKS` | 10 | 每个 Music.app 导入批次最多曲目数 |
| `APPLE_MUSIC_UPLOAD_BATCH_MAX_GB` | 2 | 每个导入批次的目标总字节数上限 |
| `UPLOAD_POLL_SECONDS` | 120 | Apple Music 云端状态轮询间隔 |
| `REMOVE_MARKED_AFTER_UPLOAD` | `True` | 上传和本地释放完成后移除 Marked 条目 |

注意：`APPLE_SYNC_FILE_LIMIT_MB` 是单个文件的处理/同步大小阈值，`APPLE_MUSIC_UPLOAD_BATCH_MAX_GB` 是一批导入的总量目标；两者用途不同。

## 本地文件、状态和日志

默认目录：

| 用途 | 路径 |
|---|---|
| 正式音频及作品目录 | `~/Music/asmr` |
| 下载暂存 | `~/Music/asmr/.asmr-staging` |
| WAV 原始文件归档（如启用） | `~/Music/.asmr-wav-originals` |
| 状态、恢复进度及 Music 清单 | `~/Library/Application Support/asmr-marked-automation/` |
| 主日志 | `~/Library/Logs/ASMRMarkedAutomation.log` |
| 批次日志 | `~/Library/Logs/ASMRMarkedBatch.log` |

不要在自动化运行时手动删除状态目录、暂存目录、aria2 控制文件或尚未确认云端上传的音频。发生中断时，优先重新运行程序或使用 `--resume-cleanup-only`，不要先清空恢复现场。

## 更新项目

项目提供 `update_from_github.command`。在项目目录中运行：

~~~bash
cd "$HOME/bin/asmr-one-downloader" && ./update_from_github.command
~~~

更新器会从公开仓库取回最新文件，先在项目目录的 `.update-backups/` 下备份现有项目内容，再同步程序文件；本地 `config.py`、`.venv` 和备份目录会被保留。它不会自动启动或重启正在运行的程序。使用该更新器作为日常更新入口即可，不要同时对同一目录执行互相冲突的手动覆盖操作。

## 隐私与安全

- 公开仓库只包含主程序、通用配置模板、测试、安装/更新脚本及文档。
- 本地的 `config.py` 已列入 `.gitignore`；请只修改本地副本，不要将其重新加入 Git。
- 个人播放列表 ID、账号信息、访问令牌、Cookie、aria2 RPC secret、状态 JSON、日志、封面和下载音频不得提交。
- 不要把带有真实账号资料的 ASMRManager / asmrone 配置文件上传到仓库。
- 若凭据曾经提交到 Git，后续新增提交或删除文件不能保证历史中的值消失；应立即轮换相关凭据，并评估是否需要清理 Git 历史。
- 本仓库不包含音声文件、个人封面缓存或用户恢复数据。

## 许可证

当前仓库没有附带开源许可证。**GitHub 上公开可见不等于授予任意复制、修改、分发或商用许可。** 在仓库添加明确许可证之前，请不要假设代码已按某种开源许可证授权。

## 上游项目与参考资料

- ASMR.one：<https://asmr.one/>
- ASMRManager：<https://github.com/slqy123/ASMRManager>
- asmrone CLI：<https://github.com/fireinrain/asmrone-rs>
- Mutagen：<https://mutagen.readthedocs.io/>
