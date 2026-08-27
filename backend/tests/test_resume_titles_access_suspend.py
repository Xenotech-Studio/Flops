"""批量标题授权 / 档 B 对话访问授权 —— 真挂起（SUSPEND）+ 续起重建 的回归。

两个决策从旧形态（标题=block-wait 阻塞轮询；访问=异步 needs_authorization 让 agent 自己重调）
统一改成与 ask/敏感确认同款的**真挂起**：工具调用挂起、run 收尾结束、pending 落 Redis（重启不丢），
用户拍板后续起一个 run，apply_resume_user_interaction 把决策结果作为挂起工具调用的返回值注入续跑。

覆盖：
  L0  stage_authorization_suspend：截断挂起 tool_call 之后的尾部、写挂起标记、落库（active run
      由 Interaction.suspend 收尾，本层只验截断+标记+存）。
  L1  apply_resume（titles）：pending→收束不注入；approve→明文重建；reject→密文原样。
  L2  apply_resume（access）：pending→收束；approve+凭据在→读到内容；approve+凭据失效（模拟重启）
      →authorization_expired 提示；reject→拒绝结果。
  L3  “模拟服务器重启”：apply_resume 只读 Redis（请求记录 + 明文缓存都在 store 里），进程态清零后
      decision 仍能续 —— 用全新 redis dict（只含落盘态）跑一遍验证。

Run: ``python3 backend/tests/test_resume_titles_access_suspend.py``（无需 pytest）。
"""
import asyncio
import json
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(_HERE, ".."))

