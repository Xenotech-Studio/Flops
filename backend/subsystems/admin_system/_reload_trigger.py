"""uvicorn --reload 的哨兵文件，不会被任何模块 import。

唯一用途：POST /api/admin/reload-server（同目录 api.py）触发 reload 时，
后端 touch 这个文件的 mtime → watchfiles 检测到 .py 变更 → uvicorn 重启 worker
→ server.py 顶层 _read_server_version_and_changelog() 再跑一次，
SERVER_VERSION / SERVER_CHANGELOG 刷新到磁盘最新状态。

不要在这里加逻辑、import 或导出符号——保持空文件，避免无关 reload 引发的差异。
"""

__all__: list[str] = []
