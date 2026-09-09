"""自带电池的起步 LLM 客户端 —— 给个 DeepSeek key 就能跑。

框架只要求 :class:`LLMStreamClient`（``async acompletion(**request) -> 异步可迭代流``）；
本模块给一个开箱即用的实现，省得每个采用者为「跑个 demo」先手搓一个假 client。
任何 OpenAI 兼容端点都行（DeepSeek / OpenAI / 本地 vllm / OpenRouter …），换
``base_url`` + ``model`` 即可。

依赖 ``httpx``（可选组）：``pip install "flops-agent[providers]"``。真实生产往往用
litellm 之类做多供应商路由 + 更细的坑修补，那时自己实现 LLMStreamClient 即可 ——
本类是「最短可用路径」，不是「唯一正确路径」——名字里的 Sample 就是这个意思。
"""
from __future__ import annotations

import json
from types import SimpleNamespace as _NS
from typing import Any, AsyncIterator, Dict, List, cast

try:
    import httpx
except ImportError:  # pragma: no cover
    httpx = None  # type: ignore


def _as_dict(x: Any) -> Dict[str, Any]:
    """宽松取 dict：DeepSeek/OpenAI 流式 JSON 里某个字段缺失时按空表处理。"""
    return cast(Dict[str, Any], x) if isinstance(x, dict) else {}


def _chunk_from_json(obj: Dict[str, Any]) -> Any:
    """OpenAI 流式 chunk（JSON）→ 框架累积器认得的嵌套对象。

    累积器/on_chunk 只用 getattr 读 ``choices[0].delta.{content,reasoning_content,
    tool_calls}`` / ``choices[0].finish_reason`` / ``usage``，所以拼成 SimpleNamespace
    即可（DeepSeek 的 ``reasoning_content`` 也一并透传）。
    """
    choices: List[Any] = []
    for ch in cast(List[Dict[str, Any]], obj.get("choices") or []):
        d = _as_dict(ch.get("delta"))
        tcs = None
        if d.get("tool_calls"):
            tcs = [
                _NS(
                    index=tc.get("index", 0),
                    id=tc.get("id"),
                    type=tc.get("type", "function"),
                    function=_NS(
                        name=_as_dict(tc.get("function")).get("name"),
                        arguments=_as_dict(tc.get("function")).get("arguments"),
                    ),
                )
                for tc in cast(List[Dict[str, Any]], d["tool_calls"])
            ]
        choices.append(_NS(
            index=ch.get("index", 0),
            finish_reason=ch.get("finish_reason"),
            delta=_NS(
                content=d.get("content"),
                reasoning_content=d.get("reasoning_content"),
                tool_calls=tcs,
            ),
        ))
    return _NS(choices=choices, usage=obj.get("usage"))


class SampleDeepseekClient:
    """起步用的流式 LLM 客户端。默认对接 DeepSeek，底子是 OpenAI 协议，
    换 ``base_url`` + ``model`` 即对接任意兼容端点（OpenAI / 本地 vllm / OpenRouter…）。

        deepseek = SampleDeepseekClient(api_key="sk-...")
        runtime = Runtime(llm=deepseek, database=...)

    Args:
        api_key: 供应商 key（DeepSeek 就是 DeepSeek 的 key）。
        model: 默认模型；请求里带了 ``model`` 则以请求为准。
        base_url: OpenAI 兼容端点，默认 DeepSeek。
        timeout: 单次请求超时（秒）。
    """

    def __init__(
        self,
        api_key: str,
        *,
        model: str = "deepseek-chat",
        base_url: str = "https://api.deepseek.com",
        timeout: float = 120.0,
    ):
        if httpx is None:
            raise RuntimeError(
                "SampleDeepseekClient 需要 httpx：pip install \"flops-agent[providers]\""
            )
        self.api_key = api_key
        self.model = model
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout

    async def acompletion(self, **request: Any) -> AsyncIterator[Any]:
        """发起一次流式 completion，返回异步可迭代的 chunk 流。

        ``CancelledError`` 原样上抛（取消收尾由调用方 orchestration 负责）——
        httpx 的流在 aiter 被取消时自然断开连接。
        """
        body: Dict[str, Any] = {k: v for k, v in request.items() if v is not None}
        body.setdefault("model", self.model)
        body["stream"] = True
        # 让 usage 随最后一帧回来（框架 on_chunk 读 chunk.usage 记账）
        body.setdefault("stream_options", {"include_usage": True})
        headers = {"Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json"}
        url = f"{self.base_url}/chat/completions"

        async def _gen() -> AsyncIterator[Any]:
            assert httpx is not None  # __init__ 已保证；此处只为类型检查器
            async with httpx.AsyncClient(timeout=self.timeout) as client:
                async with client.stream("POST", url, headers=headers, json=body) as resp:
                    resp.raise_for_status()
                    async for line in resp.aiter_lines():
                        if not line.startswith("data:"):
                            continue
                        payload = line[len("data:"):].strip()
                        if payload == "[DONE]":
                            return
                        try:
                            obj = json.loads(payload)
                        except json.JSONDecodeError:
                            continue
                        yield _chunk_from_json(obj)

        return _gen()


__all__ = ["SampleDeepseekClient"]