from conversation_system.interrupt_helpers import (  # noqa: E402
    apply_resume_user_interaction,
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


class _FakeStore:
    def merge_meta(self, *a, **k):
        pass

    def save(self, *a, **k):
        pass


def _asst(tool_name):
    return {"role": "assistant", "content": None,
            "tool_calls": [{"id": TID, "type": "function",
                            "function": {"name": tool_name, "arguments": "{}"}}]}


def _run_apply(store, *, marker, execute_tool_fn=None, already_answered=False, tool_name, with_pending_tc=True):
    # with_pending_tc=False 模拟「挂起 tool_call 已从 messages 里丢失」（被后续 run 规整/改写、解密丢失）——
    # 决策已定时 apply_resume 应重建合成 assistant tool_call 续跑，而非放弃。
    messages = [{"role": "user", "content": "找一下我那个加密对话"}]
    if with_pending_tc:
        messages.append(_asst(tool_name))
    if already_answered:
        messages.append({"role": "tool", "tool_call_id": TID, "content": "{}"})
    llm_messages = list(messages)

    async def _default_exec(*a, **k):
        raise AssertionError("execute_tool 不应被调用")

    return asyncio.run(apply_resume_user_interaction(
        user_id=U, conversation_id=C,
        messages=messages, llm_messages=llm_messages,
        redis_client=_FakeRedis(store), conversation_store=_FakeStore(),
        tool_domains=["/tools"], execute_tool_fn=execute_tool_fn or _default_exec,
        build_llm_messages_fn=lambda messages, meta, **kw: list(messages),
        _format_message_metadata=lambda *a, **k: {},
        _primary_cc=0, _tools_cc=0, main_model_for_compress="m",
        request_id="req", get_time_offset=lambda *_: "", request_start_time=0,
        meta={}, client_ip="0.0.0.0",
        _get_pending_user_interaction=lambda u, c: marker,
        _get_sensitive_review_key=lambda u, c, r: f"sr:{u}:{c}:{r}",
        _get_ask_user_question_key=lambda u, c: f"aq:{u}:{c}",
        _clear_pending_user_interaction=lambda u, c: None,
    )), messages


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

def test_titles_pending_ends_run():
    outcome, messages = _run_apply(_titles_store("pending"), marker=_titles_marker(),
                                   tool_name="list_conversations")
    assert outcome.should_return is True, "决策未定应收束本 run"
    assert outcome.ui_result is None
    assert not any(m.get("role") == "tool" for m in messages)


def test_titles_approve_injects_plaintext():
    outcome, messages = _run_apply(_titles_store("approved"), marker=_titles_marker(),
                                   tool_name="list_conversations")
    assert outcome.should_return is False
    res = outcome.ui_result
    assert res and res.get("titles_decision") == "approve"
    rowA = next(r for r in res["conversations"] if r["id"] == "encA")
    assert rowA["title"] == "我的加密项目日记" and rowA["title_source"] == "authorized"
    tool_msgs = [m for m in messages if m.get("role") == "tool" and m.get("tool_call_id") == TID]
    assert len(tool_msgs) == 1 and "authorized" in tool_msgs[0]["content"]


def test_resumed_tool_result_event_carries_tool_call_id():
    """回归（点允许后卡在「提交中」的根因）：apply_resume 注入结果后发的 tool_result SSE 事件必须带
    resumed=True + tool_call_id=挂起工具调用 id —— 客户端据此把那条挂起/提交中的工具卡精确置 completed，
    不再只能等 history_revision 全量重取。titles / access 两路都验。"""
    import json as _json
    for store, marker, tool in [
        (_titles_store("approved"), _titles_marker(), "list_conversations"),
        (_access_store("approved"), _access_marker(), "request_conversation_access"),
    ]:
        outcome, _ = _run_apply(store, marker=marker, tool_name=tool)
        assert outcome.sse_event, "成功续起必须发 tool_result SSE 事件"
        evt = _json.loads(outcome.sse_event)
        assert evt.get("type") == "tool_result"
        assert evt.get("resumed") is True
        assert evt.get("tool_call_id") == TID, f"resumed tool_result 必须带挂起工具调用 id（{tool}）"


def test_reconstructs_missing_tool_call_and_continues():
    """核心回归（点允许后一直「提交中」、agent 不继续的根因）：决策已定但挂起 tool_call 已不在当前
    messages 里（被后续 run 规整/改写、或解密丢失）时，apply_resume 不再放弃，而是补一条合成 assistant
    tool_call + 挂结果续跑（should_return=False），并把 tool_call_id 带进 resumed 事件让前端置 completed。"""
    import json as _json
    # titles approve，但 messages 里没有挂起的 assistant tool_call
    outcome, messages = _run_apply(_titles_store("approved"), marker=_titles_marker(),
                                   tool_name="list_conversations", with_pending_tc=False)
    assert outcome.should_return is False, "决策已定 + 缺 tool_call 应重建续跑，而非收束"
    assert outcome.ui_result and outcome.ui_result.get("titles_decision") == "approve"
    # 重建了一条合成 assistant，其 tool_calls 含挂起 id，且紧随一条该 id 的 tool 结果（成对有效）
    asst_with_tc = [m for m in messages if m.get("role") == "assistant"
                    and any(tc.get("id") == TID for tc in (m.get("tool_calls") or []))]
    assert len(asst_with_tc) == 1, "应补一条含挂起 tool_call 的合成 assistant"
    tool_msgs = [m for m in messages if m.get("role") == "tool" and m.get("tool_call_id") == TID]
    assert len(tool_msgs) == 1 and "authorized" in tool_msgs[0]["content"]
    evt = _json.loads(outcome.sse_event)
    assert evt.get("resumed") is True and evt.get("tool_call_id") == TID


def test_missing_tool_call_but_undecided_still_ends():
    """反向守卫：缺 tool_call 且决策**未定**（pending）→ 仍收束等真应答，绝不凭空重建注入。"""
    outcome, messages = _run_apply(_titles_store("pending"), marker=_titles_marker(),
                                   tool_name="list_conversations", with_pending_tc=False)
    assert outcome.should_return is True
    assert outcome.ui_result is None
    assert not any(m.get("role") == "tool" and m.get("tool_call_id") == TID for m in messages)


def test_suspend_truncated_tool_calls_survive_encrypt_roundtrip():
    """终极根因回归：挂起截断 tool_calls 后,若那条 assistant 仍带旧 tool_calls_ciphertext,
    encrypt_message_for_storage 会「密文 canonical、丢明文」把截断后的 tool_calls 丢掉 → 续起时挂起
    tool_call 不在 messages 里 → agent 卡死不续。修复=挂起处 pop 掉旧密文让落库重新加密。这里用真实
    加解密验证:带旧密文时截断值被丢(复现 bug);pop 掉旧密文后截断值存活(修复)。"""
    import os
    from flops_agent.crypto.message_crypto import encrypt_message_for_storage, decrypt_message_for_use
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


def _titles_marker_findsessions():
    return {"kind": "titles_authorization", "tool_call_id": TID,
            "tool_name": "subagent_find_sessions", "titles_request_id": "REQ1"}


def test_titles_via_find_sessions_scope_all_approve_rebuilds():
    """S-align 期二：list_conversations 的标题授权收敛进 subagent_find_sessions(scope=all)。挂起
    marker.tool_name 现在可能是 subagent_find_sessions；titles 续起不重跑工具、据 Redis 请求记录 +
    明文缓存重建列表，approve 仍产出明文标题，且 resumed SSE 事件带对应 tool_name。"""
    import json as _json
    outcome, messages = _run_apply(_titles_store("approved"), marker=_titles_marker_findsessions(),
                                   tool_name="subagent_find_sessions")
    assert outcome.should_return is False
    rowA = next(r for r in outcome.ui_result["conversations"] if r["id"] == "encA")
    assert rowA["title"] == "我的加密项目日记" and rowA["title_source"] == "authorized"
    evt = _json.loads(outcome.sse_event)
    assert evt.get("resumed") is True and evt.get("tool_call_id") == TID
    assert evt.get("tool_name") == "subagent_find_sessions", "resumed 事件须带发起工具名"


def test_titles_reject_keeps_ciphertext():
    outcome, messages = _run_apply(_titles_store("rejected", with_plain=False),
                                   marker=_titles_marker(), tool_name="list_conversations")
    assert outcome.should_return is False
    res = outcome.ui_result
    assert res.get("titles_decision") == "reject"
    rowA = next(r for r in res["conversations"] if r["id"] == "encA")
    assert rowA["title"] == "[加密标题·需授权解密]" and rowA["title_source"] != "authorized"


def test_titles_already_answered_idempotent():
    outcome, messages = _run_apply(_titles_store("approved"), marker=_titles_marker(),
                                   already_answered=True, tool_name="list_conversations")
    assert outcome.should_return is True
    tool_msgs = [m for m in messages if m.get("role") == "tool" and m.get("tool_call_id") == TID]
    assert len(tool_msgs) == 1, "已注入过不得重复"


def test_titles_approve_relay_lost_on_restart_degrades_to_ciphertext():
    """安全设计（零知识）：解密后的明文标题只在**进程内内存**中转，绝不落 Redis。若决策→续起之间进程
    重启导致中转丢失，续起重建为**密文**（优雅降级，用户重授权），而非从 Redis 明文缓存复活——那正是
    被移除的 at-rest 泄漏。with_plain=False 模拟「中转已丢」。安全优先于便利，是有意取舍。"""
    outcome, messages = _run_apply(_titles_store("approved", with_plain=False), marker=_titles_marker(),
                                   tool_name="list_conversations")
    assert outcome.should_return is False   # 决策已定，续起照常注入（只是标题保持密文）
    rowA = next(r for r in outcome.ui_result["conversations"] if r["id"] == "encA")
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


def test_access_pending_ends_run():
    outcome, messages = _run_apply(_access_store("pending"), marker=_access_marker(),
                                   tool_name="request_conversation_access")
    assert outcome.should_return is True
    assert not any(m.get("role") == "tool" for m in messages)


def test_access_approve_reads_content_when_grant_present():
    """approve + keystash 凭据在（fake execute 返回 grade B 内容）→ 注入内容 + agent_hint。"""
    async def _exec(call, **kw):
        args = json.loads(call.function.arguments)
        assert args.get("__resume_no_new_request") is True, "续起重跑须带禁新建请求标记"
        return {"success": True, "grade": "B", "access": "authorized_once",
                "messages": [{"role": "user", "content": "对方对话内容"}]}

    outcome, messages = _run_apply(_access_store("approved"), marker=_access_marker(),
                                   execute_tool_fn=_exec, tool_name="request_conversation_access")
    assert outcome.should_return is False
    res = outcome.ui_result
    assert res.get("access") == "authorized_once" and "agent_hint" in res
    tool_msgs = [m for m in messages if m.get("role") == "tool" and m.get("tool_call_id") == TID]
    assert len(tool_msgs) == 1 and "authorized_once" in tool_msgs[0]["content"]


def test_access_approve_grant_expired_after_restart():
    """approve 但一次性凭据失效（模拟决策后进程重启，keystash 是内存态）→ fake execute 返回
    authorization_expired（因带 __resume_no_new_request 不新建请求）→ 注入明确的过期提示。"""
    async def _exec(call, **kw):
        return {"success": False, "status": "authorization_expired",
                "target_conversation_id": "targetD",
                "error": "一次性授权凭据已失效"}

    outcome, messages = _run_apply(_access_store("approved"), marker=_access_marker(),
                                   execute_tool_fn=_exec, tool_name="request_conversation_access")
    assert outcome.should_return is False
    res = outcome.ui_result
    assert res.get("status") == "authorization_expired"
    assert "重新调用" in res.get("agent_hint", ""), "应提示 agent 重新发起授权"


def test_access_reject_injects_rejection():
    outcome, messages = _run_apply(_access_store("rejected"), marker=_access_marker(),
                                   tool_name="request_conversation_access")
    assert outcome.should_return is False
    res = outcome.ui_result
    assert res.get("status") == "rejected" and res.get("success") is False
    assert "禁止重试" in res.get("agent_hint", "")


# ───────────── L2b: access via subagent_get_session（S-align 期一读对齐回归） ─────────────
# 读任意对话/档B授权收敛进 subagent_get_session(flops)：授权挂起的 marker.tool_name 现在可能是
# "subagent_get_session"，apply_resume 必须据 marker.tool_name **重跑发起它的那个工具**（而非写死
# request_conversation_access），否则续起会调错工具、拿不到内容。

def _access_marker_getsession():
    return {"kind": "conversation_access", "tool_call_id": TID,
            "tool_name": "subagent_get_session", "access_request_id": "AREQ1",
            "target_conversation_id": "targetD",
            "parsed_tool_args": {"agent_type": "flops", "session_id": "targetD"}}


def test_access_via_get_session_reinvokes_get_session():
    """approve + 凭据在：apply_resume 必须以 marker.tool_name=subagent_get_session 重跑（带
    __resume_no_new_request），把读到的内容注入续跑——证明读对齐后续起走对了工具。"""
    seen = {}

    async def _exec(call, **kw):
        seen["name"] = call.function.name
        args = json.loads(call.function.arguments)
        assert args.get("__resume_no_new_request") is True, "续起重跑须带禁新建请求标记"
        assert args.get("session_id") == "targetD", "须带回原 session_id"
        return {"success": True, "grade": "B", "access": "authorized_once", "agent_type": "flops",
                "tool_name": "subagent_get_session",
                "messages": [{"role": "assistant", "content": "被读对话的尾部内容"}]}

    outcome, messages = _run_apply(_access_store("approved"), marker=_access_marker_getsession(),
                                   execute_tool_fn=_exec, tool_name="subagent_get_session")
    assert outcome.should_return is False
    assert seen.get("name") == "subagent_get_session", "续起须重跑 subagent_get_session，而非 request_conversation_access"
    res = outcome.ui_result
    assert res.get("access") == "authorized_once" and "agent_hint" in res
    tool_msgs = [m for m in messages if m.get("role") == "tool" and m.get("tool_call_id") == TID]
    assert len(tool_msgs) == 1 and "authorized_once" in tool_msgs[0]["content"]


def test_access_via_get_session_reject_injects_rejection():
    outcome, messages = _run_apply(_access_store("rejected"), marker=_access_marker_getsession(),
                                   tool_name="subagent_get_session")
    assert outcome.should_return is False
    res = outcome.ui_result
    assert res.get("status") == "rejected" and res.get("success") is False
    assert "禁止重试" in res.get("agent_hint", "")


def _send_marker_continue():
    return {"kind": "conversation_access", "tool_call_id": TID,
            "tool_name": "subagent_continue", "access_request_id": "AREQ1",
            "target_conversation_id": "targetD",
            "parsed_tool_args": {"agent_type": "flops", "session_id": "targetD", "prompt": "帮我对账"}}


def test_send_via_continue_reinvokes_continue():
    """S-align 期三写对齐：向无钥加密对话发消息的授权与读授权共用 conversation_access 挂起/续起机制。
    approve + 凭据在 → apply_resume 据 marker.tool_name=subagent_continue **重跑 continue**（带
    __resume_no_new_request + 原 prompt），把发送结果注入续跑（证明写授权续起走对了工具）。"""
    seen = {}

    async def _exec(call, **kw):
        seen["name"] = call.function.name
        args = json.loads(call.function.arguments)
        assert args.get("__resume_no_new_request") is True, "续起重跑须带禁新建请求标记"
        assert args.get("session_id") == "targetD" and args.get("prompt") == "帮我对账", "须带回目标会话+消息内容"
        return {"success": True, "grade": "B", "status": "spawned", "agent_type": "flops",
                "tool_name": "subagent_continue", "session_id": "targetD",
                "note": "已把消息投给目标 Flops 对话并唤醒它继续跑。"}

    outcome, messages = _run_apply(_access_store("approved"), marker=_send_marker_continue(),
                                   execute_tool_fn=_exec, tool_name="subagent_continue")
    assert outcome.should_return is False
    assert seen.get("name") == "subagent_continue", "写授权续起须重跑 subagent_continue"
    tool_msgs = [m for m in messages if m.get("role") == "tool" and m.get("tool_call_id") == TID]
    assert len(tool_msgs) == 1 and "spawned" in tool_msgs[0]["content"]


def test_send_via_continue_reject_injects_rejection():
    outcome, messages = _run_apply(_access_store("rejected"), marker=_send_marker_continue(),
                                   tool_name="subagent_continue")
    assert outcome.should_return is False
    res = outcome.ui_result
    assert res.get("status") == "rejected" and res.get("success") is False
    assert "禁止重试" in res.get("agent_hint", "")


def test_access_via_get_session_expired_hint_is_tool_neutral():
    """凭据失效提示不再写死某个工具名——应能覆盖 subagent_get_session / request_conversation_access 两者。"""
    async def _exec(call, **kw):
        return {"success": False, "status": "authorization_expired", "target_conversation_id": "targetD",
                "error": "一次性授权凭据已失效"}

    outcome, _ = _run_apply(_access_store("approved"), marker=_access_marker_getsession(),
                            execute_tool_fn=_exec, tool_name="subagent_get_session")
    hint = outcome.ui_result.get("agent_hint", "")
    assert "重新调用" in hint and "subagent_get_session" in hint, "过期提示应中性且点名 subagent_get_session"


# ───────────── L0: stage_authorization_suspend（截断 + 标记 + 落库） ─────────────

def test_stage_authorization_suspend_truncates_and_marks():
    from conversation_system.flops_runner import (
        stage_authorization_suspend, set_conversation_store,
    )
    set_conversation_store(_FakeStore())

    marks = {}

    class _RT:
        def mark_session_suspended(self, session, marker):
            marks["marker"] = marker

    class _Runner:
        pass

    r = _Runner()
    r.runtime = _RT()
    r.session = type("S", (), {"meta": {}})()
    r.user_id, r.conversation_id, r.request_id = U, C, "req"
    # 挂起轮尾部：一条 assistant 带 3 个 tool_calls，挂起的是中间那个（TID）→ 之后的应被截断
    tcd = [{"id": "call_pre"}, {"id": TID}, {"id": "call_after"}]
    r.chat_messages = [
        {"role": "user", "content": "hi"},
        {"role": "assistant", "content": None, "tool_calls": list(tcd)},
    ]
    marker = {"kind": "titles_authorization", "tool_call_id": TID, "run_id": ""}
    stage_authorization_suspend(r, 1, tcd, marker)

    kept = r.chat_messages[-1]["tool_calls"]
    assert [t["id"] for t in kept] == ["call_pre", TID], "挂起 tool_call 之后的尾部须截断"
    assert marks.get("marker") is marker, "须写内核挂起标记"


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
