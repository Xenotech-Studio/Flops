"""批量标题授权 / 档 B 对话访问授权 —— 真挂起（SUSPEND）+ 续起决策翻译 的回归。

两个决策与 ask/敏感确认同款**真挂起**：工具调用挂起、run 收尾结束、标记落库（重启不丢），
用户拍板后续起一个 run：框架 ``Runner.apply_answer`` 经产品 ``resolve_interaction`` →
``interrupt_helpers.resolve_pending_interaction`` 把决策翻成挂起工具调用的返回值注入续跑
（注入 / 合成缺失调用 / 幂等 / 清标记是框架行为，见 tests/test_kernel_interaction.py）。

覆盖：
  L0  stage_authorization_suspend：截断挂起 tool_call 之后的尾部、写挂起标记、落库。
  L1  resolve（titles）：pending→None；approve→明文重建；reject→密文原样。
  L2  resolve（access）：pending→None；approve+凭据在→读到内容；approve+凭据失效（模拟重启）
      →authorization_expired 提示；reject→拒绝结果；按 marker.tool_name 重跑发起工具。
  L3  “模拟服务器重启”：resolve 只读 Redis（请求记录在 store 里），进程态清零后 decision 仍能续。

Run: ``python3 backend/tests/test_resume_titles_access_suspend.py``（无需 pytest）。
"""
import asyncio
import json
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(_HERE, ".."))

from agent.conversation_system.interrupt_helpers import (  # noqa: E402
    resolve_pending_interaction,
    conv_titles_req_key,
    conv_access_req_key,
    stash_titles_plain,   # 解密后明文标题的进程内中转（替代已移除的 conv_title_plain Redis 缓存）
    take_titles_plain,
)

U, C = "steven", "reqconv01"          # 发起方（requester）对话
TID = "call_titles_0001"              # 挂起的 list_conversations / request_conversation_access id


class _FakeRedis:
    def __init__(self, store):
        self.store = store

    def get(self, k):
        return self.store.get(k)

    def set(self, k, v, ex=None):
        self.store[k] = v

    def delete(self, k):
        self.store.pop(k, None)


def _resolve(store, *, marker, execute_tool_fn=None):
    async def _default_exec(*a, **k):
        raise AssertionError("execute_tool 不应被调用")

    return asyncio.run(resolve_pending_interaction(
        marker, None,
        user_id=U, conversation_id=C,
        redis_client=_FakeRedis(store),
        execute_tool_fn=execute_tool_fn or _default_exec,
        tool_domains=["/tools"], client_ip="0.0.0.0", request_id="req",
        get_sensitive_review_key=lambda u, c, r: f"sr:{u}:{c}:{r}",
        get_ask_user_question_key=lambda u, c: f"aq:{u}:{c}",
    ))


# ───────────── 公共装置 ─────────────

def _base_rows():
    """list_conversations 挂起时存进请求记录的 base 密文行（一个加密标题不可见 + 一个明文）。"""
    return [
        {"id": "encA", "encrypted": True, "title": "[加密标题·需授权解密]", "title_source": "plain"},
        {"id": "plainB", "encrypted": False, "title": "读书笔记", "title_source": "plain"},
    ]


def _titles_marker():
    return {"kind": "titles_authorization", "tool_call_id": TID,
            "tool_name": "list_conversations", "titles_request_id": "REQ1"}


def _titles_store(status, *, with_plain=True):
    store = {
        conv_titles_req_key(U, "REQ1"): json.dumps({
            "request_id": "REQ1", "status": status,
            "requester_conversation_id": C,
            "target_ids": ["encA"], "base_conversations": _base_rows(),
        }, ensure_ascii=False),
    }
    # 明文标题不再落 Redis（零知识）：改为进程内中转 stash。with_plain=False 模拟「中转已丢」（如重启）——
    # 显式 take 清掉，保证与测试执行顺序无关（不被前一个用例的残留 stash 影响）。
    if with_plain:
        stash_titles_plain("REQ1", {"encA": "我的加密项目日记"})
    else:
        take_titles_plain("REQ1")
    return store


# ───────────── L1: titles ─────────────

def test_titles_pending_returns_none():
    assert _resolve(_titles_store("pending"), marker=_titles_marker()) is None, "决策未定应返回 None（续起 run 收束）"


def test_titles_approve_rebuilds_plaintext():
    res = _resolve(_titles_store("approved"), marker=_titles_marker())
    assert res and res.get("titles_decision") == "approve"
    rowA = next(r for r in res["conversations"] if r["id"] == "encA")
    assert rowA["title"] == "我的加密项目日记" and rowA["title_source"] == "authorized"


