"""LLM 请求落盘日志（debug）。原 server.py debug-log 簇，Run 统一第 8 步随
build_request 迁移搬家。

站点级开关 FLOPS_DEBUG_LLM_LOGS 只读 config.py，默认关闭；开启时记录全部聊天请求，
无视会话开关。全局关闭时，主对话仅在 meta.llm_request_log 显式为 True 时记录。
聊天入口判定后显式传 force=True，避免再次被全局开关拦截。messages 为解密后的明文。
"""
from __future__ import annotations
from infra.paths import LOGS_DIR

import json
import re
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, cast

FLOPS_DEBUG_LLM_LOGS = False
FLOPS_DEBUG_LLM_LOG_MAX_CHARS = 2_000_000  # 约 2M 字符上限（由 config.py 覆盖）
try:
    import config as _config
    # 模块加载时按 config.py 覆盖一次性初始化，此后不再改动；ALL_CAPS 是与 config.py
    # 同名字段对齐的既定命名，非违反"常量不重赋值"的真实可变状态
    FLOPS_DEBUG_LLM_LOGS = bool(getattr(_config, "FLOPS_DEBUG_LLM_LOGS", False))  # pyright: ignore[reportConstantRedefinition]
    try:
        FLOPS_DEBUG_LLM_LOG_MAX_CHARS = int(  # pyright: ignore[reportConstantRedefinition]
            getattr(_config, "FLOPS_DEBUG_LLM_LOG_MAX_CHARS", FLOPS_DEBUG_LLM_LOG_MAX_CHARS)
        )
    except Exception:
        pass
except ImportError:
    pass


def _llm_logs_dir() -> Path:
    return LOGS_DIR / "llm_logs_raw"


def _truncate_for_llm_log(value: Any, *, max_chars: int) -> Any:
    """
    防止极端情况下日志文件爆炸；尽量保留原始结构，仅对超长字符串做截断。
    """
    if max_chars <= 0:
        return value
    if isinstance(value, str):
        if len(value) <= max_chars:
            return value
        return value[:max_chars] + f"\n...[truncated {len(value) - max_chars} chars]"
    if isinstance(value, list):
        return [_truncate_for_llm_log(v, max_chars=max_chars) for v in cast(List[Any], value)]
    if isinstance(value, dict):
        return {
            k: _truncate_for_llm_log(v, max_chars=max_chars)
            for k, v in cast(Dict[str, Any], value).items()
        }
    return value


def contains_wait_site_data(value: Any) -> bool:
    from agent.conversation_system.message_crypto import EXTERNAL_WAIT_SITE_DATA_PREFIX
    if isinstance(value, str):
        return EXTERNAL_WAIT_SITE_DATA_PREFIX in value
    if isinstance(value, list):
        return any(contains_wait_site_data(item) for item in cast(List[Any], value))
    if isinstance(value, dict):
        return any(contains_wait_site_data(item) for item in cast(Dict[str, Any], value).values())
    return False


def write_llm_request_log(
    *,
    tag: str,
    payload: Dict[str, Any],
    force: bool = False,
    subdir: Optional[str] = None,
) -> None:
    """
    force=True 时跳过 FLOPS_DEBUG_LLM_LOGS（供已判定开启的聊天请求、管理端视觉测试等场景）。
    subdir 非空时落到 logs/llm_logs_raw/<subdir>/ 下（用于按"一次点击"归档同一组测试）。
    """
    if not force and not FLOPS_DEBUG_LLM_LOGS:
        return
    try:
        from agent.conversation_system.agent_run_crypto import active_agent_run_crypto
        from agent.crypto_system.crypto_context import get_active_kconv

        # A provider or tool can quote a protected receipt without the input marker.
        if active_agent_run_crypto.get() is not None or get_active_kconv() is not None or contains_wait_site_data(payload):
            return
        log_dir = _llm_logs_dir()
        if subdir:
            safe_sub = re.sub(r"[^a-zA-Z0-9._-]+", "_", str(subdir)).strip("_")
            if safe_sub:
                log_dir = log_dir / safe_sub
        log_dir.mkdir(parents=True, exist_ok=True)

        safe_tag = re.sub(r"[^a-zA-Z0-9._-]+", "_", tag).strip("_") or "llm"
        ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S_%f")
        suffix = uuid.uuid4().hex[:8]
        path = log_dir / f"{ts}_{safe_tag}_{suffix}.json"

        to_write = _truncate_for_llm_log(payload, max_chars=FLOPS_DEBUG_LLM_LOG_MAX_CHARS)
        with path.open("w", encoding="utf-8") as f:
            json.dump(to_write, f, ensure_ascii=False, indent=2)
    except Exception:
        # debug 日志失败不影响主流程
        return


__all__ = ["write_llm_request_log", "FLOPS_DEBUG_LLM_LOGS", "FLOPS_DEBUG_LLM_LOG_MAX_CHARS"]
