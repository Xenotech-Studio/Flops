"""pytest 共用：把 backend/ 放进 sys.path，测试按包路径 import（agent.* / subsystems.* / infra.*）。"""
import os
import sys

_BACKEND = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _BACKEND not in sys.path:
    sys.path.insert(0, _BACKEND)

# flops_agent 内核副本是 git subtree 引入的独立仓库（src/ layout）；真实包在 src/ 下。
_FLOPS_AGENT_SRC = os.path.join(_BACKEND, "flops_agent", "src")
if _FLOPS_AGENT_SRC not in sys.path:
    sys.path.insert(0, _FLOPS_AGENT_SRC)
