"""运行时输出的落点。代码目录里不放运行产物：日志进仓库根的 logs/，数据文件进 FLOPS_DATA_DIR。"""
from __future__ import annotations

import os
from pathlib import Path

#: 仓库根（server.py 所在目录）
REPO_ROOT = Path(__file__).resolve().parents[2]
#: 所有文件日志（server 主日志、llm_logs、探针）的目录，gitignore 里的 logs/
LOGS_DIR = REPO_ROOT / "logs"
#: SQLite 等数据文件的目录；与 FLOPS_SQLITE_PATH 的默认目录一致
DATA_DIR = Path(os.getenv("FLOPS_DATA_DIR", "/home/ubuntu/database"))


def logs_dir() -> Path:
    LOGS_DIR.mkdir(parents=True, exist_ok=True)
    return LOGS_DIR
