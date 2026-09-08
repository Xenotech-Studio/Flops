"""临时调试：走真实代码路径调 Kimi Code，dump 流式 chunk 看 reasoning 落在哪个字段。用后即删。"""
import asyncio, json, os
from typing import Any, Dict, List, cast
import redis as _redis
import app_state

# user_provider_keys 走 app_state.redis_client_user（db=7）
app_state.redis_client_user = _redis.Redis(db=7, decode_responses=True)

import litellm
from litellm import CustomStreamWrapper
from llm_system.auxiliary_model import get_litellm_model_and_kwargs
from llm_system.thinking_config import thinking_kwargs_for_model, _detect_thinking_profile  # pyright: ignore[reportPrivateUsage] —— 调试脚本有意探测内部 profile 判定
from common.proxy_config import llm_proxy_env_for_model

MODEL_ID = os.getenv("DBG_MODEL", "steven:kimicode/k3")

lm_model, lm_kw = get_litellm_model_and_kwargs(MODEL_ID)
think_kw = thinking_kwargs_for_model(MODEL_ID)
print("=== setup ===")
print("model_id   :", MODEL_ID)
print("litellm    :", lm_model)
print("api_base   :", lm_kw.get("api_base"))
print("api_key    :", (lm_kw.get("api_key") or "")[:8] + "..." if lm_kw.get("api_key") else "<EMPTY>")
print("headers    :", lm_kw.get("extra_headers"))
print("profile    :", _detect_thinking_profile(MODEL_ID))
print("thinking_kw:", think_kw)
print()


_TOOLS: List[Dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "get_weather",
            "description": "查询某城市的天气",
            "parameters": {
                "type": "object",
                "properties": {"city": {"type": "string", "description": "城市名"}},
                "required": ["city"],
            },
        },
    }
]


async def main() -> None:
    kw: Dict[str, Any] = dict(lm_kw)
    kw.update(think_kw)
    if os.getenv("DBG_TOOLS", "1") == "1":
        kw["tools"] = _TOOLS
        print(">>> tools ATTACHED\n")
    messages: List[Dict[str, Any]] = [{"role": "user", "content": "北京今天天气怎么样？请先想清楚该用哪个工具再回答。"}]
    reasoning_field_hits: Dict[str, int] = {}
    content_len = 0
    raw_first_chunks: List[Any] = []
    server_thinking_emits = 0  # 模拟 server.py 主循环的 thinking_delta 发射计数
    with llm_proxy_env_for_model(MODEL_ID):
        stream = cast(
            CustomStreamWrapper,
            await litellm.acompletion(  # pyright: ignore[reportUnknownMemberType] —— litellm 公开入口签名含 Unknown 泛型
                model=lm_model, messages=messages, stream=True, timeout=60, **kw
            ),
        )
        n = 0
        async for chunk in stream:
            n += 1
            delta: Any = None
            try:
                delta = cast(Any, chunk).choices[0].delta
            except Exception:
                pass
            if n <= 6:
                # dump 原始 chunk 结构
                try:
                    raw_first_chunks.append(cast(Any, chunk).model_dump())
                except Exception:
                    raw_first_chunks.append(str(chunk))
            # ===== 完全照抄 server.py 主循环的抽取逻辑 =====
            if delta:
                for _rattr in ("reasoning_content", "thinking", "reasoning"):
                    _rchunk: Any = getattr(delta, _rattr, None)
                    if isinstance(_rchunk, str) and _rchunk:
                        server_thinking_emits += 1
                        break
            # ===== 照抄结束 =====
            if delta is None:
                continue
            # 探测 reasoning 相关字段（含 model_extra / 未声明字段）
            for attr in ("reasoning_content", "thinking", "reasoning"):
                v: Any = getattr(delta, attr, None)
                if isinstance(v, str) and v:
                    reasoning_field_hits[attr] = reasoning_field_hits.get(attr, 0) + len(v)
            # model_extra 里可能藏着未声明字段
            extra: Any = getattr(delta, "model_extra", None) or {}
            if isinstance(extra, dict):
                for k, v in cast(Dict[Any, Any], extra).items():
                    if isinstance(v, str) and v and k not in ("content", "role"):
                        reasoning_field_hits[f"extra:{k}"] = reasoning_field_hits.get(f"extra:{k}", 0) + len(v)
            c: Any = getattr(delta, "content", None)
            if isinstance(c, str):
                content_len += len(c)
    print("=== first raw chunks ===")
    for i, rc in enumerate(raw_first_chunks):
        print(f"[chunk {i}]", json.dumps(rc, ensure_ascii=False, default=str)[:600])
    print()
    print("=== summary ===")
    print("total chunks     :", n)
    print("content chars    :", content_len)
    print("reasoning hits   :", reasoning_field_hits or "<NONE — no reasoning field populated>")
    print("server-loop thinking_delta emits:", server_thinking_emits)


asyncio.run(main())
