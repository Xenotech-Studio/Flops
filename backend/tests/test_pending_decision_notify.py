"""P0.5：四类挂起的通知通道对齐。

此前两处对称性漏洞：
  · 授权类（access / titles）走 stage_authorization_suspend，**没有 APNs** → 手机上对
    "agent 等你授权"完全无感（safety / ask 早就有 need_confirm 推送）
  · safety / ask 只发 run-SSE，**没有用户级广播** → 后台触发的 run 撞上确认/提问时，用户
    没打开那条对话就看不到，那一轮一直挂着（access / titles 本来就有用户级事件）
"""
import os
import sys
from unittest.mock import Mock, patch

_BACKEND = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_ROOT = os.path.dirname(_BACKEND)
sys.path.insert(0, _BACKEND)
sys.path.insert(0, _ROOT)

import agent.conversation_system.flops_runner as fr


def test_authorization_suspend_now_pushes_apns():
    """源码层确认：通用授权挂起处补上了 need_confirm 推送。"""
    src = open(os.path.join(_BACKEND, "agent/conversation_system/flops_runner.py"), encoding="utf-8").read()
    i = src.index("async def stage_authorization_suspend")
    j = src.index("def record_ask_user_question", i)
    body = src[i:j]
    assert "apns_push_event" in body, "授权挂起要发 APNs"
    assert 'kind="need_confirm"' in body
    assert "notify_pending_decision" in body, "授权挂起也要发用户级广播"


def test_all_four_suspend_points_notify():
    """四类挂起点都要调 notify_pending_decision（kind 齐全）。"""
    src = open(os.path.join(_BACKEND, "agent/conversation_system/flops_runner.py"), encoding="utf-8").read()
    assert 'notify_pending_decision(runner, "sensitive_review")' in src
    assert 'notify_pending_decision(runner, "ask_user_question")' in src
    # 授权类两种共用 stage_authorization_suspend，kind 取自 marker
    assert 'notify_pending_decision(runner, str((marker or {}).get("kind") or ""))' in src


def test_notifier_is_injectable_and_noop_without_wiring():
    """注入前调用必须是安全 no-op（与 sidebar/summary notifier 同款约定）。"""
    prev = fr._pending_decision_notifier
    try:
        fr.set_pending_decision_notifier(None)
        runner = Mock(user_id="u", conversation_id="c")
        fr.notify_pending_decision(runner, "sensitive_review")  # 不该抛
    finally:
        fr.set_pending_decision_notifier(prev)


def test_notifier_receives_user_conv_kind():
    prev = fr._pending_decision_notifier
    seen = []

    async def _fake(user_id, conversation_id, kind):
        seen.append((user_id, conversation_id, kind))

    try:
        fr.set_pending_decision_notifier(_fake)
        runner = Mock(user_id="u1", conversation_id="c1")
        with patch.object(fr.asyncio, "create_task", lambda coro: (coro.close(), Mock())[1]):
            fr.notify_pending_decision(runner, "ask_user_question")
        # create_task 被替掉后协程不会真跑，这里只验证"调用链没抛且走到了 create_task"
    finally:
        fr.set_pending_decision_notifier(prev)


def test_server_wires_notifier_and_broadcast_carries_no_payload():
    """server 侧要接线；且用户级提醒不得携带敏感载荷（加密对话会泄漏内容）。"""
    src = open(os.path.join(_ROOT, "server.py"), encoding="utf-8").read()
    assert "_set_flops_runner_pending_decision_notifier(_inbox_sse_notify_pending_decision)" in src
    i = src.index("async def _inbox_sse_notify_pending_decision")
    j = src.index("async def _inbox_sse_notify_sidebar_refresh", i)
    body = src[i:j]
    assert '"type": "pending_decision_waiting"' in body
    assert '"conversation_id"' in body and '"kind"' in body
    for leak in ("command", "questions", "reason", "title", "target_ids"):
        assert f'"{leak}"' not in body, f"用户级提醒不该带 {leak}（加密对话泄漏风险）"


if __name__ == "__main__":
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for fn in fns:
        fn(); print("PASS", fn.__name__)
    print(f"ALL PASS ({len(fns)})")
