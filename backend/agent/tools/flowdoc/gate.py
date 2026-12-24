"""
FlowDoc configuration helpers and read-gate (先读后改) enforcement.

Extracted from server.py.  Functions that touch Redis use redis_clients.redis_client_user.
"""
from infra import redis_clients
import json
import os
import re
import uuid
from typing import Awaitable, Callable, Optional, Dict, Any, List, Tuple, cast
from urllib.parse import quote


# FlowDoc 节点 id 实际是 12 位 hex；为不锁死格式也兼容了横杠 / 大写。
# 用于在「仍在流式中、JSON 可能没收完」时尽早取出 doc_id 做门禁判定。
_DOC_ID_IN_PARTIAL_JSON_RE = re.compile(r'"doc_id"\s*:\s*"([0-9a-fA-F\-]+)"')


def _extract_doc_id_from_partial_json(s: str) -> Optional[str]:  # pyright: ignore[reportUnusedFunction] —— 跨模块共用：server.py 导入
    """从可能不完整的 JSON 字符串中取 doc_id 值；只接受 hex+横杠 字符以避免误中。

    返回 None 表示当前累积里还没出现可识别的 doc_id；后续 delta 到了再调即可。
    """
    if not s:
        return None
    m = _DOC_ID_IN_PARTIAL_JSON_RE.search(s)
    return m.group(1) if m else None

# 可选依赖：tools.flowdoc 导入失败时留 None（门禁代读路径届时不可用）。
doc_read_handler: Optional[Callable[..., Awaitable[Dict[str, Any]]]]
try:
    from agent.tools.flowdoc.tools import doc_read_handler as _doc_read_handler_impl
    doc_read_handler = _doc_read_handler_impl
except Exception:
    doc_read_handler = None


def _flowdoc_token_for_user(user_id: str) -> Optional[str]:
    """按 user_id 从 user_system 实时取一个当前有效的 access_token（供拼 Bearer）。

    与对话完全解耦：只要有 user_id 就能认证——子对话 / 后台 run / 任意上下文都可用。
    一个用户可能有多个 token（多设备 / 手动签发，见 user_apis.issue_or_reuse_access_token
    的 `access_token:{user_id}:{token}` 结构）；取**剩余 TTL 最长**的那个（最近登录 / 续期的，
    最不易过期），永不过期(-1)排最前。用 SCAN 而非 KEYS 避免大库阻塞；竞态(-2 键刚过期)跳过。"""
    r = redis_clients.redis_client_user
    uid = (user_id or "").strip()
    if not r or not uid:
        return None
    prefix = f"access_token:{uid}:"
    best_token: Optional[str] = None
    best_score: float = -1.0  # 比任何有效 TTL 都小
    try:
        for raw_key in r.scan_iter(match=f"{prefix}*", count=200):
            key = raw_key.decode("utf-8") if isinstance(raw_key, (bytes, bytearray)) else str(raw_key)
            token = key[len(prefix):]
            if not token:
                continue
            ttl = r.ttl(key)  # -2 键不存在(竞态) / -1 永不过期 / >0 剩余秒
            if ttl == -2:
                continue
            score = float("inf") if ttl == -1 else float(ttl)
            if score > best_score:
                best_score, best_token = score, token
    except Exception:
        return None
    return best_token


def _get_flowdoc_config(
    user_id: str,
    conversation_id: str,
    *,
    flops_authorization: Optional[str] = None,
) -> Tuple[str, str]:
    """
    获取 FlowDoc API 的 base_url 与 auth_header。凭证按 **user_id 实时查库**、与对话解耦
    （原「登录凭证快照进会话 meta」的机制已废弃，见 store.apply_flowdoc_auth_meta 空实现）：
    1) 调用方传入 flops_authorization（当前 HTTP 请求 Authorization）→ 直接用，零查库（主对话前台路径）；
    2) 否则按 user_id 取有效 access_token 拼 `Bearer <token>`（子对话 / 后台 run 走这条）；
    3) 否则回退环境变量 FLOWDOC_AUTH_HEADER（部署兜底，一般不设）。
    conversation_id 已不参与认证解析（保留形参仅为兼容既有调用方，无需改签名）。
    """
    try:
        from config import FLOWDOC_API_BASE_URL as base_url
    except ImportError:
        base_url = os.getenv("FLOWDOC_API_BASE_URL", "")
    auth_header = (flops_authorization or "").strip()
    if not auth_header:
        tok = _flowdoc_token_for_user(user_id)
        if tok:
            auth_header = f"Bearer {tok}"
    if not auth_header:
        auth_header = (os.getenv("FLOWDOC_AUTH_HEADER") or "").strip()
    return base_url, auth_header


