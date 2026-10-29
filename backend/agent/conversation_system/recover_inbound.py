"""Inspect expired input claims; explicit --apply fences/releases them after backup.

No message content, keys, run scheduling, or terminal receipts are changed.
Run with PYTHONPATH=backend. Default mode opens only a read-only SQLite URI.
Rollback is normally unnecessary: released input remains pending/delivered and
can be claimed by the service. Do not restore a whole backup over newer writes;
retain it for offline comparison and reviewed, per-record recovery instead.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sqlite3
import threading
import time


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--database', required=True, type=Path)
    parser.add_argument('--user', required=True)
    parser.add_argument('--conversation', required=True)
    parser.add_argument('--apply', action='store_true')
    parser.add_argument('--backup', type=Path)
    args = parser.parse_args()
    path = args.database.resolve()
    with sqlite3.connect(path.as_uri() + '?mode=ro', uri=True) as source:
        source.row_factory = sqlite3.Row
        rows = source.execute("""SELECT client_msg_id,state,version,lease_until,message_id,error
            FROM conversation_inbound WHERE user_id=? AND conversation_id=?
            AND state IN ('pending','waiting_key','processing','delivered') ORDER BY ordinal""",
            (args.user, args.conversation)).fetchall()
        print(json.dumps({'now':time.time(),'apply':args.apply,'inputs':[dict(row) for row in rows]}, ensure_ascii=False))
        if not args.apply:
            return
        if args.backup is None:
            parser.error('--apply requires --backup to a new file')
        # Exclusive creation prevents overwriting another recovery snapshot.
        os.close(os.open(args.backup, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
        with sqlite3.connect(args.backup) as target:
            source.backup(target)
    from infra import sqlite as sql
    sql.DB_PATH = path
    sql._local = threading.local()  # pyright: ignore[reportPrivateUsage] -- explicit maintenance connection
    from agent.conversation_system.data import inbound
    recovered = inbound.recover_expired(user_id=args.user, conversation_id=args.conversation)
    print(json.dumps({'released_expired_claims':recovered,'scheduled_runs':0}))


if __name__ == '__main__':
    main()
