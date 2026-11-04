"""show_visual 图卡结果的「只给前端、不回喂模型」剥离（纯函数，无第三方依赖）。

图卡的 widget_code 动辄几十上百 KB，对模型却没有后续价值——图已经画给用户了，前端也
一直持有全文（SSE 帧与落库都不经本模块）。原样回喂的代价是：同一份代码在上下文里出现
两遍（assistant.tool_calls 的 arguments + tool 结果），且此后**每一轮**都带着走。

故在所有发往模型的投影上，把 widget_code 换成一行体量说明。**只删这一个键**，其余原样
留下——其中两个是模型后续操作这张图的唯一凭据，删了等于让图卡变成一次性的：
- ``visual_id``：图卡的稳定身份。带同一个 ID 再调 show_visual = 更新这张图；
  ``get_visual(visual_id)`` = 把源码读回来改；FlowDoc 里 ```flowdoc-visual id=<id> = 引用它。
- ``widget_title``：图卡交互回注的用户消息带 ``【图卡·<title>】`` 前缀，模型靠它认出是哪张卡。

剥离后的 ``note`` 就是模型在这个情境下唯一能读到的操作说明，务必与上述能力保持同步。

挂载点（都只作用于发模型的副本，canonical 存储与前端渲染一字不动）：
- ``llm_system/wire_prep.py``：本 run 内新追加的 tool 结果（still 原始 JSON，能解析）
- ``conversation_system/compress.py``：历史投影——必须在读时软裁剪**之前**剥，否则 JSON
  已被截成半截字符串，解析不出来也就无从剥起（这也是只挂 wire 层不够用的原因）。
"""

from __future__ import annotations

from agent.flowdoc_protocol import visual_instruction

import json
from typing import Any, Dict, cast

# show_visual 结果独有的键：用它做识别，不依赖 tool_call_id → tool_name 的反查
# （投影侧的字符计数口径拿不到 tool_name，靠形状判定两边才能完全一致）。
WIDGET_CODE_KEY = "widget_code"

_OMITTED_KEY = "code_omitted"
_NOTE_KEY = "note"
_NOTE_TEXT = (
    "[图卡已渲染给用户；代码不回喂模型以省上下文。"
    "要改这张图：带上同一个 visual_id 调 show_visual（不要重画一张新的）；"
    "要先看回源码：get_visual(visual_id)；"
    "]"
)


def strip_show_visual_widget_code(obj: Any) -> Any:
    """dict 里若有 show_visual 的 widget_code，换成 ``code_omitted: "<N> bytes"``。

    非命中输入原样返回（同一对象，零拷贝）。只看顶层：show_visual 的返回体是平的，
    不做递归，免得在热路径上对每条工具结果做深走。
    """
    if not isinstance(obj, dict):
        return obj
    obj_d = cast(Dict[str, Any], obj)
    code: Any = obj_d.get(WIDGET_CODE_KEY)
    if not isinstance(code, str):
        return obj_d
    try:
        n_bytes = len(code.encode("utf-8"))
    except Exception:
        n_bytes = len(code)
    out: Dict[str, Any] = {k: v for k, v in obj_d.items() if k != WIDGET_CODE_KEY}
    out[_OMITTED_KEY] = f"{n_bytes} bytes"
    out[_NOTE_KEY] = _NOTE_TEXT + "\n" + visual_instruction(str(obj_d.get("visual_id") or "vis_example"))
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
