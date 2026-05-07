# -*- coding: utf-8 -*-
"""
临时测试工具：流式输出（逐字 / 进度条 / 文章生成），用于验证工具结果流式协议。
- typer_test / progress_test / generate_article_test：服务端执行
- local_typer_test / local_progress_test：由本地执行端执行（需执行端支持流式上报）
"""
import asyncio
from typing import Optional, Callable, Any

try:
    import litellm
except ImportError:
    litellm = None

# --- typer_test：逐字输出，模拟打字机 ---
async def typer_test_handler(
    message: str = "",
    delay_per_char: float = 0.05,
    stream_sink: Optional[Callable[[dict], None]] = None,
) -> dict:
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
    stream_sink: Optional[Callable[[dict], None]] = None,
) -> dict:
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
    stream_sink: Optional[Callable[[dict], None]] = None,
    model_id: str = "",
    api_key: str = "",
) -> dict:
    """服务端：用迷你模型根据 topic 流式生成一篇短文，通过 stream_sink 推送 stdout_append。"""
    if not litellm or not model_id:
        return {"success": False, "error": "文章生成测试需要配置迷你模型（ARTICLE_GEN_TEST_MODEL）且已安装 litellm。"}
    full_text = ""
    messages = [
        {"role": "system", "content": "你是一篇文章生成器。根据用户给的主题或简短要求，直接写一篇 200～400 字的短文，不要标题外的任何解释、不要列表。"},
        {"role": "user", "content": (topic or "随机写一篇有趣的小短文").strip() or "随机写一篇有趣的小短文"},
    ]
    try:
        response = litellm.completion(
            model=model_id,
            messages=messages,
            stream=True,
            api_key=api_key or None,
        )
        for chunk in response:
            if not chunk or not getattr(chunk, "choices", None):
                continue
            choice = chunk.choices[0]
            delta = getattr(choice, "delta", None)
            if delta and getattr(delta, "content", None):
                content = delta.content
                full_text += content
                if stream_sink:
                    try:
                        stream_sink({"stdout_append": content})
                    except Exception:
                        pass
    except Exception as e:
        return {"success": False, "error": str(e), "stdout": full_text}
    return {"success": True, "stdout": full_text, "topic": topic}
