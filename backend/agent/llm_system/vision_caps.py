"""模型视觉/思考能力表（Redis HASH，market_id 键）。原 server.py 视觉能力簇，
读写同迁（读侧 get_model_vision_capabilities 供 LLM-wire 剥图判定，写侧
persist_vision_capability 供 admin 视觉测试）—— 读写必须同模块，拆开会重演
"read 路径漏审计"事故。redis 经 app_state 活取（startup 后可用；缺时按无记录）。
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Optional, Tuple, cast

from infra import redis_clients
from agent.llm_system.model_identity import market_id_of

FLOPS_MODEL_IMAGE_UNDERSTANDING_HASH = "flops:model_image_understanding"

def _redis_str(v: Any) -> str:
    if v is None:
        return ""
    if isinstance(v, bytes):
        return v.decode("utf-8", errors="replace")
    return str(v)

VISION_CAP_BRANCHES: Tuple[str, ...] = (
    "image_understanding",
    "text_reading",
    "thinking",
    "thinking_adaptive",
    "thinking_disabled",
    "basic_text",
)
VISION_CAP_RESPONSE_KEY = {
    "image_understanding": "model_image_understanding",
    "text_reading": "model_text_reading",
    "thinking": "model_thinking",
    "thinking_adaptive": "model_thinking_adaptive",
    "thinking_disabled": "model_thinking_disabled",
    "basic_text": "model_basic_text",
}
VISION_CAP_SUPPORTS_KEY = {
    "image_understanding": "supports_image_understanding",
    "text_reading": "supports_text_reading",
    "thinking": "supports_thinking",
    "thinking_adaptive": "supports_thinking_adaptive",
    "thinking_disabled": "supports_thinking_disabled",
    "basic_text": "supports_basic_text",
}

# 官方明确声明支持图片输入的多模态模型（market_id）。
# 在管理端尚未跑过 image_understanding 实测（Redis 无该分支记录）时，读侧仅对
# image_understanding 按声明默认为支持，避免纯 BYOK 模型因未预置 Redis 记录被 wire_prep 误剥图；
# text_reading（图中文字认读/OCR）保持未测态，互不联动——仅测 OCR 失败不会误关看图，
# 一旦 image_understanding 实测落库（含 supports=False），实测结论一律覆盖默认。
DECLARED_VISION_MARKET_IDS = frozenset({
    "openai/gpt-6.3-astra",
    "openai/gpt-6.2-sol",
    "openai/gpt-6.1-terra",
    "openai/gpt-6-luna",
    "gemini/gemini-4-carbon",
    "gemini/gemini-4-neon",
    "gemini/gemini-4-hydrogen",
    "gemini/gemini-3.8-flash",
    "gemini/gemini-3.5-flash-lite",
    "anthropic/claude-opus-5-5",
    "anthropic/claude-sonnet-5-5",
    "anthropic/claude-haiku-5-5",
    "anthropic/claude-opus-4-8",
    "anthropic/claude-sonnet-4-6",
    "anthropic/claude-haiku-4-5",
})


def _safe_reasoning_evidence(raw: Dict[str, Any]) -> Dict[str, Any]:
    counts: Dict[str, Any] = {}
    for key in ("reasoning_summary_chars", "encrypted_content_chars"):
        value = raw.get(key)
        counts[key] = value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else 0
    counts["sources"] = [source for source in ("reasoning_summary", "encrypted_content") if counts[source + "_chars"] > 0]
    return counts


def normalize_vision_caps_stored(d: Dict[str, Any], model_id: str = "") -> Dict[str, Any]:
    """统一为 { image_understanding: {...}, text_reading: {...}, thinking: {...} }（supports / updated_at / last_run_id）。"""
    # 类型标注是契约；本函数在 __all__ 中导出为公开 API，防调用方误传非 dict（如未校验的 Redis 解析结果）
    if not isinstance(d, dict):  # pyright: ignore[reportUnnecessaryIsInstance]
        d = {}
    has_nested = all(isinstance(d.get(br), dict) for br in ("image_understanding", "text_reading"))
    out: Dict[str, Any]
    if has_nested:
        out = dict(d)
    else:
        # 旧版扁平：仅图片理解
        legacy_ok = bool(d.get("supports_image_understanding"))
        out = {
            "image_understanding": {
                "supports": legacy_ok,
                "updated_at": d.get("updated_at"),
                "last_run_id": d.get("last_vision_test_run_id") or d.get("last_run_id"),
            },
            "text_reading": {"supports": False, "updated_at": None, "last_run_id": None},
        }
    for br in VISION_CAP_BRANCHES:
        sub_raw = out.get(br)
        sub = cast(Dict[str, Any], sub_raw) if isinstance(sub_raw, dict) else {}
        out[br] = {
            "supports": bool(sub.get("supports")),
            "updated_at": sub.get("updated_at"),
            "last_run_id": sub.get("last_run_id"),
        }
        if br == "thinking" and isinstance(sub.get("evidence"), dict):
            out[br]["evidence"] = _safe_reasoning_evidence(sub["evidence"])
    mid = market_id_of(model_id)
    if mid in DECLARED_VISION_MARKET_IDS:
        iu_entry = cast(Dict[str, Any], out["image_understanding"])
        if not iu_entry.get("last_run_id") and iu_entry.get("updated_at") is None:
            iu_entry["supports"] = True
    if mid.startswith(("siwc/", "codex/", "openai/", "gemini/gemini-4", "gemini/gemini-3")):
        # SIWC, Codex, OpenAI direct, and Gemini 3/4 declare fixed thinking levels only, no adaptive toggle.
        # Synthesize unsupported on read, without rewriting old test records.
        out["thinking_adaptive"] = {
            "supports": False, "updated_at": None, "last_run_id": None, "unsupported": True,
        }
    return out


def _empty_vision_caps(mid: str) -> Dict[str, Any]:
    empty = {
        br: {"supports": False, "updated_at": None, "last_run_id": None}
        for br in VISION_CAP_BRANCHES
    }
    return normalize_vision_caps_stored(empty, mid)


def _decode_vision_caps_raw(raw: Any, mid: str) -> Dict[str, Any]:
    if not raw:
        return _empty_vision_caps(mid)
    try:
        d = json.loads(_redis_str(raw))
        if not isinstance(d, dict):
            return _empty_vision_caps(mid)
        return normalize_vision_caps_stored(cast(Dict[str, Any], d), mid)
    except Exception:
        return _empty_vision_caps(mid)


def get_model_vision_capabilities(model_id: str) -> Dict[str, Any]:
    """返回归一化 capabilities（无 Redis 记录则各分支均为不支持）。"""
    # 能力表以 **market_id** 为键（owner 无关：视觉是 market 模型固有属性，跟谁付钱的 key 无关）。
    # 运行时传进来的多是 owner 命名空间全 id（如 flops_official:dashscope/qwen3.6-plus），
    # 须先剥 owner 再查，否则精确 hget miss → 误判非视觉 → 剥图。与管理端 catalog / 设置页显示同口径。
    mid = market_id_of((model_id or "").strip())
    redis_client_user = redis_clients.redis_client_user
    if not redis_client_user or not mid:
        return _empty_vision_caps(mid)
    raw = redis_client_user.hget(FLOPS_MODEL_IMAGE_UNDERSTANDING_HASH, mid)
    return _decode_vision_caps_raw(raw, mid)


def get_model_vision_capabilities_batch(model_ids: Iterable[str]) -> Dict[str, Dict[str, Any]]:
    """批量读取多个模型的归一化视觉/思考能力（按去重后的 market_id 单次 HMGET）。"""
    unique_mids: List[str] = []
    seen: set[str] = set()
    has_empty = False
    for raw_id in model_ids:
        mid = market_id_of((raw_id or "").strip())
        if not mid:
            has_empty = True
            continue
        if mid not in seen:
            seen.add(mid)
            unique_mids.append(mid)
    out: Dict[str, Dict[str, Any]] = {}
    if has_empty:
        out[""] = _empty_vision_caps("")
    if not unique_mids:
        return out
    redis_client_user = redis_clients.redis_client_user
    if not redis_client_user:
        for mid in unique_mids:
            out[mid] = _empty_vision_caps(mid)
        return out
    if hasattr(redis_client_user, "hmget"):
        raws = redis_client_user.hmget(FLOPS_MODEL_IMAGE_UNDERSTANDING_HASH, unique_mids)
        if isinstance(raws, (list, tuple)) and len(raws) == len(unique_mids):
            for mid, raw in zip(unique_mids, raws):
                out[mid] = _decode_vision_caps_raw(raw, mid)
            return out
    for mid in unique_mids:
        raw = redis_client_user.hget(FLOPS_MODEL_IMAGE_UNDERSTANDING_HASH, mid)
        out[mid] = _decode_vision_caps_raw(raw, mid)
    return out


def persist_vision_capability(
    model_id: str,
    branch: str,
    supports: bool,
    *,
    vision_test_run_id: Optional[str] = None,
    evidence: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """更新 Redis 中一分支；返回供 API 拼入 model_image_understanding / model_text_reading / model_thinking 的扁平字段。"""
    mid = market_id_of((model_id or "").strip())  # 与 _get_model_vision_capabilities 同口径，按 market_id 落库
    if branch not in VISION_CAP_BRANCHES:
        branch = "image_understanding"
    base = get_model_vision_capabilities(mid)
    now = datetime.now(timezone.utc).isoformat()
    base[branch] = {
        "supports": bool(supports),
        "updated_at": now,
        "last_run_id": vision_test_run_id or None,
    }
    if branch == "thinking" and evidence is not None:
        base[branch]["evidence"] = _safe_reasoning_evidence(evidence)
    # 落库前剥除未实测 image_understanding 的声明态合成默认值，保证 Redis 只存真实实测结果。
    to_store: Dict[str, Any] = {}
    for br in VISION_CAP_BRANCHES:
        entry = dict(base[br])
        if (
            br != branch
            and br == "image_understanding"
            and not entry.get("last_run_id")
            and entry.get("updated_at") is None
        ):
            entry["supports"] = False
        to_store[br] = entry
    redis_client_user = redis_clients.redis_client_user
    if redis_client_user and mid:
        redis_client_user.hset(
            FLOPS_MODEL_IMAGE_UNDERSTANDING_HASH,
            mid,
            json.dumps(to_store, ensure_ascii=False),
        )
    return {
        VISION_CAP_SUPPORTS_KEY[branch]: bool(supports),
        "updated_at": now,
        "last_vision_test_run_id": vision_test_run_id or "",
        **({"evidence": base[branch]["evidence"]} if "evidence" in base[branch] else {}),
    }


__all__ = [
    "DECLARED_VISION_MARKET_IDS",
    "FLOPS_MODEL_IMAGE_UNDERSTANDING_HASH",
    "VISION_CAP_BRANCHES", "VISION_CAP_RESPONSE_KEY", "VISION_CAP_SUPPORTS_KEY",
    "get_model_vision_capabilities", "get_model_vision_capabilities_batch", "normalize_vision_caps_stored", "persist_vision_capability",
]
