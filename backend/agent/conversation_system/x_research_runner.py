"""One product-level research turn, using the shared Runtime and LLM seam.

No Flops agent identity, local tools, automatic retries, or second delegation.
"""
from __future__ import annotations

import asyncio
import json
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Sequence, cast
from typing_extensions import override

from flops_agent import Runner, RunStatus
from flops_agent.entities import events
from flops_agent.entities.contracts import ProviderStreamChunk, StreamChunk, ToolCallStreamChunk

from agent.llm_system import responses_metadata, x_research, x_research_display
from agent.llm_system.stream_chunks import ResponsesStateFinishChunk
from agent.llm_system.xai_responses import XResearchAuthorization, X_TOOL_NAMES, usage_details
from agent.tools.subagent.x_research_prompt import PROMPT_VERSION, SYSTEM_PROMPT
from agent.crypto_system.sse_crypto import encrypt_sse_frame
from .kernel_chatv2 import KernelChatV2Run
from .message_normalize import (
    _normalize_ref_markers_in_assistant_sync,  # pyright: ignore[reportPrivateUsage]
)


class XResearchRun(KernelChatV2Run):
    """Product stop boundary: do not cancel Runtime's durable startup preparation."""
    research_entered: bool = False


@dataclass(frozen=True)
class ResearchTurn:
    model: str
    request_id: str
    fingerprint: str
    options: dict[str, Any] = field(repr=False)
    serialize: Callable[[Any], str] = field(repr=False)
    release: Callable[[], None] = field(repr=False)


def previous_options(messages: Sequence[dict[str, Any]], *, user_id: str, model: str,
                     k_conv: bytes | None) -> dict[str, Any] | None:
    for message in reversed(messages):
        envelope = cast(dict[str, Any], message.get("metadata") or {}).get("x_research_options")
        if not envelope:
            continue
        native = responses_metadata.unpack_history({**message, "metadata": {"responses_history": envelope}},
                                                    user_id=user_id, model=model, k_conv=k_conv)
        if native is None or not native.items:
            raise ValueError("研究范围无法安全恢复，请重新建立研究会话。")
        return cast(dict[str, Any], native.items[0]["search_options"])
    return None


