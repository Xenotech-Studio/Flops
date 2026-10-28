"""Explicit, additive migration. Supply --backup PATH on the first migration of a live WAL DB.

Rollback: deploy a reader that preserves conversation_inbound first; do NOT restore
an old database over live writes. --rollback drops only EMPTY new tables and refuses
when receipts exist. Retain populated tables on application rollback; exporting and
reconciling outstanding receipts is required before removal.
"""
from __future__ import annotations
import argparse
import sqlite3
from pathlib import Path
from .inbound import SCHEMA


def migrate(path: str, *, backup: str | None = None, rollback: bool = False) -> None:
    if backup:
        target=Path(backup)
        if target.exists():
            raise FileExistsError(target)
        # SQLite online backup includes committed WAL; a file copy alone does not.
        with sqlite3.connect('file:'+path+'?mode=ro',uri=True) as source, sqlite3.connect(backup) as dest:
            source.backup(dest,pages=256,sleep=0.01)
            if dest.execute('PRAGMA quick_check').fetchone()[0] != 'ok':
                raise RuntimeError('backup verification failed')
    with sqlite3.connect(path,isolation_level=None) as conn:
        conn.execute('PRAGMA busy_timeout=5000')
        if rollback:
            exists=conn.execute("SELECT 1 FROM sqlite_master WHERE name='conversation_inbound'").fetchone()
            if exists and conn.execute('SELECT count(*) FROM conversation_inbound').fetchone()[0]:
                raise RuntimeError('populated receipts must be retained; destructive rollback refused')
            conn.executescript('BEGIN IMMEDIATE; DROP TABLE IF EXISTS conversation_delivery_lease; DROP TABLE IF EXISTS conversation_inbound; COMMIT;')
        else:
            conn.executescript('BEGIN IMMEDIATE;'+SCHEMA+'COMMIT;')


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--database',required=True)
    parser.add_argument('--backup')
    parser.add_argument('--rollback',action='store_true')
    args=parser.parse_args()
    migrate(args.database,backup=args.backup,rollback=args.rollback)