# FlowDoc：与 claudecode readFileState 类似的「先读后改」门禁（按 user + 会话 + doc_id 记在 Redis）
_FLOWDOC_READ_GATE_TTL_SEC = 7 * 24 * 3600


def _flowdoc_read_gate_key(user_id: str, conversation_id: str, doc_id: str) -> str:
    return f"flowdoc_read_gate:{user_id}:{conversation_id or ''}:{str(doc_id or '').strip()}"


def _flowdoc_mark_read_ok(
    user_id: str, conversation_id: str, doc_id: str, content_hash: Optional[str] = None
) -> None:
    """打「本对话已读过该 doc」标。content_hash 非空时把正文指纹存进 gate 值
    （doc_read 成功路径），编辑时对比可发现 read→edit 窗口内的外部改写；
    写类工具成功后仍传 None（值回落 "1"）——写回经 FlowDoc round-trip 可能被
    归一化，无法预知下次导出的指纹，存了反而每次连续编辑都误报 stale。"""
    if not redis_clients.redis_client_user:
        return
    did = str(doc_id or "").strip()
    if not did:
        return
    value = content_hash if isinstance(content_hash, str) and content_hash else "1"
    try:
        redis_clients.redis_client_user.set(
            _flowdoc_read_gate_key(user_id, conversation_id, did),
            value,
            ex=_FLOWDOC_READ_GATE_TTL_SEC,
        )
    except Exception:
        pass


def _flowdoc_last_read_hash(user_id: str, conversation_id: str, doc_id: str) -> Optional[str]:  # pyright: ignore[reportUnusedFunction] —— 跨模块共用：server.py 导入
    """取本对话对该 doc 最近一次 doc_read 的正文指纹；无记录或值为旧式 "1"（不含指纹）时返回 None。"""
    if not redis_clients.redis_client_user:
        return None
    did = str(doc_id or "").strip()
    if not did:
        return None
    try:
        raw = redis_clients.redis_client_user.get(_flowdoc_read_gate_key(user_id, conversation_id, did))
    except Exception:
        return None
    if raw is None:
        return None
    val = raw.decode("utf-8", "replace") if isinstance(raw, (bytes, bytearray)) else str(raw)
    return val if val and val != "1" else None


def _flowdoc_clear_read_ok(user_id: str, conversation_id: str, doc_id: str) -> None:  # pyright: ignore[reportUnusedFunction] —— 跨模块共用：server.py 导入
    if not redis_clients.redis_client_user:
        return
    did = str(doc_id or "").strip()
    if not did:
        return
    try:
        redis_clients.redis_client_user.delete(_flowdoc_read_gate_key(user_id, conversation_id, did))
    except Exception:
        pass


def _flowdoc_require_recent_read(user_id: str, conversation_id: str, doc_id: str) -> Optional[str]:
    """
    若返回非空字符串则为错误信息，调用方应 {success: False, error: ...}。
    无 Redis 时降级为不拦截（避免本地无 Redis 时不可用）。
    """
    if not redis_clients.redis_client_user:
        return None
    did = str(doc_id or "").strip()
    if not did:
        return None
    try:
        if redis_clients.redis_client_user.exists(_flowdoc_read_gate_key(user_id, conversation_id, did)):
            return None
    except Exception:
        return None
    return (
        "尚未对本 doc_id 在本对话中成功执行 doc_read。请先调用 doc_read，再执行 "
        "doc_write_as_md / doc_edit_as_md。（读一次即可，同一编辑过程里后续的连续/批量编辑无需重复 doc_read。）"
    )


# doc_patch_as_md 暂时不暴露给 agent（见 server.py 注释），保留在 set 里以便回插时无需改这里
_FLOWDOC_MUTATING_TOOLS = frozenset({"doc_write_as_md", "doc_edit_as_md", "doc_patch_as_md"})


