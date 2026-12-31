#!/bin/zsh
set -u

PROJECT_DIR="$(cd -- "$(dirname -- "$0")" && pwd)"
PYTHON="$PROJECT_DIR/.venv/bin/python"
SCRIPT="$PROJECT_DIR/asmr_marked.py"

if [[ ! -x "$PYTHON" ]]; then
    echo "找不到项目虚拟环境：$PYTHON"
    echo "请先按 README.md 的安装说明创建 .venv 并安装 requirements.txt。"
    if [[ -t 0 ]]; then read -r REPLY; fi
    exit 1
fi

if [[ ! -f "$SCRIPT" || ! -f "$PROJECT_DIR/config.py" ]]; then
    echo "缺少主程序或本地 config.py。请确认文件存在，并已从 config.example.py 创建 config.py。"
    if [[ -t 0 ]]; then read -r REPLY; fi
    exit 1
fi

cd "$PROJECT_DIR" || exit 1

echo "======================================"
echo "       ASMR.one Downloader"
echo "======================================"
echo "项目目录：$PROJECT_DIR"
echo "Python：$PYTHON"
echo ""

"$PYTHON" -u "$SCRIPT" "$@"
STATUS=$?

echo ""
echo "======================================"
echo "任务结束，退出代码：$STATUS"
echo "日志：$HOME/Library/Logs/ASMRMarkedAutomation.log"
echo "======================================"

if [[ -t 0 ]]; then
    printf "按回车键关闭此窗口..."
    read -r REPLY
fi

exit "$STATUS"
