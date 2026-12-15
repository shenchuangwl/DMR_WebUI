#!/bin/bash
# 任一步骤失败立即退出（与 start_bit_short_term.sh 相同）。
set -euo pipefail
###############################################################################
# BIT 多币种引擎启动脚本（BM-20）
# 功能：激活虚拟环境并启动多币种引擎 bit/bit_multi_main.py
#
# 运行模式：
#   - 缺省是演练（dry-run）：不向交易所发任何下单 / 撤单请求，状态写在 bit/data/dry/ 下。
#   - 真实交易必须同时满足两个条件：
#       1) 启动参数带 --mode live；
#       2) 项目负责人已在 WebUI 设置里确认真实交易（设置文件 live_confirm 为 true）。
#     缺任何一个，入口都拒绝以真实模式启动（退出码 2）。
#   - --run-once、--max-cycles 只用于演练，不能和 --mode live 一起用。
#
# 用法（参数原样传给入口）：
#   bit/start_bit_multi.sh [--program short|long] [--mode dry|live] [--bridge-dir DIR]
#                          [--workers N] [--run-once [--timeframe TF]] [--max-cycles N]
#
# 退出码：0 正常结束；1 出错；2 参数或运行模式被拒绝；3 已有一个多币种引擎在运行，
#         或真实模式下旧的交易入口正在运行。
###############################################################################

# 获取脚本所在目录的绝对路径
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"

echo "========================================================================"
echo "BIT 多币种引擎启动脚本（缺省演练，不下真实订单）"
echo "========================================================================"
echo "项目根目录: $PROJECT_ROOT"
echo "脚本目录: $SCRIPT_DIR"
echo "========================================================================"

# 检查虚拟环境
VENV_PATH="$PROJECT_ROOT/venv"
if [ ! -d "$VENV_PATH" ]; then
    echo "❌ 错误: 未找到虚拟环境 $VENV_PATH"
    echo "请先创建虚拟环境: python3 -m venv venv"
    exit 1
fi

echo "✅ 找到虚拟环境: $VENV_PATH"

# 激活虚拟环境
echo "正在激活虚拟环境..."
source "$VENV_PATH/bin/activate"
PYTHON_BIN="$VENV_PATH/bin/python"
if [ ! -x "$PYTHON_BIN" ]; then
    echo "❌ 错误: 虚拟环境解释器不存在: $PYTHON_BIN"; exit 1
fi

# 检查 Python 版本
PYTHON_VERSION=$("$PYTHON_BIN" --version 2>&1)
echo "Python 版本: $PYTHON_VERSION"

# 检查必要的依赖
echo "========================================================================"
echo "检查依赖..."
echo "========================================================================"

# 交易启动路径不做联网安装：安装与启动必须分离。
if ! "$PYTHON_BIN" -c "import ccxt, schedule" 2>/dev/null; then
    echo "❌ 错误: 依赖未安装（ccxt 或 schedule 不可导入）"
    echo "请先单独执行: $PYTHON_BIN -m pip install -r $PROJECT_ROOT/requirements.txt"
    exit 1
fi

# 进入项目根目录
cd "$PROJECT_ROOT" || exit 1

echo "========================================================================"
echo "启动 BIT 多币种引擎..."
echo "========================================================================"

# 用 exec 换成入口进程：停止信号（SIGTERM / SIGINT）直接送到引擎，退出码就是引擎的退出码
exec "$PYTHON_BIN" bit/bit_multi_main.py "$@"
