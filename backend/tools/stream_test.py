# -*- coding: utf-8 -*-
"""
临时测试工具：流式输出（逐字 / 进度条 / 文章生成），用于验证工具结果流式协议。
- typer_test / progress_test / generate_article_test：服务端执行
- local_typer_test / local_progress_test：由本地执行端执行（需执行端支持流式上报）
"""
import asyncio
from typing import TYPE_CHECKING, Optional, Callable, Any, Dict, cast

if TYPE_CHECKING:
    from litellm import CustomStreamWrapper

try:
    import litellm
except ImportError:
    litellm = None  # type: ignore[assignment]

# --- typer_test：逐字输出，模拟打字机 ---
async def typer_test_handler(
    message: str = "",
    delay_per_char: float = 0.05,
    stream_sink: Optional[Callable[[Dict[str, Any]], None]] = None,
) -> Dict[str, Any]:
    """服务端：逐字输出 message，每字间隔 delay_per_char 秒。stream_sink 收到 stdout_append 增量。"""
    out = ""
    for c in (message or ""):
        out += c
        if stream_sink:
            try:
                stream_sink({"stdout_append": c})
            except Exception:
                pass
        await asyncio.sleep(delay_per_char)
    return {"success": True, "stdout": out, "message": message}


# --- progress_test：模拟 tqdm 进度条，流式更新 set 字段 ---
async def progress_test_handler(
    total: int = 10,
    delay: float = 0.3,
    stream_sink: Optional[Callable[[Dict[str, Any]], None]] = None,
) -> Dict[str, Any]:
    """服务端：模拟 0..total-1 步进，每步 delay 秒，通过 stream_sink 发送 progress/current/total。"""
    for current in range(total):
        progress = (current + 1) / total if total else 0
        if stream_sink:
            try:
                stream_sink({
                    "set": {
                        "progress": round(progress, 4),
                        "current": current + 1,
                        "total": total,
                        "message": f"Step {current + 1}/{total}",
                    }
                })
            except Exception:
                pass
        await asyncio.sleep(delay)
    return {"success": True, "progress": 1.0, "current": total, "total": total}


# --- generate_article_test：用小模型流式生成短文，结果通过 stdout_append 推给前端 ---
async def generate_article_test_handler(
    topic: str = "",
    stream_sink: Optional[Callable[[Dict[str, Any]], None]] = None,
    model_id: str = "",
    api_key: str = "",
) -> Dict[str, Any]:
    """服务端：用迷你模型根据 topic 流式生成一篇短文，通过 stream_sink 推送 stdout_append。"""
    if not litellm or not model_id:
        return {"success": False, "error": "文章生成测试需要配置迷你模型（ARTICLE_GEN_TEST_MODEL）且已安装 litellm。"}
    full_text = ""
    messages: list[Dict[str, Any]] = [
        {"role": "system", "content": "你是一篇文章生成器。根据用户给的主题或简短要求，直接写一篇 200～400 字的短文，不要标题外的任何解释、不要列表。"},
        {"role": "user", "content": (topic or "随机写一篇有趣的小短文").strip() or "随机写一篇有趣的小短文"},
    ]
    try:
        response = cast(
            "CustomStreamWrapper",
            litellm.completion(  # pyright: ignore[reportUnknownMemberType]
                model=model_id,
                messages=messages,
                stream=True,
                api_key=api_key or None,
            ),
        )
        for chunk in response:
            if not chunk or not getattr(chunk, "choices", None):
                continue
            choice = chunk.choices[0]
            delta = getattr(choice, "delta", None)
            content = getattr(delta, "content", None) if delta is not None else None
            if delta and content:
                full_text += str(content)
                if stream_sink:
                    try:
                        stream_sink({"stdout_append": content})
                    except Exception:
                        pass
    except Exception as e:
        return {"success": False, "error": str(e), "stdout": full_text}
    return {"success": True, "stdout": full_text, "topic": topic}

# ── 工具 schema 常量（本模块 handler 的 function schema；从 tools/__init__.py 迁入）──
TOOL_TYPER_TEST = {
    "type": "function",
    "function": {
        "name": "typer_test",
        "description": "【测试】在服务端模拟打字机效果：逐字输出 message，用于验证工具结果流式输出。",
        "parameters": {
            "type": "object",
            "properties": {
                "message": {"type": "string", "description": "要逐字输出的内容", "default": ""},
                "delay_per_char": {"type": "number", "description": "每字间隔秒数", "default": 0.05},
            },
        },
    },
}

TOOL_PROGRESS_TEST = {
    "type": "function",
    "function": {
        "name": "progress_test",
        "description": "【测试】在服务端模拟进度条：步进 total 步，每步 delay 秒，用于验证工具结果流式更新（set 字段）。",
        "parameters": {
            "type": "object",
            "properties": {
                "total": {"type": "integer", "description": "总步数", "default": 10},
                "delay": {"type": "number", "description": "每步间隔秒数", "default": 0.3},
            },
        },
    },
}

TOOL_GENERATE_ARTICLE_TEST = {
    "type": "function",
    "function": {
        "name": "generate_article_test",
        "description": "【测试】用迷你小模型根据主题流式生成一篇短文（200～400 字），结果通过流式输出推给前端。可与 typer_test 配合：先调本工具生成文章，再调 typer_test 用打字机效果逐字输出。",
        "parameters": {
            "type": "object",
            "properties": {
                "topic": {"type": "string", "description": "文章主题或简短要求，例如「春天的公园」「介绍 Python」；不传则随机写一篇。"},
            },
        },
    },
}


# ── 本包元数据（tools.packages 发现汇总注入 registry）──
PACKAGES = [
    {
        "path": "/tools/dev",
        "name": "开发/测试工具包",
        "description": "流式测试：generate_article_test 用迷你模型流式生成短文，typer_test 逐字输出，progress_test 进度条。用于验证工具结果流式协议。",
        "system_prompt": "",
    },
]
