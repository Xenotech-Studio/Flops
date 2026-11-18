"""LLM 调用异常的诊断与归类。

原先是 chat_stream 里 110 行的 except 块，三件事糅在一起：抽取供应商诊断字段、
把异常文本归类成用户可读文案、发事件+推送。这里把前两件拆成纯函数 —— 只吃异常
对象/字符串、只吐数据，不写日志不发事件，因此可以直接单测。

归类为什么按字符串匹配而不是 status_code：所有供应商都按 OpenAI 兼容格式接入，
litellm 把真实错误包了好几层，status_code 常常是 None 或统一成 500；可靠信息
反而在拼出来的异常文本里（见 ``classify_user_facing_error`` 的各分支）。
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional, Tuple

# 归类结果的类别标签：调用方据此决定日志级别（warning=可预期的外部限制，error=需排查）
CATEGORY_AUTH = "auth"
CATEGORY_PROVIDER_5XX = "provider_5xx"
CATEGORY_RATE_LIMIT = "rate_limit"
CATEGORY_TIMEOUT = "timeout"
CATEGORY_CONTEXT_OVERFLOW = "context_overflow"
CATEGORY_REGION = "region_blocked"
CATEGORY_NOT_ALLOWED = "request_not_allowed"
CATEGORY_UNKNOWN = "unknown"

# 只有这些是"外部世界的正常拒绝"，不值得当 error 报警
_WARN_CATEGORIES = {
    CATEGORY_RATE_LIMIT,
    CATEGORY_CONTEXT_OVERFLOW,
    CATEGORY_REGION,
    CATEGORY_NOT_ALLOWED,
}


def context_overflow_user_message(recovery: str) -> Tuple[str, str]:
    """Short user-facing outcome for an explicitly confirmed context overflow."""
    next_step = "请点右下角「立刻压缩」后重试；仍不行时缩短最近工具输出或新开对话。"
    if recovery == "retried":
        return (
            "供应商仍判定上下文过长；已自动压缩并重试一次，不会继续重复调用。" + next_step,
            CATEGORY_CONTEXT_OVERFLOW,
        )
    if recovery == "unsafe_after_output":
        return (
            "供应商判定上下文过长，但模型已经开始输出或处理工具；为避免重复执行，本次未自动重试。"
            + next_step,
            CATEGORY_CONTEXT_OVERFLOW,
        )
    if recovery == "compaction_failed":
        return (
            "本地估算未超，但供应商判定上下文过长；自动压缩未能完成，本次未重试。" + next_step,
            CATEGORY_CONTEXT_OVERFLOW,
        )
    if recovery == "rebuild_failed":
        return (
            "供应商判定上下文过长；已自动压缩，但仍无法安全重建请求，本次未重试。" + next_step,
            CATEGORY_CONTEXT_OVERFLOW,
        )
    return (
        "本地估算未超，但供应商判定上下文过长，本次未能安全自动重试。" + next_step,
        CATEGORY_CONTEXT_OVERFLOW,
    )


def is_expected_category(category: str) -> bool:
    """该类别是否属于可预期的外部限制（调用方据此打 warning 而非 error）。"""
    return category in _WARN_CATEGORIES


def extract_provider_fields(exc: BaseException) -> Dict[str, Any]:
    """抽取 LiteLLM 异常上的供应商诊断字段。

    注：``llm_provider`` 多为 'openai' —— 我们所有供应商都按 OpenAI 兼容格式接入，
    并非真的在调 OpenAI 官方 API，看这个字段判供应商会误导。
    """
    return {
        "status_code": getattr(exc, "status_code", None),
        "llm_provider": getattr(exc, "llm_provider", None),
        "message_attr": getattr(exc, "message", None),
        "body": getattr(exc, "body", None),
        "response": getattr(exc, "response", None),
    }


def read_response_text(response: Any) -> Optional[str]:
    """尽力从供应商 response 对象里读出正文（text / content / body / read()）。

    读不到就返回 None —— 调用方据此区分"纯传输断连（无正文可看）"与"真 5xx 带体"，
    这俩在 ``body`` 字段上都表现成 None，只能靠这里区分。
    """
    if response is None:
        return None
    text = (
        getattr(response, "text", None)
        or getattr(response, "content", None)
        or getattr(response, "body", None)
    )
    if text is None and callable(getattr(response, "read", None)):
        try:
            text = response.read()
        except Exception:
            return None
    if text is None:
        return None
    if isinstance(text, bytes):
        return text.decode("utf-8", errors="replace")
    return text if isinstance(text, str) else str(text)


def exception_chain_summary(exc: BaseException) -> Optional[str]:
    """异常链摘要（cause / context）。

    litellm 常把真实底层错误（httpx RemoteProtocolError、供应商带 body 的 5xx）
    埋在 ``__cause__`` / ``__context__``；不看这层就区分不出断连与真错。
    无链时返回 None。
    """
    cause = getattr(exc, "__cause__", None)
    ctx = getattr(exc, "__context__", None)
    if cause is None and ctx is None:
        return None
    return (
        f"cause={type(cause).__name__ if cause is not None else None}:{str(cause)[:300]!r} "
        f"context={type(ctx).__name__ if ctx is not None else None}:{str(ctx)[:300]!r}"
    )


def diagnostic_lines(exc: BaseException) -> List[str]:
    """把一个异常摊成若干条可直接写日志的诊断行（不含堆栈）。"""
    fields = extract_provider_fields(exc)
    resp = fields["response"]
    out = [
        f"错误类型: {type(exc).__name__}",
        f"错误信息: {exc}",
        "异常属性: "
        f"status_code={fields['status_code']!r} llm_provider={fields['llm_provider']!r} "
        f"message_attr={fields['message_attr']!r} body={fields['body']!r} "
        f"response={type(resp).__name__ if resp is not None else None}",
    ]
    chain = exception_chain_summary(exc)
    if chain:
        out.append(f"异常链: {chain}")
    if fields["body"] is not None:
        out.append(f"供应商响应 body 原文: {fields['body']!r}")
    if resp is not None:
        text = read_response_text(resp)
        if text:
            out.append(f"供应商 response 原文: {text!r}")
        else:
            status = getattr(resp, "status_code", getattr(resp, "status", None))
            out.append(
                f"供应商 response 无正文或为空 (type={type(resp).__name__} status={status})"
            )
    return out


def classify_user_facing_error(error_str: str, model_id: str = "") -> Tuple[str, str]:
    """异常文本 → ``(给用户看的文案, 类别标签)``。

    纯函数：同样的输入永远同样的输出，不碰日志/网络/全局状态。
    """
    low = (error_str or "").lower()

    if "401" in error_str or "Unauthorized" in error_str or "No cookie auth credentials" in error_str:
        return (
            "API Key 认证失败。请检查 config.py 中当前模型对应 Key"
            "（OpenRouter / MINIMAX_API_KEY / DASHSCOPE_API_KEY）是否正确。",
            CATEGORY_AUTH,
        )
    if "500" in error_str or "Internal Server Error" in error_str:
        return "当前模型供应商服务器暂时不可用，请稍后重试。", CATEGORY_PROVIDER_5XX
    if "rate limit" in low or "429" in error_str or "concurrency limit" in low:
        return (
            "供应商限流：请求过频或并发数达上限，请稍后重试，"
            "或减少同时进行的对话 / 多步工具轮次。",
            CATEGORY_RATE_LIMIT,
        )
    if "timeout" in low:
        return "请求超时，请稍后重试。", CATEGORY_TIMEOUT
    if "not available in your region" in low:
        return (
            f"当前模型不可用：{model_id}\n"
            "原因：该模型在你当前区域不可用（OpenRouter 403）。\n"
            "建议：在下方模型选择器切换到其他可用模型。",
            CATEGORY_REGION,
        )
    if "request not allowed" in low:
        return (
            f"当前模型请求被拒绝：{model_id}\n"
            "可能原因：账号权限、区域限制或 provider 策略限制。\n"
            "建议：切换模型后重试。",
            CATEGORY_NOT_ALLOWED,
        )
    return f"调用模型 {model_id} 时发生错误：{error_str}", CATEGORY_UNKNOWN
