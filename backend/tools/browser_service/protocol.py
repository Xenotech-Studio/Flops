"""API 进程 <-> 浏览器 worker 子进程之间的线协议。

帧格式：4 字节大端长度前缀 + UTF-8 JSON 负载。截图（base64 JPEG）可能较大，
故用长度前缀分帧而非按行分割。

只依赖标准库，client 与 worker 双方共用。
"""
from __future__ import annotations

import asyncio
import json
import struct
from typing import Any

_LEN = struct.Struct(">I")
# 单帧上限 64MB：多 tab 截图 + 整页 HTML 也远在其下；超限即视为协议错误，避免被坏数据拖爆内存。
MAX_FRAME = 64 * 1024 * 1024


async def write_frame(writer: asyncio.StreamWriter, obj: dict[str, Any]) -> None:
    payload = json.dumps(obj, ensure_ascii=False).encode("utf-8")
    if len(payload) > MAX_FRAME:
        raise ValueError(f"frame too large: {len(payload)} bytes")
    writer.write(_LEN.pack(len(payload)))
    writer.write(payload)
    await writer.drain()


async def read_frame(reader: asyncio.StreamReader) -> dict[str, Any] | None:
    """读一帧；对端正常关闭（读到 EOF 于帧边界）时返回 None。"""
    try:
        head = await reader.readexactly(4)
    except asyncio.IncompleteReadError as e:
        if not e.partial:
            return None  # 干净的 EOF
        raise
    (n,) = _LEN.unpack(head)
    if n > MAX_FRAME:
        raise ValueError(f"frame too large: {n} bytes")
    body = await reader.readexactly(n)
    return json.loads(body.decode("utf-8"))


# ---- 消息类型常量（type 字段）----
# client -> worker
REQ_RENDER = "render"          # 渲染一批 URL，返回 html/截图
REQ_SCRAPE = "scrape"          # 打开单页，滚动 + 反复 evaluate(JS) 增量抽取行（如 clawhub 列表）
REQ_SESSION = "session"        # 在一个页面上按序执行一串原语步骤（goto/wait_for_selector/evaluate/...），如 flowdoc 导入导出
REQ_PING = "ping"             # 健康检查

# worker -> client
RESP_READY = "ready"          # worker 启动完成、Playwright 已就绪
RESP_PONG = "pong"
EVT_PAGE = "page_event"        # 流式中间事件（如早期预览截图）
RESP_RESULT = "result"         # 某个请求的最终结果
RESP_ERROR = "error"           # 某个请求整体失败
