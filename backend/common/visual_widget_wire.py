"""show_visual 图卡结果的「只给前端、不回喂模型」剥离（纯函数，无第三方依赖）。

图卡的 widget_code 动辄几十上百 KB，对模型却没有后续价值——图已经画给用户了，前端也
一直持有全文（SSE 帧与落库都不经本模块）。原样回喂的代价是：同一份代码在上下文里出现
两遍（assistant.tool_calls 的 arguments + tool 结果），且此后**每一轮**都带着走。

故在所有发往模型的投影上，把 widget_code 换成一行体量说明。``widget_title`` 必须留下：
图卡交互回注的用户消息带 ``【图卡·<title>】`` 前缀，模型靠它认出这是自己画的哪张卡。

挂载点（都只作用于发模型的副本，canonical 存储与前端渲染一字不动）：
- ``llm_system/wire_prep.py``：本 run 内新追加的 tool 结果（still 原始 JSON，能解析）
- ``conversation_system/compress.py``：历史投影——必须在读时软裁剪**之前**剥，否则 JSON
  已被截成半截字符串，解析不出来也就无从剥起（这也是只挂 wire 层不够用的原因）。
"""

from __future__ import annotations

import json
from typing import Any

# show_visual 结果独有的键：用它做识别，不依赖 tool_call_id → tool_name 的反查
# （投影侧的字符计数口径拿不到 tool_name，靠形状判定两边才能完全一致）。
WIDGET_CODE_KEY = "widget_code"

_OMITTED_KEY = "code_omitted"
_NOTE_KEY = "note"
_NOTE_TEXT = "[图卡已渲染给用户；代码不回喂模型以省上下文。要改就用 show_visual 重画一张]"


def strip_show_visual_widget_code(obj: Any) -> Any:
    """dict 里若有 show_visual 的 widget_code，换成 ``code_omitted: "<N> bytes"``。

    非命中输入原样返回（同一对象，零拷贝）。只看顶层：show_visual 的返回体是平的，
    不做递归，免得在热路径上对每条工具结果做深走。
    """
    if not isinstance(obj, dict):
        return obj
    code = obj.get(WIDGET_CODE_KEY)
    if not isinstance(code, str):
        return obj
    try:
        n_bytes = len(code.encode("utf-8"))
    except Exception:
        n_bytes = len(code)
    out = {k: v for k, v in obj.items() if k != WIDGET_CODE_KEY}
    out[_OMITTED_KEY] = f"{n_bytes} bytes"
    out[_NOTE_KEY] = _NOTE_TEXT
    return out


def strip_show_visual_widget_code_in_text(s: Any) -> Any:
    """tool 消息 content 是 JSON 字符串时的同款剥离；不是/解析不了就原样返回。

    先做子串快筛再解析：本函数在投影热路径上对**每条** tool 结果各跑一次（计数与
    构建各一遍），不能给每条都上一次 json.loads。
    """
    if not isinstance(s, str) or WIDGET_CODE_KEY not in s:
        return s
    try:
        parsed = json.loads(s)
    except (ValueError, TypeError):
        return s
    stripped = strip_show_visual_widget_code(parsed)
    if stripped is parsed:
        return s
    try:
        return json.dumps(stripped, ensure_ascii=False)
    except (TypeError, ValueError):
        return s


__all__ = [
    "WIDGET_CODE_KEY",
    "strip_show_visual_widget_code",
    "strip_show_visual_widget_code_in_text",
]