class XResearchRunner(Runner):
    @override
    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.native_items: list[dict[str, Any]] = []
        self.display: list[dict[str, Any]] = []
        self.research_usage: dict[str, Any] = usage_details({})
        self.search_performed = False
        self.upstream_status = "unknown"
        self.reply_saved = False

    @property
    def turn(self) -> ResearchTurn:
        if not isinstance(self.context, ResearchTurn):
            raise ValueError("缺少 X 研究运行配置。")
        return self.context

    def _key(self) -> bytes | None:
        value = (self.keys or {}).get("k_conv")
        key = bytes(value) if isinstance(value, (bytes, bytearray)) else None
        if self.session.meta.get("encrypted") and key is None:
            raise ValueError("加密 X 研究缺少会话密钥，未发送请求。")
        return key

    @override
    async def emit(self, event: Any) -> None:
        if isinstance(event, events.HistoryChanged):
            event = events.ProductEvent("history_revision", {"type": "history_revision", "revision": self.revision,
                "conversation_id": self.session.session_id, "message_count": len(self.messages)})
        wire = event if isinstance(event, str) else self.turn.serialize(event)
        key = self._key()
        if key is not None:
            wire = encrypt_sse_frame(wire, key)
        await super().emit(wire)

    @override
    async def accept_query(self) -> None:
        if isinstance(self.run, XResearchRun):
            self.run.research_entered = True
        key = self._key()
        if self.query is None or not isinstance(self.query.content, str) or not self.query.content.strip():
            raise ValueError("研究问题不能为空。")
        message: dict[str, Any] = {"role": "user", "content": self.query.content,
            "_msg_id": "msg_" + uuid.uuid4().hex, "run_id": self.run.id,
            "metadata": {"timestamp": datetime.now(timezone.utc).isoformat(), "subagent_delegation": True,
                         "x_research_request_id": self.turn.request_id, "x_research_fingerprint": self.turn.fingerprint}}
        message["metadata"]["x_research_options"] = responses_metadata.pack_history(
            message, [{"search_options": self.turn.options, "prompt_version": PROMPT_VERSION}],
            user_id=self.session.owner_id, model=self.turn.model,
            encrypted=bool(self.session.meta.get("encrypted")), k_conv=key)
        self.session.append(message)
        await self.persist()  # Acknowledged inputs survive an upstream failure, without plaintext metadata.

    @override
    async def build_request(self) -> dict[str, Any]:
        key = self._key()
        x_research.require_enabled(self.session.owner_id, self.turn.model)
        messages: list[dict[str, Any]] = [{"role": "system", "content": SYSTEM_PROMPT +
            "\n本次检索 UTC 时间：" + datetime.now(timezone.utc).isoformat() +
            "\n检索范围（UTC 日期起始包含、结束不包含）：" + json.dumps(self.turn.options, ensure_ascii=False)}]
        for original in self.messages:
            if original.get("role") not in ("user", "assistant"):
                continue
            message = {"role": original["role"], "content": original.get("content") or ""}
            if original.get("role") == "assistant":
                native = responses_metadata.unpack_history(original, user_id=self.session.owner_id,
                                                            model=self.turn.model, k_conv=key)
                if native is None and cast(dict[str, Any], original.get("metadata") or {}).get("responses_history"):
                    raise ValueError("Native research history was modified; start a new research")
                if native is not None:
                    message["_responses_history"] = native
            messages.append(message)
        return {"model": self.turn.model, "messages": messages, "stream": True, "flops_backend": "xai",
                "_x_research_authorization": XResearchAuthorization(self.session.owner_id, self.session.session_id, self.turn.model),
                "search_options": dict(self.turn.options)}

    @override
    async def on_chunk(self, chunk: StreamChunk) -> None:
        if isinstance(chunk, ToolCallStreamChunk):
            raise RuntimeError("X 研究不允许执行本地工具。")
        if isinstance(chunk, ProviderStreamChunk):
            value = dict(chunk.data)
            if chunk.event == "research_usage":
                self.research_usage = {k: value.get(k) for k in usage_details({})}
                self.upstream_status = str(value.get("upstream_status") or "unknown")
                if any(isinstance(value.get(k), (int, float)) and cast(float, value[k]) > 0 for k in ("x_search_calls", "x_posts_fetched", "x_users_fetched")):
                    self.search_performed = True
            elif chunk.event in ("hosted_tool", "citations"):
                if (chunk.event == "hosted_tool" and value.get("status") in ("completed", "done")
                        and (value.get("type") == "x_search_call" or value.get("name") in X_TOOL_NAMES)):
                    self.search_performed = True
                display = x_research_display.safe_event({"event": chunk.event, **value, "provider": "xai"})
                self.display = x_research_display.merge_display([*self.display, display])
                # The existing encrypted display projection owns persistence; no raw opaque state in SSE.
                await self.emit(events.ProductEvent("provider_activity", {**display,
                    "provider_type": display.get("type"), "type": "provider_activity"}))
            return
        if isinstance(chunk, ResponsesStateFinishChunk):
            self.native_items = list(chunk.output_items)
        await super().on_chunk(chunk)

    @override
    async def build_reply(self) -> dict[str, Any]:
        text = self.assistant_text or "本次研究没有返回可展示的结论。"
        if not self.search_performed:
            text = "未执行可确认的 X 检索；以下内容不能视为最新搜索结果。\n\n" + text
        if self.upstream_status == "incomplete":
            text = "上游返回未完成状态，以下为阶段性结果。\n\n" + text
        # 落库与 responses_metadata.pack_history 计算指纹前统一做零 I/O 规范化：
        # 防止第三方网页/推文 Prompt Injection 诱使 Grok 输出伪造 <flops_ref display="card">...</flops_ref> 并作为可信历史渲染。
        if "<flops_ref" in text or "[[ref:" in text:
            text = _normalize_ref_markers_in_assistant_sync(text)
        message: dict[str, Any] = {"role": "assistant", "content": text, "run_id": self.run.id,
            "_msg_id": "msg_" + uuid.uuid4().hex,
            "metadata": {"timestamp": datetime.now(timezone.utc).isoformat(), "reasoning_kind": "summary",
                         "x_research_usage": dict(self.research_usage), "search_performed": self.search_performed,
                         "x_research_upstream_status": self.upstream_status}}
        if self.reasoning_text:
            message["reasoning_content"] = self.reasoning_text
        metadata = message["metadata"]
        encrypted = bool(self.session.meta.get("encrypted"))
        key = self._key()
        if self.native_items:
            metadata["responses_history"] = responses_metadata.pack_history(
                message, self.native_items, user_id=self.session.owner_id, model=self.turn.model,
                encrypted=encrypted, k_conv=key)
        responses_metadata.store_display(metadata, self.display, encrypted=encrypted, k_conv=key)
        self.reply_saved = True
        return message

    @override
    async def should_continue(self) -> bool:
        return False  # xAI owns the server tool loop; never automatically replay a paid request.

    @override
    async def persist(self) -> None:
        self._key()
        # Fail closed instead of the framework's best-effort default for this paid specialist.
        await self.runtime.persist_session_delta(self.session, keys=self.keys)

    @override
    def describe_error(self, exc: BaseException) -> str:
        return "Grok X 研究未完成。请检查供应商配置及任务状态；上游最终费用可能尚未确认，不会自动重投。"

    @override
    async def finalize(self, status: RunStatus) -> None:
        if not self.reply_saved:
            if self.stream_acc is not None:
                self.assistant_text = self.stream_acc.text
                self.reasoning_text = self.stream_acc.reasoning
            self.assistant_text = (self.assistant_text + "\n\n研究已中断或失败；上游最终费用以 xAI 记录为准。").strip()
            self.session.append(await self.build_reply())
        await self.persist()
        self.session.meta["x_research_execution_status"] = (
            "stopped" if status is RunStatus.STOPPED else "failed" if status is not RunStatus.DONE
            else "incomplete" if self.upstream_status == "incomplete" else "done")
        self.session.meta["x_research_last_usage"] = dict(self.research_usage)
        self.session.meta["x_research_search_performed"] = self.search_performed
        self.session.meta["x_research_last_run_id"] = self.run.id
        database = self.runtime.database
        if database is None:
            raise RuntimeError("Research requires persistent storage")
        await asyncio.to_thread(database.patch_meta, self.session.session_id,
            {k: self.session.meta[k] for k in ("x_research_execution_status", "x_research_last_usage",
                                              "x_research_search_performed", "x_research_last_run_id")},
            owner_id=self.session.owner_id, keys=self.keys)

    @override
    async def on_run_end(self, status: RunStatus) -> None:
        # Explicit cancellation still clears active markers and reaches the same notification hook.
        try:
            await self.runtime.settle_session_markers_async(self.session, self.run.id, None)
        finally:
            await asyncio.to_thread(self.turn.release)
