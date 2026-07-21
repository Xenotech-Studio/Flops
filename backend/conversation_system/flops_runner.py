"""FlopsRunner —— Flops 产品对 ``flops_agent.Runner`` 的实现。

**位置刻意在产品侧**：内核里出现产品专用 Runner，就等于产品知识又住回内核了
（我们在 ``flops_agent/run/coalescer.py`` 与 ``flops_agent/run/`` 包上正吃着这个亏）。

本文件同时是一份**认领表**：把现有 33 个钩子方法逐个往 ``Runner`` 的覆写点上归。
归得进去的直接实现；**归不进去的在下方「内核缺口」一节列出** —— 那些是设计漏洞，
必须先补内核，而不是在产品侧硬凑。

认领结果
--------

=========================================  ==========================  ======
现有钩子                                     Runner 覆写点                状态
=========================================  ==========================  ======
build_request (114 行)                      ``build_request``           ✅
on_chunk (106 行)                           ``on_chunk``                ✅
build_assistant_message (38 行)             ``build_reply``             ✅
before_tool (56+23 行)                      ``before_tool``             ✅
after_tool (66+22 行)                       ``after_tool``              ✅
build_tool_message (9 行)                   ``build_tool_message``      ✅
on_turn_end (47 行)                         ``should_continue``         ✅ 语义更宽，见下
finalize (25 行)                            ``finalize``                ✅
_block_wait / _stage_* / _tool_calls_to_dict  内部 helper，非覆写点        —
-------------------------------------------------------------------------
before_step (141 行)                        —                           ❌ 缺口 1
on_stream_end (29 行)                       —                           ❌ 缺口 2
prepare_dispatch (5 行)                     —                           ❌ 缺口 3
after_execute (47+49 行)                    —                           ❌ 缺口 4
on_loop_start / on_step_end /
on_tool_executing / on_tool_result /
on_cancelled                                —                           ❌ 缺口 5
=========================================  ==========================  ======

内核缺口
--------

**缺口 1：一步不调 LLM。** ``before_step`` 现在能返回「跳过 LLM，直接派发这组
已有的 tool_calls」——挂起恢复（Phase-5.C）与两种自动桥接（ask_user_question /
subagent_continue）都靠它。``Runner.run_step`` 硬编码了「必先调 LLM」，装不下。
→ 内核需要：``run_step`` 前置一个「本步计划」环节，允许产品说「这步不调 LLM，
派发这些」。

**缺口 2：流结束、组装消息之前。** usage 记账、本步耗时、assistant 消息要挂的
``metadata.llm`` 都在这一刻算。现在 ``build_reply`` 之前没有挂载点。
→ 内核需要：``on_stream_end()``（或把它并进 ``build_reply`` 的契约里）。

**缺口 3：派发前改写 tool_calls 列表。** 静默注入 ``open_tool_packages`` 前置
调用、``invoke_skill`` 后插 ``on_executor/basic`` —— 改的是**整个列表**（增删、
换序），不是单个 call，``before_tool`` 的粒度不够。
→ 内核需要：``prepare_dispatch(tool_calls) -> tool_calls``。

**缺口 4（最大）：工具执行后的交互。** 工具返回「需要用户拍板」（ask_user_question
的 presented、敏感命令的 requires_double_check）时，这一轮要么**挂起**（落 PUI 标记、
结束本 run，等用户在另一个请求里回应后续起），要么**阻塞等待**（原地轮询 + 发心跳帧）。
``after_tool`` 只能整形结果，表达不了「停在这里」。
→ 内核需要：执行后的交互决策点，以及 ``RunStatus.SUSPENDED`` 的完整语义
（``Run`` 已有这个枚举值，但没有产生它的路径）。

**缺口 5：若干时刻要发产品自定义帧。** 入口帧（context_projection_l1）、步收尾帧
（history_revision）、工具开始/结束帧（tool_start / tool_call_done / 布局帧）、
取消收尾（补打断标记 + 落库）。这些是同一类需求：**在生命周期的确定时刻插一段**。
→ 内核需要：这几个时刻的空钩子（默认 no-op），或一个统一的生命周期通知点。

结论
----

缺口 1/3/4 是**结构性**的 —— 它们要求改变 ``run_step`` 的骨架（本步计划、派发前
改列表、执行后停下）。缺口 2/5 是**挂载点不足**，补空方法即可。

因此下一步不是继续往本文件里搬代码，而是**先补内核这五处**，否则产品逻辑只能
用绕路的方式硬塞（那就退回到「钩子 + 共享字典」的老路了）。
"""
from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional

from flops_agent import Runner

logger = logging.getLogger("server.flops_runner")


class FlopsRunner(Runner):
    """Flops 的一轮对话执行。

    当前仅落地了「认领成功」的那部分覆写点；结构性缺口（见模块文档）补齐内核后再续。
    **尚未接入生产** —— 生产 chat_v2 仍走 server.py 里的 33 个钩子。
    """

    # 认领成功的覆写点在此逐个实现（随内核缺口补齐后继续扩充）。
    # 有意留空：先补内核，再搬逻辑 —— 顺序反了就会为了绕开缺口而写出
    # 「把状态塞进某个字典再从另一个方法里捞出来」这类代码，那正是要摆脱的东西。


__all__ = ["FlopsRunner"]
