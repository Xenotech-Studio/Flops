"""FlopsRunner —— Flops 产品对 ``flops_agent.Runner`` 的实现。

**位置刻意在产品侧**：内核里出现产品专用 Runner，就等于产品知识又住回内核了。

现状：生产还没跑这个类
----------------------

生产的 ``chat_stream`` 走的是**旧形态**的内核：``AgentLoop(llm, executor, hooks=…)``
加两个钩子类（``_FlopsAgentHooks`` 1012 行 + ``_FlopsRunHooks`` 355 行）加一个闭包
工厂（``_build_chatv2_driver`` 840 行）。产品逻辑塞在 ``ctx.scratch`` 字典里，钩子按
名字取用。

新形态（``Runtime`` → ``Run`` → ``Runner``）已经建好并测过（runtime e2e 17 个用例、
``docs/sample_product.py`` 可直接运行），但**还没接进生产**。把生产迁过来，就是让
``chat_stream`` 变成白皮书那段伪代码的那一步。

覆写点映射（2026-07-22 逐个核实）
---------------------------------

=========================================  ==========================
现有钩子                                     Runner 覆写点
=========================================  ==========================
before_step                                 ``plan_step``
build_request                               ``build_request``
on_chunk                                    ``on_chunk``
on_stream_end                               ``on_stream_end``
build_assistant_message                     ``build_reply``
prepare_dispatch                            ``prepare_dispatch``
before_tool / after_tool                    同名
after_execute                               ``after_execute``
build_tool_message                          ``build_tool_message``
on_step_end / on_tool_result / on_cancelled 同名
on_turn_end                                 ``should_continue``（语义更宽）
finalize                                    ``finalize``
_block_wait / _stage_* / _tool_calls_to_dict  内部 helper，非覆写点
=========================================  ==========================

**曾经的五个「内核缺口」已全部闭合。** 本文件早先那张表列出 ``before_step`` 一步不调
LLM、``on_stream_end``、``prepare_dispatch``、``after_execute`` 交互、产品自定义帧五处
装不进 ``Runner``；那是写这份骨架时的实情。此后内核补齐了 ``plan_step``（返回
``StepPlan.dispatch(...)`` 即本步不调 LLM）、``prepare_dispatch``、``after_execute``
（返回 ``Interaction``，可 proceed / wait_for / suspend）、``on_stream_end``、以及
``emit(ProductEvent(...))``。留着那张表比没有更糟 —— 它会让下一个人以为内核还缺东西，
从而在产品侧硬凑。

迁移怎么走
----------

主要是**改名 + 把 ``ctx.scratch`` 里的状态挪到 ``self``**：per-run Runner 实例本来就是
为了消灭 scratch 字典而设的（状态住在 ``self`` 上，不必按字符串键存取）。

顺序建议：

1. 本类逐个实现覆写点，先原样委托给 ``_build_chatv2_driver`` 造出的闭包 ——
   行为零变化，可用 golden 逐帧验证；
2. 再把闭包体一条条搬进方法，每搬一条跑一次 golden；
3. 全搬完后删掉两个钩子类与闭包工厂。

**不要跳过第 1 步直接重写。** 那样一旦帧序对不上，无从判断是搬错了哪一条。
"""
from __future__ import annotations

from flops_agent import Runner


class FlopsRunner(Runner):
    """Flops 的一轮对话执行。

    **尚未接入生产** —— 生产 chat_v2 仍走 AgentLoop + 两个钩子类。覆写点按模块文档
    里的映射逐个搬进来，每搬一条跑一次 golden。

    暂时空着是有意的：先照映射委托、再搬实现，顺序反了就会为了对齐而写出
    「把状态塞进某个字典再从另一个方法里捞出来」这类代码 —— 那正是要摆脱的东西。
    """


__all__ = ["FlopsRunner"]
