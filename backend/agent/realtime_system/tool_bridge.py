"""Product-layer tool visibility, validation, and non-cancellable background
execution bridge for live :class:`RealtimeSessionBridge` calls.

Security & lifecycle guarantees
-------------------------------
1. Visible tools are computed via the exact product visibility pipeline
   (``agent.tools.chat_toolset.build_available_tools_for_chat``) — NEVER grants
   unopened packages or extra permissions; optional ``tool_allowlist`` can only
   narrow the visible set.
2. Every model-supplied tool call runs through:
   - JSON object validation (malformed/non-object arguments rejected),
   - ``strip_internal_tool_args`` (``__``-prefixed keys such as
     ``__double_check_approved`` are ALWAYS stripped so models cannot self-approve),
   - strict allowlist + reserved-tool denial (``reply_recommendations``,
     ``ask_user_question``),
   - non-bypassing sensitive-action gate: if the tool returns
     ``requires_double_check=True`` / interactive approval required, we NEVER
     auto-approve or re-execute with ``__double_check_approved=True``.
3. Each live tool runs in an independent background ``asyncio.Task`` inside an
   isolated ``contextvars.copy_context()`` carrying ``K_conv`` / ``K_agent`` for
   the duration of execution only.
4. Speech barge-in / ``bridge.interrupt()`` NEVER cancels running background
   tool tasks, and call hangup NEVER force-cancels external background tasks —
   ``RealtimeSessionBridge.end_call()`` records honest ``status="unknown"``,
   ``ok=None``, ``cancelled=False``, ``retry_safe=False`` instead of lying.
5. Mid-flight wire delivery failures NEVER blindly retry tool execution or
   result submission; they surface explicit uncertain-delivery diagnostics.
"""
from __future__ import annotations

import asyncio
import contextvars
import json
import logging
from collections.abc import Awaitable, Callable, Mapping, Sequence
from types import SimpleNamespace
from typing import Any, Dict, List, Optional, Set, Tuple, cast

from flops_agent.realtime import (
    RealtimeSessionBridge,
    RealtimeSessionClosedError,
    RealtimeToolCallRequested,
    RealtimeToolDefinition,
    ToolResultDeliveryAmbiguousError,
)

from flops_agent.tools import DEFAULT_REGISTRY
from agent.crypto_system.crypto_context import (
    clear_active_kagent,
    clear_active_kconv,
    set_active_kagent,
    set_active_kconv,
)
from agent.tools.chat_toolset import build_available_tools_for_chat
from agent.tools.internal_args import strip_internal_tool_args
from agent.tools.registry import ToolContext

logger = logging.getLogger(__name__)

# Tools that are reserved for turn-based chat_v2 HTTP suspend/resume, dynamic
# package mutation (unsupported against a static realtime session tool snapshot),
# or internal UI recommendations, and must not be exposed/executed during voice calls.
REALTIME_DENIED_TOOLS: frozenset[str] = frozenset({
    "reply_recommendations",
    "ask_user_question",
    "open_tool_packages",
    "close_tool_packages",
    "request_conversation_access",
    "subagent_find_sessions",
})

MAX_CONCURRENT_REALTIME_TOOLS = 16

ToolDeliveryUncertainCallback = Callable[[str, str, BaseException], Awaitable[None]]


def _extract_tool_domains(meta: Optional[Mapping[str, Any]]) -> Tuple[List[str], List[str], List[str]]:
    """Extract ``(opened_packages, skill_overlay, full_domains)`` from conversation meta."""
    opened: List[str] = []
    overlay: List[str] = []
    if meta is not None:
        raw_opened = meta.get("opened_tool_packages")
        if isinstance(raw_opened, list):
            for item in cast(List[Any], raw_opened):
                if isinstance(item, str) and item.strip():
                    opened.append(item.strip())
        raw_overlay = meta.get("skill_tool_package_overlay")
        if isinstance(raw_overlay, list):
            for item in cast(List[Any], raw_overlay):
                if isinstance(item, str) and item.strip():
                    overlay.append(item.strip())
    domains = ["/tools"]
    for pkg in opened + overlay:
        if pkg not in domains:
            domains.append(pkg)
    return opened, overlay, domains


