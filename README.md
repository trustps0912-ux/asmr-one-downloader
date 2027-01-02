# ASMR.one Downloader

**macOS 专用：将 ASMR.one Marked 列表中的作品自动下载、校验、整理并同步至 Apple Music。**

本项目由个人自动化脚本整理为可公开使用的版本。它不只是一个下载器：程序会访问 ASMR.one 账户、读取 Marked 列表、下载音轨、转换音频与元数据、操作 Music.app，并可能修改评分/收听状态、清理已确认上传的本地文件以及从 Marked 移除已完成作品。

> **重要：正式运行会产生远端写入和本地文件变更。** 首次使用务必先备份重要音频、使用小型测试队列，并运行 `--dry-run`。确认队列、筛选结果、目标目录及配置后再开始正式运行。

## 用途与主要能力

- 按 Marked 列表顺序读取作品，获取作品详情和音轨清单。
- 按格式优先级选择音轨；可排除标记为 no-SE / no-BGM 的版本。
- 使用 ASMRManager 与 aria2 下载音轨，复用已有任务并支持断点恢复。
- 校验下载文件、转换音频格式、写入和回读验证 Apple Music 元数据及封面。
- 按小批次将曲目导入 Music.app，并持续检查 iCloud Music Library 云端状态。
- 对未确认、重复、错误或无法唯一匹配的曲目保留文件与恢复状态，避免误判为上传完成。
- 满足程序完成条件后，按配置执行收尾操作。

## 自动化流程

1. 从本地配置和已登录的 CLI 读取目标 Marked 列表。
2. 读取作品及音轨详情，执行格式、no-SE 和 no-BGM 筛选。
3. 检查已有文件与 aria2 任务，再逐首下载并校验。
4. 转换适用的音频格式，写入元数据与封面并回读验证。
5. 将准备完成的音轨送入 Music.app；默认批次上限为 10 首或 2 GB（先达到者生效）。
6. 轮询云端同步状态。只有确认 Uploaded / Matched 且满足本地释放安全条件，才视为相应曲目完成。
7. 完成作品收尾时，按配置决定是否移除 Marked 条目。

## 会修改什么

| 对象 | 可能行为 |
|---|---|
| ASMR.one | 读取 Marked、作品与账号状态；按配置写入评分、listened 状态；完成后可能移除 Marked 条目 |
| 本地文件系统 | 创建下载、暂存、成品、状态和日志文件；格式转换；按上传确认条件删除已释放的本地音频 |
| Music.app | 导入曲目、写入元数据、查询云端状态；在确认安全时尝试正常退出 |
| 系统权限 | 需要允许启动程序的终端应用控制 Music、System Events 和 Apple Events；部分功能还需要辅助功能权限 |

默认模板评分为 3 星，`REMOVE_MARKED_AFTER_UPLOAD=True`。请在本地配置中核实这些行为。不要在未备份的主资料库上首次测试。

## Apple Music 云端上传与退出保护

程序区分单首曲目的 Uploaded / Matched 状态和 Music.app 的整体云端任务状态。即使当前批次已确认，也不会据此推断整个 Music.app 已空闲。

退出前 UI 检查依赖 macOS System Events。只有识别出明确的上传取消警告和安全按钮时，程序才会选择“不退出”一类的按钮；权限不足、界面未知或按钮无法唯一识别时，会采取保守行为，不猜坐标、不强制结束 Music.app，并可能暂停后续批次。

需要在 **系统设置 → 隐私与安全性 → 自动化** 中允许启动程序的 Terminal / iTerm / 快捷指令控制 Music 与 System Events；涉及 UI 读取时，还需在 **辅助功能** 中授权同一启动应用。不同系统版本、Music.app 语言和界面结构可能影响识别。未知弹窗不会被自动点击。

## 平台与工作环境

### 运行平台

- **支持目标：macOS。**
- 依赖 Music.app、AppleScript / Apple Events、`/usr/bin/osascript`、macOS 文件锁和系统 UI 自动化。
- Windows、Linux 不支持完整自动化运行；Linux 仅用于 CI 测试。

### 参考开发 / 工作环境

以下信息来自维护者的工作环境记录，是参考样本，不代表经过所有系统版本认证：

| 项目 | 参考环境 |
|---|---|
| 操作系统 | macOS |
| CPU 架构 | Apple Silicon / arm64 |
| Python | Homebrew Python 3.12.16 |
| ASMRManager | 2.10.2，`aria2` extra，2.x 分支 |
| ASMR.one CLI | 独立 `asmrone` 命令；CLI 版本未固定 |
| aria2 | 本机 JSON-RPC，默认端口 6800 |
| 音频工具 | FFmpeg / ffprobe |
| 音乐应用 | macOS Music.app、AppleScript / Apple Events |
| Shell | zsh |

macOS 发行版本、硬件型号、CLI 精确版本和第三方服务端版本均未作为兼容性承诺。

### 自动化测试环境

GitHub Actions 使用 `ubuntu-latest` 与 Python 3.12，执行主程序语法编译和 unittest。测试主要通过 mock、模拟 API 响应及临时目录覆盖下载恢复、曲目状态、暂存背压、Music 导入批次和安全清理条件。

