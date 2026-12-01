#!/usr/bin/env python3
"""开发者本机：解 client 端 "复制诊断资料" 按钮生成的 blob，dump 出对话明文用于排查。

blob 形态：flops-diag:v1:<base64-json>
JSON 字段：
  schema_version, conv_id, user_id, bound_agent_id?, k_conv_b64, k_agent_b64?, exported_at

用法：
  python scripts/dev_decrypt_diag.py < conversation.diag
  python scripts/dev_decrypt_diag.py --with-agent < conversation.diag
  python scripts/dev_decrypt_diag.py --failed-summary-log failure.log < conversation.diag

依赖 Redis 在 localhost:6379 db=7（与生产 Flops 一致）；--redis-url 可覆盖。

请在自己开发机上跑；不要把 blob 转发给非授权方。
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

# repo 根 → 让我们可以 import backend.*
_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_BACKEND_DIR = os.path.join(_REPO_ROOT, "backend")
if _BACKEND_DIR not in sys.path:
    sys.path.insert(0, _BACKEND_DIR)

_FRAMEWORK_SRC = os.path.join(_BACKEND_DIR, "flops_agent", "src")
sys.path.insert(0, _FRAMEWORK_SRC)

_BLOB_PREFIX = "flops-diag:v1:"


def _parse_blob(raw: str) -> Dict[str, Any]:
    s = (raw or "").strip()
    if not s.startswith(_BLOB_PREFIX):
        raise ValueError(f"blob 缺少前缀 {_BLOB_PREFIX!r}")
    body = s[len(_BLOB_PREFIX):]
    try:
        decoded = base64.b64decode(body, validate=True)
    except Exception as e:
        raise ValueError(f"base64 解码失败：{e}")
    try:
        payload = json.loads(decoded.decode("utf-8"))
    except Exception as e:
        raise ValueError(f"JSON 解析失败：{e}")
    if not isinstance(payload, dict):
        raise ValueError("blob 不是 JSON object")
    if payload.get("schema_version") != 1:
        raise ValueError(f"schema_version 不识别：{payload.get('schema_version')!r}")
    if not payload.get("conv_id") or not payload.get("user_id"):
        raise ValueError("blob 缺少 conv_id / user_id")
    # k_conv_b64 / k_agent_b64 都是可选：明文对话 / 明文 agent 时 blob 里没有
    return payload


def _decrypt_simple_field(blob_b64: str, key: bytes) -> Any:
    """title_ciphertext / memory_impressions[].summary_ciphertext 这种 json.dumps + AES-GCM 字段。"""
    from flops_agent.crypto.aes import aes_gcm_decrypt

    raw = base64.b64decode(blob_b64)
    pt = aes_gcm_decrypt(raw, key)
    return json.loads(pt.decode("utf-8"))


def read_recommendations(payload: Dict[str, Any]) -> List[Dict[str, Any]]:
    from agent.conversation_system.protected_reply_envelope import ReplyScope, open_envelope
    from flops_agent.crypto.aes import AesGcmError

    def key_for(field: str) -> bytes | None:
        key = base64.b64decode(payload[field], validate=True) if payload.get(field) else None
        if key is not None and len(key) != 32:
            raise ValueError(f"Invalid {field} length")
        return key

    records = payload.get("reply_recommendations")
    if not isinstance(records, list):
        raise ValueError("诊断包未包含回复建议记录")
    conv_key = key_for("k_conv_b64")
    agent_key = key_for("k_agent_b64")
    result = []
    for record in records:
        entry = {name: record[name] for name in (
            "run_id", "assistant_msg_id", "message_version", "outcome", "option_count", "call",
        )}
        options = record.get("options")
        blob = record.get("ciphertext")
        locked = None
        if blob:
            options = None
            scope_data = record.get("scope")
            if scope_data:
                scope = ReplyScope(**scope_data)
                if (scope.account_id, scope.conversation_id, scope.agent_id, scope.source_run_id,
                    scope.source_message_id, scope.source_message_version) != (
                    payload["user_id"], payload["conv_id"], payload["bound_agent_id"], entry["run_id"],
                    entry["assistant_msg_id"], entry["message_version"],
                ):
                    raise ValueError("回复建议的 Agent 作用域不匹配")
                if agent_key:
                    options = open_envelope(agent_key, scope, "options", entry["run_id"], blob)
                else:
                    locked = "missing_agent_key"
            elif conv_key:
                try:
                    inner = _decrypt_simple_field(blob, conv_key)
                    if isinstance(inner, dict) and inner.get("conversation_id") == payload["conv_id"] and all(
                        inner.get(field) == entry[field] for field in ("run_id", "assistant_msg_id", "message_version")
                    ):
                        options = inner.get("options")
                except AesGcmError:
                    pass
            else:
                locked = "missing_conversation_key"
        if options is not None:
            if not isinstance(options, list) or len(options) != entry["option_count"] or not all(
                isinstance(option, str) for option in options
            ):
                raise ValueError("回复建议选项格式或计数不匹配")
            entry["options"] = options
        elif entry["option_count"]:
            entry["options_unavailable"] = locked or "invalid_ciphertext"
        result.append(entry)
    return result


def _decrypt_conv(conv: Dict[str, Any], k_conv: Optional[bytes], k_agent: Optional[bytes]) -> Dict[str, Any]:
    from agent.conversation_system.message_crypto import decrypt_message_for_use

    out = dict(conv)
    # title
    ct = out.get("title_ciphertext")
    if isinstance(ct, str) and ct.strip() and k_conv is not None:
        try:
            out["title"] = _decrypt_simple_field(ct, k_conv)
        except Exception as e:
            out["title"] = f"[title decrypt failed: {type(e).__name__} {e}]"
    elif isinstance(ct, str) and ct.strip():
        out["title"] = "[title encrypted — blob 未含 K_conv]"
    # messages
    msgs = out.get("messages")
    if isinstance(msgs, list) and k_conv is not None:
        out["messages"] = [
            decrypt_message_for_use(m, k_conv) if isinstance(m, dict) else m for m in msgs
        ]
    # memory_impressions[].summary
    segs = out.get("memory_impressions")
    if isinstance(segs, list) and k_agent is not None:
        new_segs: List[Dict[str, Any]] = []
        for seg in segs:
            if not isinstance(seg, dict):
                new_segs.append(seg)
                continue
            s = dict(seg)
            ct = s.get("summary_ciphertext")
            if isinstance(ct, str) and ct.strip() and not s.get("summary"):
                try:
                    s["summary"] = _decrypt_simple_field(ct, k_agent)
                except Exception as e:
                    s["summary"] = f"[summary decrypt failed: {type(e).__name__} {e}]"
            new_segs.append(s)
        out["memory_impressions"] = new_segs
    return out


def _dump_human(conv: Dict[str, Any], agent_rec: Optional[Dict[str, Any]]) -> None:
    print("=" * 72)
    print(f"对话标题  : {conv.get('title')!r}")
    print(f"对话 ID   : {conv.get('id')}")
    print(f"user_id   : {conv.get('user_id')}")
    print(f"agent     : {conv.get('bound_agent_id')!r}")
    print(f"创建      : {conv.get('created_at')}")
    print(f"更新      : {conv.get('updated_at')}")
    print(f"加密      : {bool(conv.get('encrypted'))}")
    msgs = conv.get("messages") or []
    print(f"消息条数  : {len(msgs)}")
    print("=" * 72)
    print()
    for i, m in enumerate(msgs):
        if not isinstance(m, dict):
            continue
        role = m.get("role")
        ts = m.get("timestamp") or m.get("created_at") or ""
        content = m.get("content")
        if isinstance(content, list):
            content = "\n".join(
                part.get("text", "") if isinstance(part, dict) else str(part) for part in content
            )
        print(f"--- [{i}] {role} {ts} ---")
        if isinstance(content, str):
            print(content.strip() or "(空)")
        else:
            print(repr(content))
        rc = m.get("reasoning_content")
        if isinstance(rc, str) and rc.strip():
            print(f"  [thinking] {rc[:200].strip()}{'...' if len(rc) > 200 else ''}")
        tcs = m.get("tool_calls")
        if isinstance(tcs, list) and tcs:
            for j, tc in enumerate(tcs):
                if not isinstance(tc, dict):
                    continue
                func = tc.get("function") if isinstance(tc.get("function"), dict) else None
                fn = func.get("name") if func else tc.get("name")
                args = func.get("arguments") if func else tc.get("arguments")
                print(f"  [tool_call #{j}] {fn}")
                if args is not None:
                    # arguments 通常是 JSON 字符串；尝试解析后 pretty 印，超长省略
                    parsed = None
                    if isinstance(args, str):
                        try:
                            parsed = json.loads(args)
                        except Exception:
                            parsed = args
                    else:
                        parsed = args
                    if isinstance(parsed, (dict, list)):
                        pretty = json.dumps(parsed, ensure_ascii=False, indent=2)
                    else:
                        pretty = str(parsed)
                    for line in pretty.splitlines():
                        print(f"      {line}")
        print()
    segs = conv.get("memory_impressions") or []
    if segs:
        print("=" * 72)
        print("对话印象")
        print("=" * 72)
        for s in segs:
            if not isinstance(s, dict):
                continue
            print(f"[{s.get('calendar_day')!r}] {s.get('started_at')} → {s.get('ended_at')}")
            print((s.get("summary") or "").strip())
            print()
    if agent_rec:
        print("=" * 72)
        print(f"agent record: {agent_rec.get('agent_id')}")
        print("=" * 72)
        for k in ("soul", "memory", "memory_recent"):
            v = agent_rec.get(k)
            if isinstance(v, str) and v.strip():
                print(f"--- {k} ---")
                print(v.strip())
                print()
        md = agent_rec.get("memory_days")
        if isinstance(md, dict) and md:
            print("--- memory_days ---")
            for day in sorted(md.keys(), reverse=True):
                print(f"# {day}")
                print((md.get(day) or "").strip())
                print()


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--blob", help="诊断 blob 字符串；不传则从 stdin 读取")
    ap.add_argument("--redis-url", default=os.environ.get("FLOPS_DEV_REDIS_URL", "redis://localhost:6379/7"))
    ap.add_argument("--json", action="store_true", help="按 JSON 输出完整结构而不是人读格式")
    ap.add_argument("--with-agent", action="store_true", help="顺带 dump 整个 agent record（需 blob 含 k_agent_b64）")
    ap.add_argument("--failed-summary-log", type=Path, help="读取一行 context_compaction_result 日志并离线解密")
    ap.add_argument("--reply-recommendations", action="store_true", help="只从诊断包离线读取逐轮回复建议")
    args = ap.parse_args()
    if args.failed_summary_log is not None and (args.blob or args.with_agent):
        ap.error("--failed-summary-log 从 stdin 读取诊断包，无需 --blob 或 --with-agent")

    raw = args.blob if args.blob else sys.stdin.read()
    payload = _parse_blob(raw)
    if args.reply_recommendations:
        if args.failed_summary_log is not None or args.with_agent or args.blob:
            ap.error("--reply-recommendations 只从 stdin 读取诊断包")
        print(json.dumps(read_recommendations(payload), ensure_ascii=False, indent=2))
        return 0
    if args.failed_summary_log is not None:
        from agent.conversation_system.rejected_summary import RejectedSummaryFormatError, decrypt_rejected_summary
        from flops_agent.crypto.aes import AesGcmError

        line = args.failed_summary_log.read_text(encoding="utf-8").strip()
        report = json.loads(line.split("context_compaction_result ", 1)[-1] if not line.startswith("{") else line)
        if not isinstance(report, dict):
            raise ValueError("Invalid compaction diagnostic record")
        try:
            summary = decrypt_rejected_summary(report, payload)
        except RejectedSummaryFormatError as exc:
            sys.stderr.write(f"{exc}\n")
            return 1
        except AesGcmError:
            sys.stderr.write("Failed-summary authentication failed. Check the log and the conversation key.\n")
            return 1
        if args.json:
            print(json.dumps({"task_id": report["task_id"], "summary": summary}, ensure_ascii=False))
        else:
            sys.stdout.write(summary)
        return 0

    import redis
    from agent.conversation_system.store import load_merged_conversation
    from agent.crypto_system.crypto_context import set_active_kconv
    from agent.identity_system.crypto import decrypt_agent_record_for_use

    conv_id = str(payload["conv_id"])
    user_id = str(payload["user_id"])
    bound_agent_id = str(payload.get("bound_agent_id") or "").strip() or None
    k_conv = None
    if payload.get("k_conv_b64"):
        k_conv = base64.b64decode(payload["k_conv_b64"])
        if len(k_conv) != 32:
            raise ValueError(f"K_conv 长度异常：{len(k_conv)}")
    k_agent = None
    if payload.get("k_agent_b64"):
        k_agent = base64.b64decode(payload["k_agent_b64"])
        if len(k_agent) != 32:
            raise ValueError(f"K_agent 长度异常：{len(k_agent)}")

    sys.stderr.write(
        f"# blob exported_at={payload.get('exported_at')} conv={conv_id} user={user_id} "
        f"agent={bound_agent_id} with_conv_key={bool(k_conv)} with_agent_key={bool(k_agent)}\n"
    )
    sys.stderr.write(f"# connecting to {args.redis_url} ...\n")

    r = redis.from_url(args.redis_url, decode_responses=False)
    key = f"conversation:{user_id}:{conv_id}"
    if not r.exists(key):
        sys.stderr.write(f"!! conversation key 不存在：{key}\n")
        return 1
    # chat_v2 之后消息分桶存在 message_order + per-message child key，必须走
    # load_merged_conversation 才能拼回完整 messages[]。加密对话需要 K_conv 在
    # contextvar 里 才能反解 content_ciphertext。
    if k_conv is not None:
        set_active_kconv(k_conv)
    conv = load_merged_conversation(r, key)
    if not isinstance(conv, dict):
        sys.stderr.write("!! load_merged_conversation 返回非 dict\n")
        return 1

    conv = _decrypt_conv(conv, k_conv, k_agent)

    agent_rec = None
    if args.with_agent and bound_agent_id and k_agent is not None:
        agent_key = f"agent:{user_id}:{bound_agent_id}"
        raw_agent = r.get(agent_key)
        if raw_agent:
            try:
                ar = json.loads(raw_agent.decode("utf-8") if isinstance(raw_agent, bytes) else raw_agent)
                if isinstance(ar, dict):
                    agent_rec = decrypt_agent_record_for_use(ar, k_agent)
            except Exception as e:
                sys.stderr.write(f"!! agent record 解失败：{e}\n")

    if args.json:
        print(json.dumps({"conversation": conv, "agent": agent_rec}, ensure_ascii=False, indent=2))
    else:
        _dump_human(conv, agent_rec)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
    except Exception as e:
        sys.stderr.write(f"error: {type(e).__name__}\n")
        sys.exit(1)