def test_suspend_truncated_tool_calls_survive_encrypt_roundtrip():
    """终极根因回归：挂起截断 tool_calls 后,若那条 assistant 仍带旧 tool_calls_ciphertext,
    encrypt_message_for_storage 会「密文 canonical、丢明文」把截断后的 tool_calls 丢掉 → 续起时挂起
    tool_call 不在 messages 里 → agent 卡死不续。修复=挂起处 pop 掉旧密文让落库重新加密
    （FlopsSession.truncate_tool_calls_after / stage_authorization_suspend 都做）。这里用真实
    加解密验证:带旧密文时截断值被丢(复现 bug);pop 掉旧密文后截断值存活(修复)。"""
    from agent.conversation_system.message_crypto import encrypt_message_for_storage, decrypt_message_for_use
    kconv = os.urandom(32)
    suspended_tc = [{"id": TID, "type": "function",
                     "function": {"name": "list_conversations", "arguments": "{}"}}]
    stale_ct = encrypt_message_for_storage({"tool_calls": []}, kconv)["tool_calls_ciphertext"]  # encrypt([])
    # (bug) 明文=截断后的挂起 tool_calls + 残留旧密文 → 落库丢明文、保留 encrypt([])
    buggy = encrypt_message_for_storage(
        {"role": "assistant", "tool_calls": suspended_tc, "tool_calls_ciphertext": stale_ct}, kconv)
    d_buggy = decrypt_message_for_use(buggy, kconv)
    assert d_buggy.get("tool_calls") in ([], None), "复现 bug：带旧密文时截断的 tool_calls 被丢弃"
    # (fix) 挂起处 pop 掉旧密文 → 落库重新加密截断明文 → 存活
    fixed_msg = {"role": "assistant", "tool_calls": suspended_tc, "tool_calls_ciphertext": stale_ct}
    fixed_msg.pop("tool_calls_ciphertext", None)  # 正是修复动作
    fixed = encrypt_message_for_storage(fixed_msg, kconv)
    d_fixed = decrypt_message_for_use(fixed, kconv)
    assert isinstance(d_fixed.get("tool_calls"), list) and any(tc.get("id") == TID for tc in d_fixed["tool_calls"]), \
        "修复后：截断的挂起 tool_call 落库存活,续起能找到"


def test_flops_session_truncate_pops_stale_ciphertext():
    """FlopsSession.truncate_tool_calls_after（框架挂起路径调的截尾）必须顺手清掉旧密文。"""
    from agent.conversation_system.flops_session import FlopsSession
    s = FlopsSession("c1", owner_id=U)
    s.messages.append({"role": "user", "content": "hi"})
    s.messages.append({"role": "assistant", "content": None, "tool_calls_ciphertext": "stale",
                       "tool_calls": [{"id": TID}, {"id": "call_after"}]})
    cut_at = s.truncate_tool_calls_after(TID)
    assert cut_at == 1
    assert [t["id"] for t in s.messages[1]["tool_calls"]] == [TID]
    assert "tool_calls_ciphertext" not in s.messages[1]
    assert s.truncate_tool_calls_after(TID) is None, "已是尾部：不改动"


def _titles_marker_findsessions():
    return {"kind": "titles_authorization", "tool_call_id": TID,
            "tool_name": "subagent_find_sessions", "titles_request_id": "REQ1"}


def test_titles_via_find_sessions_scope_all_approve_rebuilds():
    """S-align 期二：list_conversations 的标题授权收敛进 subagent_find_sessions(scope=all)。挂起
    marker.tool_name 现在可能是 subagent_find_sessions；titles 续起不重跑工具、据 Redis 请求记录 +
    明文中转重建列表，approve 仍产出明文标题。"""
    res = _resolve(_titles_store("approved"), marker=_titles_marker_findsessions())
    rowA = next(r for r in res["conversations"] if r["id"] == "encA")
    assert rowA["title"] == "我的加密项目日记" and rowA["title_source"] == "authorized"


def test_titles_reject_keeps_ciphertext():
    res = _resolve(_titles_store("rejected", with_plain=False), marker=_titles_marker())
    assert res.get("titles_decision") == "reject"
    rowA = next(r for r in res["conversations"] if r["id"] == "encA")
    assert rowA["title"] == "[加密标题·需授权解密]" and rowA["title_source"] != "authorized"


def test_titles_approve_relay_lost_on_restart_degrades_to_ciphertext():
    """安全设计（零知识）：解密后的明文标题只在**进程内内存**中转，绝不落 Redis。若决策→续起之间进程
    重启导致中转丢失，续起重建为**密文**（优雅降级，用户重授权），而非从 Redis 明文缓存复活——那正是
    被移除的 at-rest 泄漏。with_plain=False 模拟「中转已丢」。安全优先于便利，是有意取舍。"""
    res = _resolve(_titles_store("approved", with_plain=False), marker=_titles_marker())
    assert res is not None   # 决策已定，续起照常出结果（只是标题保持密文）
    rowA = next(r for r in res["conversations"] if r["id"] == "encA")
    assert rowA["title"] == "[加密标题·需授权解密]", "重启丢进程内中转 → 标题保持密文（优雅降级，不从 Redis 复活）"