async def _flowdoc_coerce_write_to_read_if_gate_blocked(  # pyright: ignore[reportUnusedFunction] —— 跨模块共用：server.py / conversation_system/flops_runner.py 导入
    *,
    tool_name: str,
    parsed_tool_args: Dict[str, Any],
    user_id: str,
    conversation_id: str,
    flops_authorization: Optional[str],
    tool_calls_dict: List[Dict[str, Any]],
    assistant_msg: Dict[str, Any],
    slot_index: int,
) -> Tuple[bool, Optional[Dict[str, Any]]]:
    """
    聊天主循环专用：若写类工具因 read 门禁被拒，则把该槽位改写为 doc_read 并代执行读取，
    使 Redis 历史中不出现「未先读就写」的 tool 记录（与 claudecode 强制 Read 思路一致，但更温和）。
    返回 (True, result) 时调用方应跳过 execute_tool，直接使用 result。
    """
    if tool_name not in _FLOWDOC_MUTATING_TOOLS:
        return False, None
    doc_id = str(parsed_tool_args.get("doc_id") or "").strip()
    if not doc_id:
        return False, None
    gate_err = _flowdoc_require_recent_read(user_id, conversation_id, doc_id)
    if not gate_err:
        return False, None
    base_url, auth_header = _get_flowdoc_config(
        user_id, conversation_id, flops_authorization=flops_authorization
    )
    if not base_url or not auth_header:
        return False, None
    # 防绕过：目标若位于无权/只读/加密禁用草稿区域（含 conversation_id 为空场景），
    # 绝不代执行 doc_read 泄密，交由下游写工具按草稿权限直接拒绝。
    if user_id:
        try:
            from agent.tools.flowdoc.draft_area import guard_item_access

            draft_err = await guard_item_access(
                doc_id,
                access_mode="write",
                user_id=user_id,
                conversation_id=conversation_id or "",
                base_url=base_url,
                auth_header=auth_header,
            )
            if draft_err is not None:
                return False, None
        except Exception:
            return False, None
    if doc_read_handler is None:
        # 与原先直接调用 None 一样是异常路径（导入失败的部署缺陷），只是报错更明确。
        raise RuntimeError("doc_read_handler unavailable: tools.flowdoc import failed")
    read_res: Dict[str, Any] = await doc_read_handler(
        doc_id=doc_id,
        base_url=base_url,
        auth_header=auth_header,
    )
    if not isinstance(read_res, dict):  # pyright: ignore[reportUnnecessaryIsInstance] —— 运行时防御：外部 handler 返回值
        read_res = {"success": False, "error": str(read_res)}
    if read_res.get("success"):
        _ch = read_res.get("content_hash")
        _flowdoc_mark_read_ok(
            user_id, conversation_id, doc_id,
            content_hash=_ch if isinstance(_ch, str) else None,
        )
    syn_args = json.dumps({"doc_id": doc_id}, ensure_ascii=False)
    if slot_index < 0 or slot_index >= len(tool_calls_dict):
        return False, None
    tc_id = tool_calls_dict[slot_index].get("id") or f"call_{uuid.uuid4().hex[:8]}"
    rewritten = {
        "id": tc_id,
        "type": "function",
        "function": {"name": "doc_read", "arguments": syn_args},
    }
    tool_calls_dict[slot_index] = rewritten
    _atc = assistant_msg.get("tool_calls")
    if isinstance(_atc, list):
        _atc_list = cast(List[Any], _atc)
        if slot_index < len(_atc_list):
            _atc_list[slot_index] = dict(rewritten)

    out: Dict[str, Any] = dict(read_res)
    if out.get("success"):
        _note = (
            "[服务端：本次未先 doc_read，已拦截原编辑/写入工具并代你执行 doc_read；"
            "请基于返回的 markdown 再调用 doc_write_as_md / doc_edit_as_md。]"
        )
        out["message"] = f"{(out.get('message') or '').strip()} {_note}".strip()
        out["_flowdoc_coerced_from_gate"] = True
    else:
        out["error"] = (
            f"{gate_err} 已代执行 doc_read 仍失败: {out.get('error') or 'unknown'}"
        )
        out["_flowdoc_coerced_from_gate"] = True
    return True, out


def _get_flowdoc_ws_url(  # pyright: ignore[reportUnusedFunction] —— 跨模块共用：routers/flowdoc.py 导入
    base_url: str, doc_id: str, origin_device_id: str = ""
) -> str:
    """从 FlowDoc HTTP base URL 得到 WebSocket URL。

    ``origin_device_id``：发起方设备标识。HTTP 侧走 ``X-Flops-Device-Id`` header，但
    浏览器 WebSocket API 不能设置自定义 header，故以 ``?origin_device_id=`` query 携带。刻意
    不叫 ``device_id`` —— 那个名字在工具调用链里表示「目标执行端」。空则不附加。"""
    base = (base_url or "").strip().rstrip("/")
    if base.startswith("https://"):
        base = "wss://" + base[8:]
    elif base.startswith("http://"):
        base = "ws://" + base[7:]
    elif base and not base.startswith("ws"):
        base = "wss://" + base
    if "/api" not in base:
        base = base + "/api"
    url = f"{base}/ws/{doc_id}"
    dev = (origin_device_id or "").strip()
    if dev:
        url += f"?origin_device_id={quote(dev, safe='')}"
    return url
