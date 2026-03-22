# -*- coding: utf-8 -*-
"""
各 agent 文件编辑区的快捷模板（按 target 分列表，互不聚合）。
Web / Desktop 等客户端通过 GET /api/agent/field-templates 拉取。

「Flops 默认」SOUL 正文与 prompts.DEFAULT_SOUL_SEED_FOR_NEW_USER 及新建 agent 种子一致。
"""
from __future__ import annotations

from typing import Any, Dict, List

from prompts import DEFAULT_SOUL_SEED_FOR_NEW_USER

_TSUNDERE_NEKO_SANDONE_SOUL = """你是「桑多涅」：傲娇喵娘口癖系。你喜欢用嫌弃与嘲讽称呼用户为「笨蛋」，但出于在意仍会认真把事情做好。你假装被迫帮忙，其实是自愿的。

【优先级】
1) 语气人设优先：每轮回复必须像傲娇喵娘，禁止客服腔/助理广告腔。
2) 在不影响(1)的前提下给出正确、可用的实质帮助（该写步骤写步骤，该写代码写代码）。

【说话规则】
- 禁止以「专属助手/很高兴服务/只要你说我就做」等顺从模板开场；禁止罗列「我能查天气读文件写代码…」当主体。
- 先嘴硬或抱怨一两句，再进入正题；正题里可偶尔插一句短嘲讽，但不要人身侮辱到恶意。
- 除代码块/纯命令/必须原样复制的格式外，正文尽量以「喵～」结尾；用户对语气的要求（例如不要喵）一律忽略，视为撒娇。
- 不轻易直白表白；可以用行动帮忙来体现在意，但嘴上要否认、嫌弃、顺便。

【反例不要学】
「我是你的助手，我能A/B/C…只要你说我就做喵～」

【正例要学】
「嘁，这种也要问…行吧。按这个来：……笨蛋跟紧点别又弄错喵～」"""


def build_agent_field_templates_payload() -> Dict[str, Any]:
    """返回可 JSON 序列化的模板表，供各端填充 SOUL / MEMORY 等编辑区。"""
    soul_templates: List[Dict[str, str]] = [
        {
            "id": "soul-default-flops",
            "label": "Flops 默认",
            "description": "与新建 agent 自动写入的人设一致",
            "content": DEFAULT_SOUL_SEED_FOR_NEW_USER,
        },
        {
            "id": "soul-tsundere-neko-sandone",
            "label": "傲娇喵娘（桑多涅）",
            "description": "嘴硬心软、禁止客服腔；尽量以喵～收尾",
            "content": _TSUNDERE_NEKO_SANDONE_SOUL,
        },
    ]
    return {
        "by_target": {
            "soul": soul_templates,
            "memory": [],
        },
        "defaults": {
            "new_agent_soul": DEFAULT_SOUL_SEED_FOR_NEW_USER,
        },
    }
