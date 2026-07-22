"""每请求解包加密密钥 —— 「这一轮能不能读写这场对话」。

零知识加密下**服务端不持有密钥**：K_conv（每对话）与 K_agent（每 agent）都由客户端
用传输公钥包好随请求带上来，服务端当场解包、放进 contextvar，供本请求生命周期内的
读写使用，请求结束即还原。

两把钥匙形状相同、用途不同
--------------------------

- **K_conv** —— 这场对话的消息密钥；
- **K_agent** —— 这个 agent 的长期密钥（人设、记忆），多场对话共用同一把。

流程也相同：判断对象是否加密 → 已有现成的就复用 → 否则要求 body 带 wire、解包、
校验长度、放进 contextvar。所以本模块只写一遍。

判断不出加密状态时必须拒绝
--------------------------

原实现是这样的：

    try:
        meta = redis.get(key)
        encrypted = bool(meta.get("encrypted"))
    except Exception:
        pass                        # ← encrypted 保持 False

读失败、meta 损坏、JSON 解析不了 —— 任何一种都让一场**加密对话被当成未加密**处理，
于是不要求 K_conv，这一轮的消息以明文写进去。而这段代码的注释写的正是「挡住明文写进
加密 conv」，方向恰好反了。

判断不出来就拒绝：用户重试一次即可，明文落进加密对话则是不可逆的泄漏 —— 密文与明文
混在同一场对话里，之后既解不出统一视图，也说不清哪些内容曾以明文存在过。
"""
from __future__ import annotations

import base64
import json
from typing import Any, Callable, Optional, Tuple


class KeyUnwrapError(Exception):
    """密钥解包失败。调用方把它翻成 400。"""


class CryptoStateUnknown(Exception):
    """判断不出对象是否加密。调用方把它翻成 503 —— 是服务端此刻答不了，不是请求错。"""


def conversation_crypto_state(raw_meta: Any) -> Tuple[bool, Optional[str]]:
    """从对话根 meta 读出 ``(是否加密, 绑定的 agent_id)``。

    读不出来就抛 :class:`CryptoStateUnknown`，**不返回「未加密」** —— 见模块头。
    ``raw_meta`` 为空是一种合法状态（新对话），当作未加密。
    """
    if raw_meta is None or raw_meta == "":
        return False, None
    try:
        meta = json.loads(raw_meta)
    except Exception as e:
        raise CryptoStateUnknown(f"对话 meta 解析失败，无法确认是否加密: {e}") from e
    if not isinstance(meta, dict):
        raise CryptoStateUnknown(f"对话 meta 不是对象（{type(meta).__name__}），无法确认是否加密")
    return (
        bool(meta.get("encrypted")),
        str(meta.get("bound_agent_id") or "").strip() or None,
    )


def agent_is_encrypted(raw_record: Any) -> bool:
    """bound agent 是否加密。读不出来同样抛 :class:`CryptoStateUnknown`。

    与对话不同的是：agent record 不存在时**不加密**是确定的结论（没有这个 agent 就没有
    要保护的东西），而不是「不知道」。
    """
    if raw_record is None or raw_record == "":
        return False
    try:
        record = json.loads(raw_record)
    except Exception as e:
        raise CryptoStateUnknown(f"agent record 解析失败，无法确认是否加密: {e}") from e
    if not isinstance(record, dict):
        raise CryptoStateUnknown("agent record 不是对象，无法确认是否加密")
    return bool(record.get("encrypted"))


KEY_LENGTH = 32
"""AES-256 —— 长度不对说明解包出来的不是钥匙，绝不能拿去当钥匙用。"""


def unwrap_key(
    wire_b64: Any,
    *,
    label: str,
    decrypt: Callable[[bytes], bytes],
) -> bytes:
    """把客户端带来的 wire 解成密钥。任何一步不对都抛 :class:`KeyUnwrapError`。

    ``label`` 只用于错误信息（``K_conv`` / ``K_agent``）—— 两把钥匙的失败要能分辨，
    否则客户端不知道该补哪个字段。
    """
    text = wire_b64.strip() if isinstance(wire_b64, str) else ""
    if not text:
        raise KeyUnwrapError(f"encrypted target requires {label.lower()}_wire in chat_v2 body")
    try:
        raw = decrypt(base64.b64decode(text))
    except Exception as e:
        raise KeyUnwrapError(f"{label} decrypt failed: {e}") from e
    if len(raw) != KEY_LENGTH:
        raise KeyUnwrapError(f"{label} must be {KEY_LENGTH} bytes (got {len(raw)})")
    return raw


def resolve_key(
    *,
    label: str,
    wire_b64: Any,
    existing: Optional[bytes],
    decrypt: Callable[[bytes], bytes],
) -> bytes:
    """拿到本请求要用的密钥：优先用现成的，否则从 wire 解包。

    ``existing`` 来自进程重启后的恢复路径（上一进程把密钥暂存进 kernel keystash，
    恢复流程取出后放进 contextvar）。那条路径是服务端自调用，**body 里没有 wire**，
    所以必须允许这种复用 —— 否则每次热加载都会让加密对话的续跑全部失败。
    """
    if existing is not None:
        return existing
    return unwrap_key(wire_b64, label=label, decrypt=decrypt)


__all__ = [
    "KeyUnwrapError",
    "CryptoStateUnknown",
    "KEY_LENGTH",
    "conversation_crypto_state",
    "agent_is_encrypted",
    "unwrap_key",
    "resolve_key",
]
