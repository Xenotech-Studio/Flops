#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Dream 快照回滚 CLI（见 docs/devdoc/MEMORY_DREAM.md §6.1）。

dream 每次有改动前会惰性拍一份 agent record 记忆密文快照到
`agent:{uid}:{aid}:dreamsnap:{ts}`，全部保留、不轮替。本工具用于：
- 列出某 agent 的所有快照（新→旧）及各层密文长度
- 把某份快照回滚进 live record（**不需 K_agent**——快照即加密态，原样写回）

用法：
  python3 scripts/dream_rollback.py list    <user_id> <agent_id>
  python3 scripts/dream_rollback.py show    <user_id> <agent_id> <ts>
  python3 scripts/dream_rollback.py restore <user_id> <agent_id> <ts>                                        # dry-run（默认只预览）
  python3 scripts/dream_rollback.py restore <user_id> <agent_id> <ts> --apply --expected-updated-at <ts>     # 条件回滚（推荐）
  python3 scripts/dream_rollback.py restore <user_id> <agent_id> <ts> --apply --force                        # 管理员无条件覆盖

Redis 连接默认 user_apis 的 host/port/db，可用
FLOWSYS_REDIS_HOST / FLOWSYS_REDIS_PORT / FLOWSYS_REDIS_DB 覆盖。
"""
from __future__ import annotations

import json
import os
import sys
from typing import Any, Dict, List, Optional, cast

# backend/ 上 sys.path，便于直接 python3 scripts/dream_rollback.py 运行
_BACKEND = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _BACKEND not in sys.path:
    sys.path.insert(0, _BACKEND)

import redis  # noqa: E402

from infra.redis_types import SyncRedisLike  # noqa: E402

try:
    from subsystems.user_system.user_apis import REDIS_HOST, REDIS_PORT, REDIS_USER_DB  # type: ignore
except Exception:
    REDIS_HOST, REDIS_PORT, REDIS_USER_DB = "127.0.0.1", 6379, 7  # pyright: ignore[reportConstantRedefinition] —— 模块加载期一次性初始化

from agent.memory_system.dream import (  # noqa: E402
    dream_snapshot_meta,
    list_dream_snapshots,
    restore_dream_snapshot,
)


def _client() -> SyncRedisLike:
    return cast(
        SyncRedisLike,
        redis.Redis(
            host=os.getenv("FLOWSYS_REDIS_HOST", REDIS_HOST),
            port=int(os.getenv("FLOWSYS_REDIS_PORT", REDIS_PORT)),
            db=int(os.getenv("FLOWSYS_REDIS_DB", REDIS_USER_DB)),
        ),
    )


def _cmd_list(r: SyncRedisLike, uid: str, aid: str) -> int:
    snaps = list_dream_snapshots(r, uid, aid)
    if not snaps:
        print(f"(no dream snapshots for {uid}/{aid})")
        return 0
    print(f"{len(snaps)} snapshot(s) for {uid}/{aid} (new→old):")
    for ts in snaps:
        meta = dream_snapshot_meta(r, uid, aid, ts) or {}
        lens = {k[:-4]: v for k, v in meta.items() if k.endswith("_len")}
        print(f"  {ts}  encrypted={meta.get('encrypted')}  {lens}")
    return 0


def _cmd_show(r: SyncRedisLike, uid: str, aid: str, ts: str) -> int:
    meta = dream_snapshot_meta(r, uid, aid, ts)
    if not meta:
        print(f"snapshot not found: {uid}/{aid}@{ts}")
        return 1
    print(f"snapshot {uid}/{aid}@{ts}:")
    for k, v in meta.items():
        print(f"  {k}: {v}")
    return 0


def _read_live_updated_at(r: SyncRedisLike, uid: str, aid: str) -> str:
    raw = r.get(f"agent:{uid}:{aid}")
    if not raw:
        return ""
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8", "replace")
    try:
        obj: Any = json.loads(raw)
        if isinstance(obj, dict):
            val: Any = cast(Dict[str, Any], obj).get("updated_at")
            return str(val or "")
        return ""
    except Exception:
        return ""


def _cmd_restore(
    r: SyncRedisLike,
    uid: str,
    aid: str,
    ts: str,
    apply: bool,
    *,
    expected_updated_at: Optional[str] = None,
    force: bool = False,
) -> int:
    meta = dream_snapshot_meta(r, uid, aid, ts)
    if not meta:
        print(f"snapshot not found: {uid}/{aid}@{ts}")
        return 1
    live_ts = _read_live_updated_at(r, uid, aid)
    if not apply:
        print("DRY-RUN（未写回）。将把以下字段从快照回滚进 live record：")
        for k in meta:
            if k.endswith("_len"):
                print(f"  {k[:-4]}  ({meta[k]} chars)")
        print(f"当前 live updated_at: {live_ts or '(none)'}")
        print("\n确认无误后执行条件回滚（若期间有新写入会自动拒绝）：")
        print(
            f"  python3 scripts/dream_rollback.py restore {uid} {aid} {ts} "
            f"--apply --expected-updated-at \"{live_ts}\""
        )
        print("（若确需管理员无条件覆盖，须显式加 --force 替代 --expected-updated-at）")
        return 0
    if not force and not (expected_updated_at and expected_updated_at.strip()):
        print("ERROR: --apply 必须同时提供 --expected-updated-at <ts>（或显式 --force 无条件覆盖）")
        return 2
    res = restore_dream_snapshot(
        r,
        uid,
        aid,
        ts,
        expected_updated_at=expected_updated_at,
        force=force,
    )
    print(res)
    return 0 if res.get("ok") else 1


def main(argv: List[str]) -> int:
    if len(argv) < 2:
        print(__doc__)
        return 2
    cmd = argv[1]
    r = _client()
    try:
        if cmd == "list" and len(argv) == 4:
            return _cmd_list(r, argv[2], argv[3])
        if cmd == "show" and len(argv) == 5:
            return _cmd_show(r, argv[2], argv[3], argv[4])
        if cmd == "restore" and len(argv) >= 5:
            uid, aid, ts = argv[2], argv[3], argv[4]
            apply = False
            force = False
            expected_updated_at: Optional[str] = None
            i = 5
            while i < len(argv):
                arg = argv[i]
                if arg == "--apply":
                    apply = True
                    i += 1
                elif arg == "--force":
                    force = True
                    i += 1
                elif arg == "--expected-updated-at" and i + 1 < len(argv):
                    expected_updated_at = argv[i + 1]
                    i += 2
                else:
                    print(__doc__)
                    return 2
            return _cmd_restore(
                r,
                uid,
                aid,
                ts,
                apply,
                expected_updated_at=expected_updated_at,
                force=force,
            )
    except Exception as e:
        print(f"ERROR: {e}")
        return 1
    print(__doc__)
    return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
