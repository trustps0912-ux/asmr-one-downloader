# 2027-01-01：Apple Music 云端上传退出保护

- 上游源仓库：`trustps0912-ux/asmr-marked`
- 上游 main 提交：`dc1a4615e52c25268fe71b6e57e47efaf2b71c51`
- 主程序 Blob SHA：`fb8d1da6a15718bed3c8badadb3a8eda2371691a`
- 上游 GitHub Actions：119 项测试全部通过，Python 3.12 编译检查通过。

## 更新内容

1. 将主程序同步到 2027-01-01 上游最新版本。
2. Music.app 批次完成后，不再仅凭当前批次登记音轨已显示 Uploaded/Matched，就假设 Music 的全局云端上传队列已经空闲。
3. 正常退出 Music.app 前，先检查启动宿主是否拥有 System Events 辅助功能 UI 访问权限。
4. 正常退出请求期间监测 Music.app 界面；仅在明确识别到云端上传取消警告及同一界面中的“不退出 / Don't Quit / Cancel”安全按钮时，才选择保持应用运行。
5. 选择“不退出”后至少等待 120 秒再重新请求正常退出；继续等待直到该提示消失且 Music.app 正常退出。
6. 辅助功能权限缺失、未知警告、UI 树读取失败或安全按钮无法唯一识别时，保留 Music.app 运行并停止后续批次，不强制结束应用。
7. 同步上游更新的四个测试文件，覆盖退出警告、安全按钮识别、辅助功能授权失败及云端上传期间保持 Music 运行等行为。
8. README 增补 macOS 辅助功能与自动化权限要求、限制及故障安全行为。

## 隐私处理

- 不同步源仓库私人配置 `config.py`、账号资料、个人 Marked ID、本机状态/日志或下载音频。
- 不同步源仓库内部 AI 维护指引和历史归档。
- 保留公开的 `config.example.py`，不包含任何真实账号凭据或个人播放列表 ID。

## 验证边界

上游最新 GitHub Actions 在 Python 3.12 下编译通过，119 项测试全部通过。本次同步后会由目标仓库自己的 GitHub Actions 再执行一次测试。未在真实 macOS 上实测 System Events UI 自动化、Music.app 警告框和真实 iCloud 上传；首次使用新退出保护功能前，必须在 macOS 上授予相应权限并实机验证。

---

# 2026-12-31 更新说明

## 本次更新

- 更新主程序至当前完整功能版本。
- 同步最新的逐音轨下载、暂存背压、Music 小批次导入、云端状态恢复与安全清理逻辑。
- 使用无个人数据的公开配置模板；真实 Marked 列表 ID、个人评论标签和账号信息不随项目发布。
- 将启动脚本改为相对于项目目录运行，依赖项目内的 .venv，不再绑定某一台 Mac 的用户名或专属目录。
- 扩充自动化测试，覆盖暂存背压和逐音轨处理。
- CI 在 Python 3.12 环境安装 requirements.txt 后进行编译和 unittest。

## 不纳入公开仓库的内容

- 本机 config.py、真实播放列表 ID、ASMR.one / aria2 凭据。
- 本机状态、日志、下载音频、封面及恢复清单。
- 私人部署指引、AI 内部维护指令和历史版本归档。

## 验证边界

GitHub Actions 的单元测试与编译检查不等同于在 macOS 上实际登录 ASMR.one、运行 aria2、控制 Music.app 或等待 iCloud Music Library 上传。真实设备端到端行为仍应在使用者自己的 macOS 环境中验证。