# ───────────── L2: access ─────────────

def _access_marker():
    return {"kind": "conversation_access", "tool_call_id": TID,
            "tool_name": "request_conversation_access", "access_request_id": "AREQ1",
            "target_conversation_id": "targetD",
            "parsed_tool_args": {"target_conversation_id": "targetD", "reason": "对账"}}


def _access_store(status):
    return {conv_access_req_key(U, "AREQ1"): json.dumps({
        "request_id": "AREQ1", "status": status,
        "requester_conversation_id": C, "target_conversation_id": "targetD",
        "reason": "对账",
    }, ensure_ascii=False)}


def test_access_pending_returns_none():
    assert _resolve(_access_store("pending"), marker=_access_marker()) is None


def test_access_approve_reads_content_when_grant_present():
    """approve + keystash 凭据在（fake execute 返回 grade B 内容）→ 内容 + agent_hint。"""
    async def _exec(call, **kw):
        args = json.loads(call.function.arguments)
        assert args.get("__resume_no_new_request") is True, "续起重跑须带禁新建请求标记"
        return {"success": True, "grade": "B", "access": "authorized_once",
                "messages": [{"role": "user", "content": "对方对话内容"}]}

    res = _resolve(_access_store("approved"), marker=_access_marker(), execute_tool_fn=_exec)
    assert res.get("access") == "authorized_once" and "agent_hint" in res


def test_access_approve_grant_expired_after_restart():
    """approve 但一次性凭据失效（模拟决策后进程重启，keystash 是内存态）→ fake execute 返回
    authorization_expired（因带 __resume_no_new_request 不新建请求）→ 明确的过期提示。"""
    async def _exec(call, **kw):
        return {"success": False, "status": "authorization_expired",
                "target_conversation_id": "targetD",
                "error": "一次性授权凭据已失效"}

    res = _resolve(_access_store("approved"), marker=_access_marker(), execute_tool_fn=_exec)
    assert res.get("status") == "authorization_expired"
    assert "重新调用" in res.get("agent_hint", ""), "应提示 agent 重新发起授权"


def test_access_reject_returns_rejection():
    res = _resolve(_access_store("rejected"), marker=_access_marker())
    assert res.get("status") == "rejected" and res.get("success") is False
    assert "禁止重试" in res.get("agent_hint", "")


# ───────────── L2b: access via subagent_get_session（S-align 期一读对齐回归） ─────────────
# 读任意对话/档B授权收敛进 subagent_get_session(flops)：授权挂起的 marker.tool_name 现在可能是
# "subagent_get_session"，续起必须据 marker.tool_name **重跑发起它的那个工具**（而非写死
# request_conversation_access），否则会调错工具、拿不到内容。

def _access_marker_getsession():
    return {"kind": "conversation_access", "tool_call_id": TID,
            "tool_name": "subagent_get_session", "access_request_id": "AREQ1",
            "target_conversation_id": "targetD",
            "parsed_tool_args": {"agent_type": "flops", "session_id": "targetD"}}


def test_access_via_get_session_reinvokes_get_session():
    seen = {}

    async def _exec(call, **kw):
        seen["name"] = call.function.name
        args = json.loads(call.function.arguments)
        assert args.get("__resume_no_new_request") is True, "续起重跑须带禁新建请求标记"
        assert args.get("session_id") == "targetD", "须带回原 session_id"
        return {"success": True, "grade": "B", "access": "authorized_once", "agent_type": "flops",
                "tool_name": "subagent_get_session",
                "messages": [{"role": "assistant", "content": "被读对话的尾部内容"}]}

    res = _resolve(_access_store("approved"), marker=_access_marker_getsession(), execute_tool_fn=_exec)
    assert seen.get("name") == "subagent_get_session", "续起须重跑 subagent_get_session，而非 request_conversation_access"
    assert res.get("access") == "authorized_once" and "agent_hint" in res


def test_access_via_get_session_reject_returns_rejection():
    res = _resolve(_access_store("rejected"), marker=_access_marker_getsession())
    assert res.get("status") == "rejected" and res.get("success") is False
    assert "禁止重试" in res.get("agent_hint", "")


def _send_marker_continue():
    return {"kind": "conversation_access", "tool_call_id": TID,
            "tool_name": "subagent_continue", "access_request_id": "AREQ1",
            "target_conversation_id": "targetD",
            "parsed_tool_args": {"agent_type": "flops", "session_id": "targetD", "prompt": "帮我对账"}}


