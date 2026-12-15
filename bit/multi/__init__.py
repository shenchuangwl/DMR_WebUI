"""多币种引擎包标记（方案 18.3；BM-11 … BM-20 的各模块都在本包下）。

只做两件事：
1. 把项目根目录放到 sys.path[0]；
2. import common —— 在配置模块把 <项目根>/bit 插到 sys.path 之前，
   先把 common 固定为项目根下的 common 包（bit/ 下还有一个同名的 common）。
"""
import os
import sys

_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if not sys.path or sys.path[0] != _ROOT:
    sys.path.insert(0, _ROOT)

import common  # noqa: E402,F401  固定为项目根的 common 包
