"""FlopsInbox —— 回合外输入的产品实现（框架 ``Inbox`` 协议）。

框架规定的是**时机**：本步工具跑完的间隔点（``step``）与本轮收束点（``turn``）各 poll 一次，
取回的消息原样 append 进历史、必要时续跑（见 ``flops_agent.seams.inbox``）。这里只回答
「队列里有什么」——两条队列，都在 Redis，内容按需用当前 run 还活着的 K_conv 解密：

* **穿插队列**：用户在 agent 干活时点「立刻穿插」的消息。两个时机都投。
* **后台任务事件**：执行端的后台任务跑完了。**只在间隔点投**——这是产品策略，不是框架限制：
  它随一个正在进行的工具步搭车进历史，不单独把一轮已经收束的对话再拽起来跑。收束点之后
  仍有队列残留时，由入口 drain（``drain_task_events_at_chat_entry``）在下一轮开头按时间戳插位补上。

**待发队列不在这里**：它的语义是「等这一轮工作结束再发」，起的是新一轮（新 run、
``arrival=trigger``、独立轮次），由撤标后的复查 spawn —— 见 ``server._on_session_run_cleared``。
"""
from __future__ import annotations

from typing import Any, Dict, List

from agent.conversation_system.task_events import poll_task_events, poll_user_injections


class FlopsInbox:
    """框架 ``Inbox`` 的产品实现。无状态：队列在 Redis，每次 poll 现取。"""

    async def poll(self, session: Any, boundary: str) -> List[Dict[str, Any]]:
        user_id = str(getattr(session, "owner_id", "") or "")
        conversation_id = str(getattr(session, "session_id", "") or "")
        if not user_id or not conversation_id:
            return []
        out: List[Dict[str, Any]] = []
        # 返回顺序即落历史顺序，**任务事件在前**：它们是本步之前入队的（后台任务先跑完，
        # 用户才点的穿插），按时间序该排在穿插条之前。这与合并进框架前的行为一致——那时
        # 穿插条先 append、任务事件再按 observed_at 插到它**之前**（见 task_events
        # 的 _task_event_insert_index）；现在两段合成一次 poll，靠顺序表达同一件事。
        if boundary == "step":
            try:
                out.extend(poll_task_events(user_id, conversation_id))
            except Exception:
                pass
        try:
            out.extend(poll_user_injections(user_id, conversation_id))
        except Exception:
            pass
        from agent.conversation_system.data import inbound
        out.extend({'_durable_input_id': mid} for mid in inbound.injections(user_id, conversation_id))
        return out


__all__ = ["FlopsInbox"]
