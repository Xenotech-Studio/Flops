"""LLM 请求落盘日志（debug）。原 server.py debug-log 簇，Run 统一第 8 步随
build_request 迁移搬家。

站点级开关 FLOPS_DEBUG_LLM_LOGS 只读 config.py，且只对非聊天的遗留调用点生效；
主对话（chat_stream）的落盘由**逐对话**开关决定（会话 meta.llm_request_log，调用方传
force=True），因为那里的 messages 对加密对话已是明文，站点级全量落盘 = 明文上盘。
"""
from __future__ import annotations

import json
import re
import uuid
from datetime import datetime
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
    # 固定落在仓库根目录下的 logs/llm_logs_raw/（本文件在 backend/llm_system/ 下，
    # parents[1]=backend、parents[2]=仓库根 —— 与原 server.py 同级 logs/ 保持一致）
    return Path(__file__).resolve().parents[2] / "logs" / "llm_logs_raw"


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


def write_llm_request_log(
    *,
    tag: str,
    payload: Dict[str, Any],
    force: bool = False,
    subdir: Optional[str] = None,
) -> None:
    """
    force=True 时跳过 FLOPS_DEBUG_LLM_LOGS（供管理端视觉测试等必落盘场景）。
    subdir 非空时落到 logs/llm_logs_raw/<subdir>/ 下（用于按"一次点击"归档同一组测试）。
    """
    if not force and not FLOPS_DEBUG_LLM_LOGS:
        return
    try:
        log_dir = _llm_logs_dir()
        if subdir:
            safe_sub = re.sub(r"[^a-zA-Z0-9._-]+", "_", str(subdir)).strip("_")
            if safe_sub:
                log_dir = log_dir / safe_sub
        log_dir.mkdir(parents=True, exist_ok=True)

        safe_tag = re.sub(r"[^a-zA-Z0-9._-]+", "_", tag).strip("_") or "llm"
        ts = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
        suffix = uuid.uuid4().hex[:8]
        path = log_dir / f"{ts}_{safe_tag}_{suffix}.json"

        to_write = _truncate_for_llm_log(payload, max_chars=FLOPS_DEBUG_LLM_LOG_MAX_CHARS)
        with path.open("w", encoding="utf-8") as f:
            json.dump(to_write, f, ensure_ascii=False, indent=2)
    except Exception:
        # debug 日志失败不影响主流程
        return


__all__ = ["write_llm_request_log", "FLOPS_DEBUG_LLM_LOGS", "FLOPS_DEBUG_LLM_LOG_MAX_CHARS"]
