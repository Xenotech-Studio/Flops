"""模型运行时参数表（Redis HASH，market_id 键）——管理端为**单个模型**拍板的推理参数。

与 vision_caps.py 同形：读写同模块（拆开必然重演"读路径漏审计"事故）、redis 经 app_state 活取
（startup 后可用；缺时按无记录）、键一律剥 owner 取 market_id（参数是模型固有属性，跟谁付钱无关）。

存什么、被谁消费：
  - ``num_ctx``       输入窗口（token）。消费点 = conversation_system.compress
                      .model_max_input_tokens_for 的**最高优先级**（Admin > 节点上报 > 人工表 >
                      litellm > 默认）。⚠️ 它只改**服务端的压缩/硬闸阈值**，不会真的把本地模型
                      的窗口开大——本地模型真开窗只有一条路：资源节点起 `ollama serve` 时的
                      环境变量 OLLAMA_CONTEXT_LENGTH（见 FlopsResourceNode/frn_kernel/storage.py）。
                      所以这里**不要**配得比节点实际窗口大，那只会让服务端放心地发到超限。
  - ``temperature``   采样温度。消费点 = resource_node_system.api._sanitize_body_for_ollama_proxy，
                      注入转发给 Ollama 的 body。
  - ``think_default`` 思考默认值（true/false/None=不干预）。同上，翻成 Ollama 的 ``think`` 字段；
                      仅在上游**没**表态（没传 reasoning_effort）时才生效。

为什么 num_ctx 不注入转发 body：Ollama 的 OpenAI 兼容口（/v1/chat/completions）不认 num_ctx，
那是原生 /api/chat 的 options 字段；混进去轻则被忽略、重则触发严格校验报错。
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Optional, cast

from infra import redis_clients
from agent.llm_system.model_identity import market_id_of

FLOPS_MODEL_RUNTIME_PARAMS_HASH = "flops:model_runtime_params"

#: num_ctx 合法区间（token）。下界对齐 compress.small_window_floor()=20_000——配得比它小会让
#: 百分比方案退回绝对兜底（soft 64K / hard 80K），反而**远超**真实窗口，比不配还糟。
NUM_CTX_MIN = 20_480
NUM_CTX_MAX = 2_000_000

TEMPERATURE_MIN = 0.0
TEMPERATURE_MAX = 2.0

RUNTIME_PARAM_KEYS = ("num_ctx", "temperature", "think_default")


def _redis_str(v: Any) -> str:
    if v is None:
        return ""
    if isinstance(v, bytes):
        return v.decode("utf-8", errors="replace")
    return str(v)


def _coerce_num_ctx(raw: Any) -> Optional[int]:
    """None / 空 / 非数 / 非正 → None（= 不配，走下游优先级链）；否则 clamp 到合法区间。"""
    if raw is None or raw == "" or isinstance(raw, bool):
        return None
    try:
        v = int(raw)
    except (TypeError, ValueError):
        return None
    if v <= 0:
        return None
    return max(NUM_CTX_MIN, min(NUM_CTX_MAX, v))


def _coerce_temperature(raw: Any) -> Optional[float]:
    """None / 空 / 非数 → None（= 不注入，用上游给的）；否则 clamp 到 [0, 2]。"""
    if raw is None or raw == "" or isinstance(raw, bool):
        return None
    try:
        v = float(raw)
    except (TypeError, ValueError):
        return None
    return max(TEMPERATURE_MIN, min(TEMPERATURE_MAX, v))


def _coerce_think_default(raw: Any) -> Optional[bool]:
    """三态：True / False / None（不干预）。字符串 "true"/"false" 也认（表单直传）。"""
    if raw is None or raw == "":
        return None
    if isinstance(raw, bool):
        return raw
    s = str(raw).strip().lower()
    if s in ("1", "true", "yes", "on"):
        return True
    if s in ("0", "false", "no", "off"):
        return False
    return None


def normalize_runtime_params(d: Any) -> Dict[str, Any]:
    """把任意来源（Redis / 请求体）的一条记录洗成 {num_ctx, temperature, think_default, updated_at}。
    三个参数**各自独立可为 None**——None 一律表示「没配」，由下游各自的默认接管。"""
    d = cast(Dict[str, Any], d) if isinstance(d, dict) else {}
    return {
        "num_ctx": _coerce_num_ctx(d.get("num_ctx")),
        "temperature": _coerce_temperature(d.get("temperature")),
        "think_default": _coerce_think_default(d.get("think_default")),
        "updated_at": d.get("updated_at") or None,
    }


def _empty() -> Dict[str, Any]:
    return {"num_ctx": None, "temperature": None, "think_default": None, "updated_at": None}


def get_model_runtime_params(model_id: str) -> Dict[str, Any]:
    """该模型的运行时参数（无记录 / Redis 未就绪 → 各项均 None）。model_id 可带 owner。"""
    mid = market_id_of((model_id or "").strip())
    redis_client_user = redis_clients.redis_client_user
    if not redis_client_user or not mid:
        return _empty()
    try:
        raw = redis_client_user.hget(FLOPS_MODEL_RUNTIME_PARAMS_HASH, mid)
    except Exception:
        return _empty()
    if not raw:
        return _empty()
    try:
        return normalize_runtime_params(json.loads(_redis_str(raw)))
    except Exception:
        return _empty()


def get_model_runtime_params_batch(model_ids: Iterable[str]) -> Dict[str, Dict[str, Any]]:
    """批量读取多个模型的归一化运行时参数（按去重后的 market_id 单次 HMGET）。"""
    unique_mids: List[str] = []
    seen: set[str] = set()
    for raw_id in model_ids:
        mid = market_id_of((raw_id or "").strip())
        if mid and mid not in seen:
            seen.add(mid)
            unique_mids.append(mid)
    if not unique_mids:
        return {}
    redis_client_user = redis_clients.redis_client_user
    if not redis_client_user:
        return {mid: _empty() for mid in unique_mids}
    if hasattr(redis_client_user, "hmget"):
        try:
            raws = redis_client_user.hmget(FLOPS_MODEL_RUNTIME_PARAMS_HASH, unique_mids)
        except Exception:
            return {mid: _empty() for mid in unique_mids}
        if isinstance(raws, (list, tuple)) and len(raws) == len(unique_mids):
            out: Dict[str, Dict[str, Any]] = {}
            for mid, raw in zip(unique_mids, raws):
                if not raw:
                    out[mid] = _empty()
                    continue
                try:
                    out[mid] = normalize_runtime_params(json.loads(_redis_str(raw)))
                except Exception:
                    out[mid] = _empty()
            return out
    return {mid: get_model_runtime_params(mid) for mid in unique_mids}


def get_model_num_ctx(model_id: str) -> Optional[int]:
    """便捷读：Admin 配的 num_ctx；没配返回 None。compress.model_max_input_tokens_for 的第一优先级。"""
    return get_model_runtime_params(model_id).get("num_ctx")


def set_model_runtime_params(
    model_id: str,
    *,
    num_ctx: Any = None,
    temperature: Any = None,
    think_default: Any = None,
) -> Dict[str, Any]:
    """整条覆盖写（**不是** patch）：传什么就是什么，没传的项落成 None = 清除该项配置。
    三项全为 None 时删除整条记录（保持 hash 干净，也让"清空表单"= 恢复默认）。"""
    mid = market_id_of((model_id or "").strip())
    if not mid:
        raise ValueError("model_id is required")
    params = normalize_runtime_params(
        {"num_ctx": num_ctx, "temperature": temperature, "think_default": think_default}
    )
    redis_client_user = redis_clients.redis_client_user
    all_empty = all(params.get(k) is None for k in RUNTIME_PARAM_KEYS)
    if redis_client_user:
        if all_empty:
            try:
                redis_client_user.hdel(FLOPS_MODEL_RUNTIME_PARAMS_HASH, mid)
            except Exception:
                pass
            return _empty()
        params["updated_at"] = datetime.now(timezone.utc).isoformat()
        redis_client_user.hset(
            FLOPS_MODEL_RUNTIME_PARAMS_HASH, mid, json.dumps(params, ensure_ascii=False)
        )
    return params


def list_model_runtime_params() -> Dict[str, Dict[str, Any]]:
    """全表：market_id → 归一化参数。Redis 未就绪 / 空表返回 {}。"""
    redis_client_user = redis_clients.redis_client_user
    if not redis_client_user:
        return {}
    try:
        raw = redis_client_user.hgetall(FLOPS_MODEL_RUNTIME_PARAMS_HASH)
    except Exception:
        return {}
    out: Dict[str, Dict[str, Any]] = {}
    for k, v in cast(Dict[Any, Any], raw or {}).items():
        mid = _redis_str(k)
        if not mid:
            continue
        try:
            out[mid] = normalize_runtime_params(json.loads(_redis_str(v)))
        except Exception:
            out[mid] = _empty()
    return out


__all__ = [
    "FLOPS_MODEL_RUNTIME_PARAMS_HASH",
    "NUM_CTX_MAX",
    "NUM_CTX_MIN",
    "RUNTIME_PARAM_KEYS",
    "TEMPERATURE_MAX",
    "TEMPERATURE_MIN",
    "get_model_num_ctx",
    "get_model_runtime_params",
    "get_model_runtime_params_batch",
    "list_model_runtime_params",
    "normalize_runtime_params",
    "set_model_runtime_params",
]