def test_send_via_continue_reinvokes_continue():
    """S-align 期三写对齐：向无钥加密对话发消息的授权与读授权共用 conversation_access 挂起/续起机制。
    approve + 凭据在 → 据 marker.tool_name=subagent_continue **重跑 continue**（带
    __resume_no_new_request + 原 prompt）。"""
    seen = {}

    async def _exec(call, **kw):
        seen["name"] = call.function.name
        args = json.loads(call.function.arguments)
        assert args.get("__resume_no_new_request") is True, "续起重跑须带禁新建请求标记"
        assert args.get("session_id") == "targetD" and args.get("prompt") == "帮我对账", "须带回目标会话+消息内容"
        return {"success": True, "grade": "B", "status": "spawned", "agent_type": "flops",
                "tool_name": "subagent_continue", "session_id": "targetD",
                "note": "已把消息投给目标 Flops 对话并唤醒它继续跑。"}

    res = _resolve(_access_store("approved"), marker=_send_marker_continue(), execute_tool_fn=_exec)
    assert seen.get("name") == "subagent_continue", "写授权续起须重跑 subagent_continue"
    assert res.get("status") == "spawned"


def test_send_via_continue_reject_returns_rejection():
    res = _resolve(_access_store("rejected"), marker=_send_marker_continue())
    assert res.get("status") == "rejected" and res.get("success") is False
    assert "禁止重试" in res.get("agent_hint", "")


def test_access_via_get_session_expired_hint_is_tool_neutral():
    """凭据失效提示不写死某个工具名——应能覆盖 subagent_get_session / request_conversation_access 两者。"""
    async def _exec(call, **kw):
        return {"success": False, "status": "authorization_expired", "target_conversation_id": "targetD",
                "error": "一次性授权凭据已失效"}

    res = _resolve(_access_store("approved"), marker=_access_marker_getsession(), execute_tool_fn=_exec)
    hint = res.get("agent_hint", "")
    assert "重新调用" in hint and "subagent_get_session" in hint, "过期提示应中性且点名 subagent_get_session"


# ───────────── L0: stage_authorization_suspend（截断 + 标记 + 落库） ─────────────

def test_stage_authorization_suspend_truncates_and_marks():
    """stage_authorization_suspend 现在是 async（框架细粒度 persist：Session.
    truncate_tool_calls_after 截断 + database.replace_message 重写那条已存的消息 +
    sync_session 补尾）。用 InMemoryDatabase 参考实现验真落库，而不是旧的
    ConversationStore 假桩（那条迁移路径已经退役）。"""
    from agent.conversation_system.flops_runner import FlopsRunner, stage_authorization_suspend
    from agent.conversation_system.flops_session import FlopsSession
    from flops_agent.seams.database import InMemoryDatabase

    marks = {}

    class _RT:
        def __init__(self, database):
            self.database = database

        def mark_session_suspended(self, session, marker):
            marks["marker"] = marker

    # 挂起轮尾部：一条 assistant 带 3 个 tool_calls，挂起的是中间那个（TID）→ 之后的应被截断。
    # 先把"挂起前"的状态存进 database，模拟这条 assistant 消息已经落过库（更贴近真实场景，
    # 也顺带验证 replace_message 命中的是已存记录而不是巧合地跟 sync_session 的追加分支重叠）。
    tcd = [{"id": "call_pre"}, {"id": TID}, {"id": "call_after"}]
    seed_messages = [
        {"role": "user", "content": "hi"},
        {"role": "assistant", "content": None, "tool_calls": list(tcd)},
    ]
    db = InMemoryDatabase()
    db.create_session(C, owner_id=U, meta={})
    db.append_messages(C, seed_messages, owner_id=U)

    r = FlopsRunner.__new__(FlopsRunner)  # 裸实例（绕过 __init__）：需要真实 FlopsRunner 方法
    # （_persist_suspend_truncation / _sync_messages_and_touch），不是随便一个鸭子类型对象。
    r.runtime = _RT(db)
    r.session = FlopsSession(C, owner_id=U, messages=[dict(m) for m in seed_messages], meta={})
    r.chat_messages = r.session.messages
    r.user_id, r.conversation_id, r.request_id, r.keys = U, C, "req", None
    marker = {"kind": "titles_authorization", "tool_call_id": TID, "run_id": ""}
    asyncio.run(stage_authorization_suspend(r, 1, tcd, marker))

    kept = r.chat_messages[-1]["tool_calls"]
    assert [t["id"] for t in kept] == ["call_pre", TID], "挂起 tool_call 之后的尾部须截断"
    assert marks.get("marker") is marker, "须写框架挂起标记"
    stored = db.load_messages(C, owner_id=U)
    assert [t["id"] for t in stored[-1]["tool_calls"]] == ["call_pre", TID], "截断结果须落库"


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