**CI 测试不等于 macOS 实机或端到端测试。** 它不验证真实 ASMR.one 账号登录、aria2 远端下载、Music.app、Apple Events 权限弹窗、System Events UI、Apple Music 上传或 iCloud 匹配。首次部署仍需在自己的 macOS 环境中小规模验证。

## 依赖

- macOS 与 Music.app
- Python 3.12
- ASMRManager 2.x（建议 `ASMRManager[aria2]<3`）
- 独立 `asmrone` CLI，已完成本机登录
- aria2 / aria2c，并正确配置 JSON-RPC
- FFmpeg 与 ffprobe
- Python 包 Mutagen（见 `requirements.txt`）
- Git、zsh；更新器还需要 rsync

## 安装

```bash
brew install python@3.12 pipx aria2 ffmpeg
pipx ensurepath
pipx install --python "$(brew --prefix python@3.12)/bin/python3.12" 'ASMRManager[aria2]<3'
```

另行按上游项目说明安装并登录 asmrone CLI：

- ASMRManager：<https://pypi.org/project/ASMRManager/>
- asmrone CLI：<https://github.com/fireinrain/asmrone-rs>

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

编辑本地配置：`nano config.py`。至少将 `PLAYLIST_ID` 替换为自己的 Marked 列表 ID，并核实目标目录、评分、音频优先级、容量上限、Apple Music 批次大小和 Marked 收尾策略。

## 使用

先做只读预览：

```bash
.venv/bin/python asmr_marked.py --dry-run
```

确认输出无误后运行：

```bash
./run_in_terminal.command
```

常用参数：

| 参数 | 作用 |
|---|---|
| `--dry-run` | 读取账号、队列及筛选结果；不下载、评分、导入或写入 Marked，但会创建日志/状态目录 |
| `--once` | 执行一个容量批次后退出 |
| `--max-works N` | 最多处理 N 部作品，适合小规模测试 |
| `--resume-cleanup-only` | 只恢复已有上传状态和安全收尾 |
| `--mark-rated-listened` | 预览符合条件的 listened 标记操作 |
| `--mark-rated-listened --apply` | 实际写入 listened 状态 |
| `--repair-artists WORK_ID` | 修复指定作品的多艺人元数据 |

## 主要限制与风险

1. **依赖第三方服务。** ASMR.one API、镜像、下载链接、ASMRManager、asmrone CLI 或 Apple Music 行为变化可能导致流程中断。
2. **需要有效账号权限。** 账号必须可访问目标 Marked 列表，CLI 需要在本机登录。
3. **上传时间不可控。** iCloud Music Library 受网络、文件格式、Apple 账号状态和服务端队列影响。
4. **音频转换不保证全程无损。** 代码会对适用来源尝试 ALAC 并校验；某些格式/文件可能回退 AAC，AAC 是有损格式。
5. **重试可能持续很久。** 部分可恢复请求采用指数退避；配置中重试次数为 0 表示不设自动重试次数上限。用户可用 Ctrl+C 中断。
6. **云端和本地收尾具有破坏性。** 可能修改评分、收听状态、Marked 列表和本地音频。程序虽设置状态核验及恢复机制，仍不能代替备份。
7. **不要并发操作同一 Music 资料库。** 不要同时运行多个副本或在多个 macOS 用户会话中操作同一资料库。
8. **需要人工授予系统权限。** 未授权 Music / System Events / 辅助功能时，相关功能可能暂停或无法完成。
9. **不是后台服务安装器。** 不会自动创建 LaunchAgent、定时任务或登录启动项。
10. **仅 macOS 完整支持。** 其他平台未实现 Music.app / Apple Events 依赖。

## 配置与隐私

- 只编辑本地 `config.py`；不要提交它。
- 绝不提交用户名、密码、token、Cookie、真实 Marked 列表 ID、aria2 RPC secret、ASMRManager / asmrone 账号配置。
- 不提交运行状态、manifest、日志、封面缓存、下载音频、临时文件或个人备份。
- 公共模板的账号字段为空、Marked ID 为占位符，个人注释规则默认为空。
- 若凭据曾进入 Git 历史，单纯删除文件或追加新提交不能撤销历史暴露；应先轮换凭据，再评估历史清理。

## 更新

```bash
cd "$HOME/bin/asmr-one-downloader" && ./update_from_github.command
```

更新器会备份项目文件，然后同步公开仓库内容；保留本地 `config.py`、`.venv` 与更新备份，不会启动或重启运行中的程序。

## 项目结构

```
asmr-one-downloader/
├── asmr_marked.py
├── config.example.py
├── requirements.txt
├── run_in_terminal.command
├── update_from_github.command
├── tests/
└── .github/workflows/
```

## 许可证与第三方项目

当前仓库未附带明确开源许可证。**仓库公开可见不自动授予复制、修改、再分发或商用许可。** 如需再分发，请先确认项目维护者添加的许可及第三方项目许可条件。

本项目依赖或参考：

- <https://asmr.one/>
- <https://github.com/slqy123/ASMRManager>
- <https://github.com/fireinrain/asmrone-rs>
- <https://mutagen.readthedocs.io/>
