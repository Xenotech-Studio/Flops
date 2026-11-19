"""开发测试用录音机存储。

独立 SQLite 文件 backend/dev_recordings.db，与 Flops 主库解耦——只服务于
FlopsMobile DevTestScreen 的录音机功能，方便调试时把 PCM/转录文本/时长一起留底。

接口（全部无鉴权）：
  POST   /api/dev/recordings        multipart 上传一条录音
  GET    /api/dev/recordings        列表（不含 audio_data）
  GET    /api/dev/recordings/{id}   详情（audio_data 转 base64 返回）
  DELETE /api/dev/recordings/{id}   删除

仅作开发工具，正式产品流程不要依赖。
"""
from __future__ import annotations
from infra.paths import DATA_DIR

import base64
import sqlite3
import threading
import uuid
from datetime import datetime, timezone
from typing import Optional

from fastapi import APIRouter, File, Form, HTTPException, UploadFile

router = APIRouter()

# DB 文件落在数据目录（infra.paths.DATA_DIR，默认 /home/ubuntu/database/），代码目录里不放运行产物
_DB_PATH = DATA_DIR / "dev_recordings.db"
_local = threading.local()


def _get_conn() -> sqlite3.Connection:
    conn: Optional[sqlite3.Connection] = getattr(_local, "conn", None)
    if conn is None:
        conn = sqlite3.connect(str(_DB_PATH), check_same_thread=False, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA synchronous = NORMAL")
        conn.execute("PRAGMA busy_timeout = 5000")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS dev_recordings (
                id TEXT PRIMARY KEY,
                title TEXT DEFAULT '',
                transcribed_text TEXT DEFAULT '',
                duration_ms INTEGER DEFAULT 0,
                audio_data BLOB,
                created_at TEXT DEFAULT (datetime('now'))
            )
            """
        )
        _local.conn = conn
    return conn


@router.post("/api/dev/recordings")
async def create_recording(
    audio: UploadFile = File(...),
    transcribed_text: str = Form(""),
    duration_ms: int = Form(0),
    title: str = Form(""),
):
    """收一条录音：audio 必填（WAV 字节流），其他三项可空。"""
    audio_bytes = await audio.read()
    if not audio_bytes:
        raise HTTPException(status_code=400, detail="audio is empty")

    rec_id = uuid.uuid4().hex
    created_at = datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
    conn = _get_conn()
    conn.execute(
        "INSERT INTO dev_recordings (id, title, transcribed_text, duration_ms, audio_data, created_at)"
        " VALUES (?, ?, ?, ?, ?, ?)",
        (rec_id, title or "", transcribed_text or "", int(duration_ms or 0), audio_bytes, created_at),
    )
    return {"ok": True, "id": rec_id}


@router.get("/api/dev/recordings")
async def list_recordings():
    """列表：按 created_at 倒序，不带 blob，含 audio_bytes 字段方便前端预估大小。"""
    conn = _get_conn()
    rows = conn.execute(
        "SELECT id, title, transcribed_text, duration_ms, created_at,"
        " LENGTH(audio_data) AS audio_bytes"
        " FROM dev_recordings ORDER BY created_at DESC"
    ).fetchall()
    return {
        "items": [
            {
                "id": r["id"],
                "title": r["title"] or "",
                "transcribed_text": r["transcribed_text"] or "",
                "duration_ms": r["duration_ms"] or 0,
                "audio_bytes": r["audio_bytes"] or 0,
                "created_at": r["created_at"],
            }
            for r in rows
        ]
    }


@router.get("/api/dev/recordings/{rec_id}")
async def get_recording(rec_id: str):
    """详情：含 base64 编码的 audio_data，供前端解码播放。"""
    conn = _get_conn()
    row = conn.execute(
        "SELECT id, title, transcribed_text, duration_ms, audio_data, created_at"
        " FROM dev_recordings WHERE id = ?",
        (rec_id,),
    ).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="recording not found")
    audio_blob: bytes = row["audio_data"] or b""
    return {
        "id": row["id"],
        "title": row["title"] or "",
        "transcribed_text": row["transcribed_text"] or "",
        "duration_ms": row["duration_ms"] or 0,
        "audio_base64": base64.b64encode(audio_blob).decode("ascii"),
        "audio_bytes": len(audio_blob),
        "created_at": row["created_at"],
    }


@router.delete("/api/dev/recordings/{rec_id}")
async def delete_recording(rec_id: str):
    conn = _get_conn()
    cur = conn.execute("DELETE FROM dev_recordings WHERE id = ?", (rec_id,))
    if cur.rowcount == 0:
        raise HTTPException(status_code=404, detail="recording not found")
    return {"ok": True}
