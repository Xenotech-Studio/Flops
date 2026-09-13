"""pytest 共用：把 backend/ 放进 sys.path，测试按包路径 import（agent.* / subsystems.* / infra.*）。"""
import os
import sys

_BACKEND = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _BACKEND not in sys.path:
    sys.path.insert(0, _BACKEND)