def build_realtime_tool_catalog(
    *,
    meta: Optional[Mapping[str, Any]],
    user_id: str,
    model_id: Optional[str] = None,
    online_executors: Optional[List[Dict[str, Any]]] = None,
    online_resource_nodes: Optional[List[Dict[str, Any]]] = None,
    enable_tools: bool = True,
    tool_allowlist: Optional[Sequence[str]] = None,
    extra_visible_tools: Optional[Sequence[Mapping[str, Any]]] = None,
) -> Tuple[Tuple[RealtimeToolDefinition, ...], List[str], frozenset[str]]:
    """Compute the allowed realtime tool definitions and tool domains for a conversation.

    Returns ``(tool_definitions, tool_domains, allowed_names)``.
    """
    opened, overlay, domains = _extract_tool_domains(meta)
    if not enable_tools:
        return (), domains, frozenset()

    if extra_visible_tools is not None:
        raw_tools: Sequence[Mapping[str, Any]] = extra_visible_tools
    else:
        raw_tools = build_available_tools_for_chat(
            opened,
            online_executors or [],
            overlay,
            user_id=user_id,
            model_id=model_id,
            online_resource_nodes=online_resource_nodes,
        )

    allow_set: Optional[Set[str]] = (
        {s.strip() for s in tool_allowlist if s.strip()} if tool_allowlist is not None else None
    )

    defs: List[RealtimeToolDefinition] = []
    allowed_names: Set[str] = set()
    for t in raw_tools:
        fn_raw = t.get("function")
        if not isinstance(fn_raw, Mapping):
            continue
        fn = cast(Mapping[str, Any], fn_raw)
        name = str(fn.get("name") or "").strip()
        if not name or name in REALTIME_DENIED_TOOLS:
            continue
        if allow_set is not None and name not in allow_set:
            continue
        if name in allowed_names:
            continue
        desc = str(fn.get("description") or "")
        params_raw = fn.get("parameters")
        params: Dict[str, Any] = (
            dict(cast(Dict[str, Any], params_raw))
            if isinstance(params_raw, Mapping)
            else {"type": "object", "properties": {}}
        )
        defs.append(
            RealtimeToolDefinition(
                name=name,
                description=desc,
                parameters=params,
            )
        )
        allowed_names.add(name)

    return tuple(defs), domains, frozenset(allowed_names)


def _make_dispatch_tool_call(call_id: str, name: str, sanitized_args: Dict[str, Any]) -> Any:
    """Build a tool_call object compatible with ``agent.tools.chat_dispatch.execute_tool``."""
    return SimpleNamespace(
        id=call_id,
        type="function",
        function=SimpleNamespace(
            name=name,
            arguments=json.dumps(sanitized_args, ensure_ascii=False),
        ),
    )


def _needs_explicit_confirmation(result: Any) -> Optional[str]:
    """Detect whether a tool result requests interactive double-check / authorization.

    In realtime voice mode we MUST NOT silently self-approve sensitive actions.
    """
    if not isinstance(result, Mapping):
        return None
    d = cast(Mapping[str, Any], result)
    if d.get("requires_double_check"):
        return str(d.get("reason") or d.get("warning") or "sensitive_action_requires_confirmation")
    if d.get("authorization_required") or d.get("pending_user_interaction"):
        return "interactive_authorization_required"
    return None


