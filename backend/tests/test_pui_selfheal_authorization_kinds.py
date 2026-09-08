"""pending_user_interaction 僵尸标记自愈 —— 授权类挂起 kind 回归。

Bug（真实事故 conv=1c959837）：加密主对话有一条 kind=conversation_access 的 pending_user_interaction
标记（request_conversation_access 挂起遗留），底层 conv_access_req 早已 approved+resolved（7 秒后就批了），
但挂起标记没被清。`_get_live_pending_user_interaction` 的自愈只认 sensitive_review / ask_user_question，
其余 kind 走 `else: return marker` **提前返回**当 live —— 既没查底层是否已 resolve，也够不到后面的
「挂起后有新消息即放弃」msg_count 自愈。于是这条僵尸标记把整条对话的后台任务自动触发（含 subagent
完成信号 subagent_done 唤醒 spawner）永久焊死到 7 天 TTL：child 完成后信号只入队攒着，等用户手动发消息
才 drain。

修复：`_get_live_pending_user_interaction` 增加 conversation_access / titles_authorization 两个 kind 的
底层 still_pending 判定（读 conv_access_req / conv_titles_req，status=="pending" 才算 live）；未知 kind
不再 early-return，继续走 msg_count 放弃自愈。

server.py 是生产服务不可 import，这里用 FakeRedis 复刻**修复后**的判定表逐分支断言（键名与 server.py
_conv_access_req_key / _conv_titles_req_key 一致，经 interrupt_helpers 权威定义导入）。

Run: ``python3 backend/tests/test_pui_selfheal_authorization_kinds.py``（无需 pytest）。
"""
import json
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(_HERE, ".."))

from agent.conversation_system.interrupt_helpers import (  # noqa: E402
    conv_access_req_key,
    conv_titles_req_key,
)

U, C = "steven", "conv_pui_test"


class _FakeRedis:
    def __init__(self, store):
        self.store = store

    def get(self, k):
        return self.store.get(k)


def _decide(marker, store, *, live_msg_count):
    """复刻修复后 _get_live_pending_user_interaction 的判定，返回 None=已自愈 / marker=仍 live。"""
    r = _FakeRedis(store)
    kind = str(marker.get("kind") or "")
    still_pending = False
    if kind == "ask_user_question":
        # 选择题：底层 aq 记录 status=="pending"（未答）才算 live；answered → 僵尸自愈。
        raw = r.get(f"aq:{U}:{C}")
        rec = json.loads(raw) if raw else None
        still_pending = isinstance(rec, dict) and rec.get("status") == "pending"
    elif kind == "conversation_access":
        arid = str(marker.get("access_request_id") or "").strip()
        raw = r.get(conv_access_req_key(U, arid)) if arid else None
        rec = json.loads(raw) if raw else None
        still_pending = isinstance(rec, dict) and rec.get("status") == "pending"
    elif kind == "titles_authorization":
        trid = str(marker.get("titles_request_id") or "").strip()
        raw = r.get(conv_titles_req_key(U, trid)) if trid else None
        rec = json.loads(raw) if raw else None
        still_pending = isinstance(rec, dict) and rec.get("status") == "pending"
    else:
        still_pending = True  # 未知 kind：保守当 live，但仍走下面 msg_count 自愈
    if not still_pending:
        return None  # 底层已 resolve → 僵尸 → 自愈
    baseline = marker.get("msg_count_at_suspend")
    if isinstance(baseline, int) and not isinstance(baseline, bool) and baseline >= 0:
        if isinstance(live_msg_count, int) and live_msg_count > baseline:
            return None  # 挂起后有新消息 → 放弃自愈
    return marker


def test_ask_user_question_unanswered_abandoned_by_new_message():
    """Task C 用户诉求：选择题没答（底层仍 pending），但用户发了新消息（live>baseline）→ 视同放弃、
    挂起标记自愈清除，对话状态恢复正常（不残留未读/不卡 agent 循环）。惰性自愈这层就覆盖 ask。
    （另有端点侧「新消息当场清挂起」的及时兜底，见 server.py 新消息分支——两层都作废未答问题。）"""
    marker = {"kind": "ask_user_question", "msg_count_at_suspend": 42}
    store = {f"aq:{U}:{C}": json.dumps({"status": "pending"})}   # 用户没答
    assert _decide(marker, store, live_msg_count=43) is None, "选择题没答+发新消息 → 自动放弃"


