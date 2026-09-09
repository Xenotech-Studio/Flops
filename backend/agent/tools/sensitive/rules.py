"""危险命令的规则表 —— **策略**，不是机制。

哪些命令算危险、算多危险，是**产品的判断**：面向开发者的工具与面向普通用户的
助手，尺度完全不同；不同团队的运维习惯也不同。所以这张表与「怎么扫」分开放 ——
扫描机制可以下沉进框架复用，这张表则应由产品层按自己的风险偏好替换。

模式一律用正则 + 大小写不敏感匹配。``risk`` 目前只区分 high / medium，
它影响的是给审核员与用户的提示措辞，不改变流程走向。

覆盖三类平台的等价物（同一件危险事在不同 shell 里的不同写法），
少写一个就是一个绕过口子：POSIX / Windows CMD / PowerShell。
"""
from __future__ import annotations

from typing import Dict, List

SENSITIVE_COMMAND_RULES: List[Dict[str, str]] = [
    {"id": "rm_delete", "pattern": r"\brm\b", "label": "Delete files (rm)", "risk": "high"},
    {"id": "rmdir_delete", "pattern": r"\brmdir\b", "label": "Delete directories (rmdir)", "risk": "high"},
    {"id": "win_cmd_rd", "pattern": r"\brd\b", "label": "Windows CMD remove directory (rd)", "risk": "high"},
    {"id": "win_cmd_del", "pattern": r"\b(del|erase)\b", "label": "Windows CMD delete (del/erase)", "risk": "high"},
    {"id": "ps_remove_item", "pattern": r"\bRemove-Item\b", "label": "PowerShell Remove-Item", "risk": "high"},
    {"id": "ps_ri_alias", "pattern": r"\bri\b", "label": "PowerShell ri (Remove-Item alias)", "risk": "high"},
    {"id": "move_overwrite", "pattern": r"\bmv\b", "label": "Move or overwrite files (mv)", "risk": "medium"},
    {"id": "chmod_perm", "pattern": r"\bchmod\b", "label": "Change permissions (chmod)", "risk": "medium"},
    {"id": "chown_owner", "pattern": r"\bchown\b", "label": "Change ownership (chown)", "risk": "medium"},
    {"id": "git_hard_reset", "pattern": r"\bgit\s+reset\s+--hard\b", "label": "Git hard reset", "risk": "high"},
    {"id": "git_clean_force", "pattern": r"\bgit\s+clean\b.*\b-f\b", "label": "Git force clean", "risk": "high"},
    {"id": "disk_dd", "pattern": r"\bdd\b", "label": "Raw disk write (dd)", "risk": "high"},
    {"id": "mkfs_format", "pattern": r"\bmkfs\b", "label": "Filesystem format (mkfs)", "risk": "high"},
    {"id": "kill_process", "pattern": r"\b(kill|pkill|killall)\b", "label": "Kill process", "risk": "medium"},
    {"id": "sudo_privilege", "pattern": r"\bsudo\b", "label": "Privilege escalation (sudo)", "risk": "high"},
    {"id": "pipe_shell", "pattern": r"\|\s*(bash|sh|zsh)\b", "label": "Pipe directly into shell", "risk": "high"},
]
#: 兼容旧名（server.py 与既有测试仍在引用）。
_SERVER_SENSITIVE_LOCAL_EXEC_RULES = SENSITIVE_COMMAND_RULES

__all__ = ["SENSITIVE_COMMAND_RULES", "_SERVER_SENSITIVE_LOCAL_EXEC_RULES"]