class RealtimeToolRunner:
    """Executes live realtime tool calls asynchronously without cancelling them on barge-in."""

    def __init__(
        self,
        *,
        bridge: RealtimeSessionBridge,
        executor: Any,
        user_id: str,
        conversation_id: str,
        call_id: str,
        tool_domains: Sequence[str],
        allowed_tool_names: frozenset[str],
        authorization: Optional[str] = None,
        client_ip: Optional[str] = None,
        runtime: Any = None,
        registry: Any = None,
        k_conv: Optional[bytes] = None,
        k_agent: Optional[bytes] = None,
        encrypted: bool = False,
        max_concurrent_tools: int = MAX_CONCURRENT_REALTIME_TOOLS,
        on_delivery_uncertain: Optional[ToolDeliveryUncertainCallback] = None,
    ) -> None:
        self._bridge = bridge
        self._executor = executor
        self._user_id = user_id
        self._conversation_id = conversation_id
        self._call_id = call_id
        self._tool_domains = list(tool_domains)
        self._allowed_tool_names = allowed_tool_names
        self._authorization = authorization
        self._client_ip = client_ip
        self._runtime = runtime
        self._registry = registry or DEFAULT_REGISTRY
        self._k_conv = k_conv
        self._k_agent = k_agent
        self._encrypted = bool(encrypted or k_conv is not None)
        self._max_concurrent_tools = max(1, int(max_concurrent_tools))
        self._semaphore = asyncio.Semaphore(self._max_concurrent_tools)
        self._on_delivery_uncertain = on_delivery_uncertain

        self._tasks: Set[asyncio.Task[None]] = set()
        self._reject_tasks: Set[asyncio.Task[None]] = set()
        self._started_call_ids: Set[str] = set()
        self._detached: bool = False

    @property
    def active_task_count(self) -> int:
        return sum(1 for t in self._tasks if not t.done())

    @property
    def active_tasks(self) -> Tuple[asyncio.Task[None], ...]:
        return tuple(t for t in self._tasks if not t.done())

    def detach_on_call_end(self) -> None:
        """Mark the runner detached when the call ends WITHOUT cancelling real
        external background tool tasks."""
        self._detached = True
        self._k_conv = None
        self._k_agent = None

    def schedule(self, event: RealtimeToolCallRequested) -> Optional[asyncio.Task[None]]:
        """Schedule asynchronous execution for one live ``RealtimeToolCallRequested``.

        Enforces ``self._max_concurrent_tools`` so the model cannot spawn unbounded
        parallel executions; excess calls are rejected cleanly with ``ok=False``
        without invoking ``self._executor`` and without leaving orphan call_ids.
        """
        if self._detached:
            return None
        if event.call_id in self._started_call_ids:
            return None
        self._started_call_ids.add(event.call_id)

        if self.active_task_count >= self._max_concurrent_tools:
            logger.warning(
                "realtime tool concurrency limit reached call=%s tool_call_id=%s tool=%s cap=%d",
                self._call_id,
                event.call_id,
                event.name,
                self._max_concurrent_tools,
            )
            rej_task = asyncio.create_task(
                self._submit_over_cap_rejection(event),
                name=f"rt-tool-cap-{self._call_id}-{event.call_id}",
            )
            self._reject_tasks.add(rej_task)
            rej_task.add_done_callback(self._reject_tasks.discard)
            return None

        k_conv = self._k_conv
        k_agent = self._k_agent
        ctx = contextvars.copy_context()

        def _create_in_ctx() -> asyncio.Task[None]:
            return asyncio.create_task(
                self._run_one(event, k_conv=k_conv, k_agent=k_agent),
                name=f"rt-tool-{self._call_id}-{event.call_id}",
            )

        task = ctx.run(_create_in_ctx)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    async def _submit_over_cap_rejection(self, event: RealtimeToolCallRequested) -> None:
        if self._detached:
            return
        payload = {
            "error": "max_concurrent_tools_exceeded",
            "tool_name": event.name,
            "max_concurrent_tools": self._max_concurrent_tools,
            "message": (
                f"Maximum concurrent realtime tools ({self._max_concurrent_tools}) exceeded; "
                "wait for running tools to finish before calling more."
            ),
        }
        try:
            await self._bridge.submit_tool_result(event.call_id, payload, ok=False)
        except RealtimeSessionClosedError:
            return
        except (ToolResultDeliveryAmbiguousError, Exception) as exc:
            err_detail = type(exc).__name__ if self._encrypted else f"{type(exc).__name__}: {exc}"
            logger.warning(
                "realtime over-cap tool rejection delivery uncertain call=%s tool_call_id=%s tool=%s err=%s",
                self._call_id,
                event.call_id,
                event.name,
                err_detail,
            )
            if self._on_delivery_uncertain is not None:
                try:
                    await self._on_delivery_uncertain(event.call_id, event.name, exc)
                except Exception:
                    pass

    async def _run_one(
        self,
        event: RealtimeToolCallRequested,
        *,
        k_conv: Optional[bytes],
        k_agent: Optional[bytes],
    ) -> None:
        async with self._semaphore:
            kconv_tok = set_active_kconv(k_conv) if k_conv is not None else None
            kagent_tok = set_active_kagent(k_agent) if k_agent is not None else None
            try:
                output, ok = await self._validate_and_execute(event)
            finally:
                if kconv_tok is not None:
                    clear_active_kconv(kconv_tok)
                if kagent_tok is not None:
                    clear_active_kagent(kagent_tok)

        if self._detached:
            # Call already ended while this background tool was still running;
            # end_call() already persisted honest status="unknown", ok=None.
            return

        try:
            await self._bridge.submit_tool_result(
                event.call_id,
                output,
                ok=ok,
            )
        except RealtimeSessionClosedError:
            # Call closed concurrently while tool finished — do not double-write.
            return
        except (ToolResultDeliveryAmbiguousError, Exception) as exc:
            # NEVER blindly retry tool execution or wire submission on uncertain delivery!
            err_detail = type(exc).__name__ if self._encrypted else f"{type(exc).__name__}: {exc}"
            logger.warning(
                "realtime tool result delivery uncertain call=%s tool_call_id=%s tool=%s err=%s",
                self._call_id,
                event.call_id,
                event.name,
                err_detail,
            )
            if self._on_delivery_uncertain is not None:
                try:
                    await self._on_delivery_uncertain(event.call_id, event.name, exc)
                except Exception:
                    pass

    async def _validate_and_execute(
        self,
        event: RealtimeToolCallRequested,
    ) -> Tuple[Any, bool]:
        name = (event.name or "").strip()
        if not name or name in REALTIME_DENIED_TOOLS or name not in self._allowed_tool_names:
            return (
                {
                    "error": "tool_not_allowed",
                    "tool_name": name,
                    "message": f"Tool {name!r} is not allowed in this realtime call",
                },
                False,
            )

        # Parse & strictly validate JSON object arguments
        try:
            parsed_raw: Any = json.loads(event.arguments) if event.arguments else {}
        except ValueError as exc:
            return (
                {
                    "error": "invalid_tool_arguments",
                    "tool_name": name,
                    "message": f"Malformed JSON arguments: {exc}",
                },
                False,
            )
        if not isinstance(parsed_raw, dict):
            return (
                {
                    "error": "invalid_tool_arguments",
                    "tool_name": name,
                    "message": "Tool arguments must be a JSON object",
                },
                False,
            )

        # Strip ALL server-internal '__' keys so the model can NEVER self-approve sensitive actions
        sanitized_args, stripped_keys = strip_internal_tool_args(cast(Dict[str, Any], parsed_raw))
        if stripped_keys:
            logger.warning(
                "realtime stripped internal tool args call=%s tool=%s keys=%s",
                self._call_id,
                name,
                stripped_keys,
            )

        tool_call = _make_dispatch_tool_call(event.call_id, name, sanitized_args)
        ctx = ToolContext(
            user_id=self._user_id,
            conversation_id=self._conversation_id,
            function_name=name,
            tool_domains=list(self._tool_domains),
            client_ip=self._client_ip,
            stream_sink=None,
            authorization=self._authorization,
            request_id=self._call_id,
            registry=self._registry,
            session=None,
            runtime=self._runtime,
            run_id=f"rtcall:{self._call_id}",
            tool_call_id=event.call_id,
            resume_of=None,
        )

        try:
            raw_result = await self._executor.execute(tool_call, ctx)
        except Exception as exc:
            if self._encrypted:
                logger.warning(
                    "realtime tool execution failed call=%s tool=%s err=%s",
                    self._call_id,
                    name,
                    type(exc).__name__,
                )
            else:
                logger.warning(
                    "realtime tool execution failed call=%s tool=%s err=%s: %s",
                    self._call_id,
                    name,
                    type(exc).__name__,
                    exc,
                )
            return (
                {
                    "error": "tool_execution_failed",
                    "tool_name": name,
                    "message": type(exc).__name__ if self._encrypted else (str(exc) or type(exc).__name__),
                },
                False,
            )

        # Unwrap ToolOutcome if executor returned one, else handle raw dict/value
        if hasattr(raw_result, "ok") and hasattr(raw_result, "value"):
            result_val: Any = raw_result.value
            result_ok = bool(raw_result.ok)
        else:
            result_val = raw_result
            if isinstance(raw_result, Mapping):
                rm = cast(Mapping[str, Any], raw_result)
                result_ok = not bool(rm.get("error")) and (rm.get("success") is not False)
            else:
                result_ok = True

        # Never silently auto-approve sensitive / double-check / interactive auth tools!
        confirm_reason = _needs_explicit_confirmation(result_val)
        if confirm_reason is not None:
            return (
                {
                    "error": "confirmation_required",
                    "requires_double_check": True,
                    "tool_name": name,
                    "reason": confirm_reason,
                    "message": (
                        "This tool action requires explicit user confirmation and cannot "
                        "be auto-approved during a realtime voice call."
                    ),
                },
                False,
            )

        return result_val, result_ok


__all__ = [
    "REALTIME_DENIED_TOOLS",
    "RealtimeToolRunner",
    "ToolDeliveryUncertainCallback",
    "build_realtime_tool_catalog",
]