def test_ask_user_question_pending_no_new_message_stays_live():
    """没答且没发新消息 → 仍 live（真在等用户点选择题，别误清）。"""
    marker = {"kind": "ask_user_question", "msg_count_at_suspend": 42}
    store = {f"aq:{U}:{C}": json.dumps({"status": "pending"})}
    assert _decide(marker, store, live_msg_count=42) is marker


def test_ask_user_question_answered_is_healed():
    """已答（answered）→ 僵尸标记，自愈清除。"""
    marker = {"kind": "ask_user_question", "msg_count_at_suspend": 42}
    store = {f"aq:{U}:{C}": json.dumps({"status": "answered"})}
    assert _decide(marker, store, live_msg_count=42) is None


def test_conversation_access_approved_is_zombie_healed():
    """真实事故复现：conversation_access 底层 approved（非 pending）→ 判为僵尸自愈（返回 None）。"""
    marker = {"kind": "conversation_access", "access_request_id": "AR1", "msg_count_at_suspend": 1736}
    store = {conv_access_req_key(U, "AR1"): json.dumps({"status": "approved"})}
    assert _decide(marker, store, live_msg_count=1736) is None, "approved 的档B授权是僵尸，必须自愈"


def test_conversation_access_pending_stays_live():
    """底层仍 pending 且挂起后无新消息 → 仍 live（真在等用户授权，别误清）。"""
    marker = {"kind": "conversation_access", "access_request_id": "AR2", "msg_count_at_suspend": 100}
    store = {conv_access_req_key(U, "AR2"): json.dumps({"status": "pending"})}
    assert _decide(marker, store, live_msg_count=100) is marker, "真 pending 不该被清"


def test_conversation_access_pending_but_abandoned_by_new_messages():
    """底层仍 pending 但挂起后又有新消息（用户没回应、继续对话）→ msg_count 放弃自愈。"""
    marker = {"kind": "conversation_access", "access_request_id": "AR3", "msg_count_at_suspend": 1736}
    store = {conv_access_req_key(U, "AR3"): json.dumps({"status": "pending"})}
    assert _decide(marker, store, live_msg_count=1784) is None, "挂起后有新消息即视同放弃"


def test_titles_authorization_resolved_is_healed():
    marker = {"kind": "titles_authorization", "titles_request_id": "TR1", "msg_count_at_suspend": 5}
    store = {conv_titles_req_key(U, "TR1"): json.dumps({"status": "rejected"})}
    assert _decide(marker, store, live_msg_count=5) is None, "已决策的标题授权是僵尸，必须自愈"


def test_unknown_kind_no_longer_focused_forever():
    """未知 kind 不再 early-return：挂起后有新消息仍能被 msg_count 自愈（防未来新增 kind 又焊死）。"""
    marker = {"kind": "some_future_kind", "msg_count_at_suspend": 10}
    assert _decide(marker, {}, live_msg_count=20) is None, "未知 kind 也要能被放弃自愈，不能永久焊死"


def test_missing_access_req_record_is_healed():
    """底层记录已不存在（过期/被清）→ 视同 resolve，僵尸自愈。"""
    marker = {"kind": "conversation_access", "access_request_id": "GONE", "msg_count_at_suspend": 3}
    assert _decide(marker, {}, live_msg_count=3) is None


if __name__ == "__main__":
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    failed = 0
    for t in tests:
        try:
            t()
            print(f"PASS {t.__name__}")
        except Exception as e:
            failed += 1
            import traceback
            print(f"FAIL {t.__name__}: {e}")
            traceback.print_exc()
    print(f"\n{len(tests) - failed}/{len(tests)} passed")
    sys.exit(1 if failed else 0)
