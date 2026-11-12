"""Make backend packages importable; root conftest owns database isolation."""
import os
import sys

_BACKEND = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
# Match server.py: test the pinned framework, not a separately installed editable checkout.
_FRAMEWORK_SRC = os.path.join(_BACKEND, "flops_agent", "src")
if _FRAMEWORK_SRC not in sys.path:
    sys.path.insert(0, _FRAMEWORK_SRC)
if _BACKEND not in sys.path:
    sys.path.insert(0, _BACKEND)


# ── 四型 StreamChunk 构造 helper（全套测试共用） ──────────────────────────────
#
# LLM seam 的契约是四型 ``StreamChunk``（正文 / 思考 / 工具分片 / 终止帧），假 LLM
# 直接造这四种即可，没有供应商 wire 格式要模仿。要造**供应商鸭子 chunk** 再经产品
# 适配层转换的，见 ``agent.llm_system.stream_chunks.openai_chunk_to_stream_chunks``
# （那是给"验证转换本身"的测试用的，普通假 LLM 不要走那条路）。

import json as _json
from typing import Any, Optional, Union

from flops_agent import (
    FinishStreamChunk,
    ReasoningStreamChunk,
    TextStreamChunk,
    ToolCallStreamChunk,
)


def text_chunk(text: str) -> TextStreamChunk:
    """一段正文增量。"""
    return TextStreamChunk(text)


def reasoning_chunk(text: str) -> ReasoningStreamChunk:
    """一段思考增量。"""
    return ReasoningStreamChunk(text)


def tool_chunk(
    name: Optional[str] = None,
    args: Union[str, dict, None] = "{}",
    *,
    index: int = 0,
    cid: Optional[str] = "c1",
) -> ToolCallStreamChunk:
    """一条工具调用分片；``args`` 可以是 JSON 字符串或 dict（dict 自动编码）。

    供应商可以把一次调用拆成多片（name 先到、arguments 分段跟上）；脚本化的回合
    通常没必要，name 与 arguments 同片是合法形态。``index`` 区分并行调用。
    """
    return ToolCallStreamChunk(
        index=index,
        id=cid,
        name=name,
        arguments_delta=args if isinstance(args, str) else _json.dumps(args),
    )


def finish_chunk(reason: Optional[str] = None, usage: Optional[Any] = None) -> FinishStreamChunk:
    """终止帧：带 ``finish_reason`` 与完整 usage。"""
    return FinishStreamChunk(reason=reason, usage=usage)
