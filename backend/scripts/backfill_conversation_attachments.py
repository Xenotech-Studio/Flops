#!/usr/bin/env python3
"""
回填对话级 attachments 清单（一次性脚本）。

新规则:对话根 meta 维护一个 `attachments` 列表(url 去重),双向写入:
  - 用户上传:user 消息的 metadata.flops_attachments
  - Agent 上传:assistant 工具调用 `local_file_to_attachment_url` 的成功 tool result

老对话没走过新写入点,要扫历史消息把已存在的文件补进 attachments,
以便"对话信息"弹窗能展示完整列表。

按 url 去重;若条目已存在则不覆盖(保留更早的 source/created_at)。

用法(仓库根目录,与 conversation_redis_maintenance.py 同级):
  python3 backend/scripts/backfill_conversation_attachments.py --dry-run
  python3 backend/scripts/backfill_conversation_attachments.py
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import redis  # type: ignore

from conversation_system.store import (
    list_conversation_root_keys,
    load_merged_conversation,
    parse_conversation_key,
    save_merged_conversation,
)


def _connect():
    try:
        from user_system.user_apis import REDIS_HOST, REDIS_PORT, REDIS_USER_DB
    except ImportError:
        REDIS_HOST, REDIS_PORT, REDIS_USER_DB = "127.0.0.1", 6379, 7
    return redis.Redis(
        host=REDIS_HOST,
        port=REDIS_PORT,
        db=REDIS_USER_DB,
        decode_responses=False,
    )


def _coerce_str(v: Any) -> str:
    return str(v).strip() if v is not None else ""


def _extract_from_messages(messages: List[Any]) -> List[Dict[str, Any]]:
    """扫一遍消息,产出按时间顺序、url 去重的附件列表。"""
    seen_urls: set = set()
    out: List[Dict[str, Any]] = []
    tool_call_name_by_id: Dict[str, str] = {}

    for msg in messages:
        if not isinstance(msg, dict):
            continue
        role = msg.get("role")

        if role == "assistant":
            tool_calls = msg.get("tool_calls")
            if isinstance(tool_calls, list):
                for tc in tool_calls:
                    if not isinstance(tc, dict):
                        continue
                    tc_id = _coerce_str(tc.get("id"))
                    fn = tc.get("function") if isinstance(tc.get("function"), dict) else {}
                    name = _coerce_str(fn.get("name"))
                    if tc_id and name:
                        tool_call_name_by_id[tc_id] = name
            continue

        if role == "user":
            meta = msg.get("metadata") if isinstance(msg.get("metadata"), dict) else {}
            atts = meta.get("flops_attachments") if isinstance(meta, dict) else None
            if not isinstance(atts, list):
                continue
            ts = _coerce_str(meta.get("timestamp")) if isinstance(meta, dict) else ""
            for att in atts:
                if not isinstance(att, dict):
                    continue
                url = _coerce_str(att.get("url"))
                if not url or url in seen_urls:
                    continue
                row: Dict[str, Any] = {
                    "url": url,
                    "filename": _coerce_str(att.get("filename")) or "attachment",
                    "source": "user",
                }
                if ts:
                    row["created_at"] = ts
                mt = _coerce_str(att.get("mime_type"))
                if mt:
                    row["mime_type"] = mt
                seen_urls.add(url)
                out.append(row)
            continue

        if role == "tool":
            tc_id = _coerce_str(msg.get("tool_call_id"))
            if not tc_id:
                continue
            if tool_call_name_by_id.get(tc_id) != "local_file_to_attachment_url":
                continue
            content = msg.get("content")
            if not isinstance(content, str) or not content.strip():
                continue
            try:
                result = json.loads(content)
            except (json.JSONDecodeError, TypeError):
                continue
            if not isinstance(result, dict):
                continue
            if not (result.get("ok") is True or result.get("success") is True):
                continue
            url = _coerce_str(result.get("url"))
            if not url or url in seen_urls:
                continue
            row = {
                "url": url,
                "filename": _coerce_str(result.get("filename")) or "attachment",
                "source": "agent",
            }
            mt = _coerce_str(result.get("mime_type"))
            if mt:
                row["mime_type"] = mt
            sz = result.get("size_bytes")
            if isinstance(sz, int) and sz >= 0:
                row["size_bytes"] = sz
            seen_urls.add(url)
            out.append(row)
            continue

    return out


def _merge_into_existing(
    existing: Any, scanned: List[Dict[str, Any]]
) -> Tuple[List[Dict[str, Any]], int]:
    """已存在的条目不动;扫出来的若 url 未出现,追加到末尾。返回(合并后列表, 新增数)。"""
    base: List[Dict[str, Any]] = []
    seen: set = set()
    if isinstance(existing, list):
        for it in existing:
            if not isinstance(it, dict):
                continue
            url = _coerce_str(it.get("url"))
            if not url or url in seen:
                continue
            seen.add(url)
            base.append(it)
    added = 0
    for it in scanned:
        url = it.get("url")
        if not url or url in seen:
            continue
        seen.add(url)
        base.append(it)
        added += 1
    return base, added


def process_one(
    r: Any, conv_key: str
) -> Optional[Tuple[int, int, int, List[Dict[str, Any]], Dict[str, Any]]]:
    """返回 (added, existing_count, scanned_count, final_list, merged_conversation),
    无法处理时返回 None。"""
    parsed = parse_conversation_key(conv_key)
    if not parsed:
        return None
    merged = load_merged_conversation(r, conv_key)
    if not isinstance(merged, dict):
        return None
    messages = merged.get("messages")
    if not isinstance(messages, list):
        return None
    scanned = _extract_from_messages(messages)
    existing = merged.get("attachments")
    final, added = _merge_into_existing(existing, scanned)
    existing_count = (
        len([x for x in existing if isinstance(x, dict)]) if isinstance(existing, list) else 0
    )
    return added, existing_count, len(scanned), final, merged


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true", help="只扫描打印,不写回")
    ap.add_argument(
        "--user",
        default="",
        help="可选,仅处理某个 user_id(精确匹配,留空处理所有)",
    )
    ap.add_argument(
        "--conversation",
        default="",
        help="可选,仅处理某个 conversation_id(精确匹配,留空处理所有)",
    )
    ap.add_argument("--verbose", "-v", action="store_true", help="逐对话打印")
    args = ap.parse_args()

    r = _connect()
    keys = list_conversation_root_keys(r)
    total = 0
    touched = 0
    total_added = 0
    for k in keys:
        ks = k if isinstance(k, str) else _coerce_str(k)
        parsed = parse_conversation_key(ks)
        if not parsed:
            continue
        uid, cid = parsed
        if args.user and uid != args.user:
            continue
        if args.conversation and cid != args.conversation:
            continue
        total += 1
        result = process_one(r, ks)
        if result is None:
            continue
        added, existing_count, scanned_count, final, merged = result
        if args.verbose or added > 0:
            print(
                f"[{ks}] scanned={scanned_count} existing={existing_count} added={added}"
            )
        if added > 0:
            total_added += added
            touched += 1
            if not args.dry_run:
                merged["attachments"] = final
                save_merged_conversation(r, ks, merged)

    mode = "DRY-RUN" if args.dry_run else "APPLIED"
    print(
        f"\n{mode}: conversations_scanned={total} touched={touched} attachments_added={total_added}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
