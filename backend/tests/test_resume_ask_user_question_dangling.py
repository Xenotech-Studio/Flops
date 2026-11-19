"""回归：ask_user_question 挂起/恢复 —— 悬空 tool_call 不得被「已取消」占位误覆盖。

复现 conv df1d151f 事故（QuerySplat 复现环境搭建）：
- 用户对 ask_user_question 选了「下载并试跑」，工具本应返回 status=answered；
- 但一个由重连/pollResume 抢跑、在用户真正应答之前触发的 resume_user_interaction run，
  读到 aq redis 仍是 pending → 没有可应用结果，却仍继续往下发 LLM 请求；
- 挂起轮尾部那条 ask_user_question 的 assistant.tool_calls 悬空，被 wire 兜底
  balance_tool_calls_for_wire 补成 {"cancelled": true, "历史打断残留"} 占位；
- 模型据此误判「问询被取消」，权重下载没有执行。

两层修复各钉一组用例：
  L1  resolve_pending_interaction：aq 仍 pending → None（续起 run 收束，不发 LLM 请求，
      保留挂起标记，待真正应答后再应用）；answered → answered 结果（本轮带的 answers 优先）。
  L2  balance_tool_calls_for_wire：真实响应（含段外的 answered）永远优先于合成占位；
      占位只在全表都无真实响应时才补；answered 与占位不得并存。

Run: ``python3 backend/tests/test_resume_ask_user_question_dangling.py``（无需 pytest）。
"""
import asyncio
import json
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(_HERE, ".."))

from agent.llm_system.wire_prep import (  # noqa: E402
    balance_tool_calls_for_wire,
    _DANGLING_TOOL_CALL_FILLER,
)
from agent.conversation_system.interrupt_helpers import (  # noqa: E402
    resolve_pending_interaction,
)

TID = "call_00_fGldX9KsWP7cTObzlGQ34940"  # 事故里那条 ask_user_question 的 id


def _asst_ask():
    return {"role": "assistant", "content": None,
            "tool_calls": [{"id": TID, "type": "function",
                            "function": {"name": "ask_user_question", "arguments": "{}"}}]}


def _tool(tid, obj):
    return {"role": "tool", "tool_call_id": tid, "content": json.dumps(obj, ensure_ascii=False)}


def _ids_content(messages):
    """[(role, tool_call_id, content_or_None)]，便于断言顺序与内容。"""
    out = []
    for m in messages:
        if m.get("role") == "tool":
            out.append(("tool", m.get("tool_call_id"), m.get("content")))
        else:
            out.append((m.get("role"), None, None))
    return out


# ───────────────────────── L2: balance_tool_calls_for_wire ─────────────────────────

def test_balance_adjacent_answer_untouched():
    """happy path：answered 紧跟 assistant → 原样，不补占位。"""
    ans = _tool(TID, {"status": "answered", "answers": [{"answer": "下载并试跑"}]})
    msgs = [{"role": "user", "content": "hi"}, _asst_ask(), ans]
    out = balance_tool_calls_for_wire(msgs)
    assert out == msgs, "adjacent answered 不应被改写"
    assert _DANGLING_TOOL_CALL_FILLER not in json.dumps(out, ensure_ascii=False)


def test_balance_genuinely_dangling_gets_filler():
    """真·悬空：全表都没有该 id 的 tool 响应 → 补占位（真实打断/未应答场景）。"""
    msgs = [_asst_ask()]  # 无任何响应
    out = balance_tool_calls_for_wire(msgs)
    assert len(out) == 2 and out[1]["role"] == "tool" and out[1]["tool_call_id"] == TID
    assert out[1]["content"] == _DANGLING_TOOL_CALL_FILLER


def test_balance_out_of_segment_answer_relocated_no_filler():
    """核心回归（14:47 现象）：answered 被中间一条无 tool_calls 的 assistant 切到段外。
    修复后必须把 answered 提前归位到 ask 之后、不补占位、不重复。"""
    wrong_reply = {"role": "assistant", "content": "问询被取消，那就不追问了"}  # 无 tool_calls
    ans = _tool(TID, {"status": "answered", "answers": [{"answer": "下载并试跑"}]})
    msgs = [_asst_ask(), wrong_reply, ans]
    out = balance_tool_calls_for_wire(msgs)
    tool_contents = [m.get("content") for m in out if m.get("role") == "tool"]
    # 1) 绝不出现「已取消/历史打断残留」占位
    assert all(c != _DANGLING_TOOL_CALL_FILLER for c in tool_contents), "段外有真实 answered 时不得补占位"
    # 2) answered 只出现一次（不与占位并存、不重复）
    assert sum('"status": "answered"' in (c or "") for c in tool_contents) == 1
    # 3) answered 归位到 ask 之后紧邻
    seq = _ids_content(out)
    assert seq[0] == ("assistant", None, None)
    assert seq[1][0] == "tool" and seq[1][1] == TID and "answered" in seq[1][2]
    # 4) 那条错误 assistant 回复仍保留（顺序后移，不丢）
    assert any(m.get("content") == "问询被取消，那就不追问了" for m in out)
    # 5) 消息不增不减（只归位）
    assert len(out) == len(msgs)


def test_balance_in_segment_separated_response_still_reordered():
    """机制2 不回归：段内被非 tool 消息夹断的响应仍提前到 assistant 之后。"""
    ismeta = {"role": "user", "content": "[isMeta skill inject]", "isMeta": True}
    ans = _tool(TID, {"status": "answered"})
    msgs = [_asst_ask(), ismeta, ans]
    out = balance_tool_calls_for_wire(msgs)
    seq = _ids_content(out)
    assert seq[0][0] == "assistant"
    assert seq[1][0] == "tool" and seq[1][1] == TID  # 响应被提前
    assert _DANGLING_TOOL_CALL_FILLER not in json.dumps(out, ensure_ascii=False)
    assert any(m.get("isMeta") for m in out)  # 夹的消息不丢


# ───────────────────────── L1: resolve_pending_interaction（ask 种类） ─────────────────────────

class _FakeRedis:
    def __init__(self, store):
        self.store = store

    def get(self, k):
        return self.store.get(k)

    def set(self, k, v, ex=None):
        self.store[k] = v

    def delete(self, k):
        self.store.pop(k, None)


def _run_resolve(aq_status, *, answers=None, request_answers=None):
    """跑一次 resolve_pending_interaction（ask_user_question kind），返回 (result, redis_store)。
    aq_status 决定 redis 里那条提问记录的 status；request_answers 是本轮请求带来的回应。"""
    U, C = "steven", "df1d151f"
    aq_key = f"aq:{U}:{C}"
    payload = {"status": aq_status, "questions": [{"question": "下不下载？"}]}
    if answers is not None:
        payload["answers"] = answers
    store = {aq_key: json.dumps(payload, ensure_ascii=False)}
    pui = {"kind": "ask_user_question", "tool_call_id": TID,
           "tool_name": "ask_user_question", "questions": [{"question": "下不下载？"}]}

    async def _exec(*a, **k):  # ask 路径用不到
        raise AssertionError("execute_tool should not be called for ask_user_question")

    result = asyncio.run(resolve_pending_interaction(
        pui, request_answers,
        user_id=U, conversation_id=C, redis_client=_FakeRedis(store),
        execute_tool_fn=_exec, tool_domains=["/tools"], client_ip="0.0.0.0", request_id="req",
        get_sensitive_review_key=lambda u, c, r: f"sr:{u}:{c}:{r}",
        get_ask_user_question_key=lambda u, c: aq_key,
    ))
    return result, store


def test_resume_pending_returns_none():
    """L1 核心回归：aq 仍 pending（用户尚未应答，续起被抢跑）→ None：续起 run 收束、不调模型
    （绝不把悬空 tool_call 暴露给 wire 兜底），挂起标记与 aq 记录保留待真正应答。"""
    result, store = _run_resolve("pending")
    assert result is None
    assert store, "未应答：aq 记录保留"


def test_resume_answered_from_redis_record():
    """happy path：aq 已 answered → answered 工具结果，并清掉已消费的 aq 记录。"""
    result, store = _run_resolve("answered", answers=[{"header": "权重下载与试跑", "answer": "下载并试跑"}])
    assert result and result.get("status") == "answered"
    assert result["answers"][0]["answer"] == "下载并试跑"
    assert not store, "已消费：aq 记录删除"


def test_resume_request_answers_take_precedence():
    """本轮请求带来的 answers（/ask/answer → 续起 run body）优先于 Redis 记录。"""
    result, _ = _run_resolve("pending", request_answers=[{"answer": "是"}])
    assert result and result["answers"] == [{"answer": "是"}]


# ─────────────── 请求时现算：resume run 首步 wire 必须含 answered（主因回归） ───────────────
# conv 2ab78437 事故：resume run 首步 wire 组装用的是 _prepare_step 在 apply_resume 注入前
# 的旧 wire 快照 → ask 悬空 → balance 补占位。现修法 = build_request 时
# 从历史现算投影，使本步 wire 含 answered，不再维护 / 重建平行快照。

from agent.llm_system.wire_prep import (  # noqa: E402
    build_llm_messages_with_read_pages_display_stripped,
)


def _answered_tool():
    return _tool(TID, {"success": True, "status": "answered",
                       "answers": [{"header": "链路验证", "answer": "正常收到"}]})


def _prestep_snapshot_before_inject():
    """模拟旧实现里 _prepare_step 在注入前拍下的 wire 快照（ask 悬空、无 answered）。"""
    pre = [{"role": "user", "content": "/verify"}, _asst_ask()]
    return [{"role": "system", "content": "SYS"}] + \
        build_llm_messages_with_read_pages_display_stripped(pre)


def test_resume_first_step_wire_contains_answered_not_filler():
    """修复后：_build_completion_kw 每次调 project_messages 现算投影。

    即使 runner 上残留一份注入前的旧快照，本步 wire 也必须来自当前投影，含 answered、无占位。
    """
    import types
    from types import SimpleNamespace as SN
    import agent.conversation_system.flops_runner as frmod
    from agent.conversation_system.flops_runner import FlopsRunner

    snapshot_before = _prestep_snapshot_before_inject()          # 旧快照（注入前，悬空）
    projected_now = [{"role": "user", "content": "/verify"}, _asst_ask(), _answered_tool()]

    patches = {
        "maybe_apply_dashscope_context_cache": lambda msgs, _m: msgs,
        "wire_assistant_messages_for_model": lambda _m, msgs, **_kwargs: msgs,
        "strip_image_url_parts_for_nonvision_model": lambda msgs, _m: msgs,
        "materialize_image_urls_as_base64_for_model": lambda msgs, _m: msgs,
        "convert_nonfirst_system_to_user_for_local_models": lambda msgs, _m: msgs,
        "write_llm_request_log": lambda **_k: None,
        "get_litellm_model_and_kwargs": lambda m: (m, {}),
        "stream_extra_kwargs_for_usage": lambda _m: {},
        "get_model_vision_capabilities": lambda _m: {},
        "thinking_kwargs_smart": lambda _m, **_k: {},
        "default_thinking_strength_for_model": lambda _m, measured=None: "off",
    }
    originals = {k: getattr(frmod, k) for k in patches}
    try:
        for k, v in patches.items():
            setattr(frmod, k, v)

        async def _project_messages(self):
            return projected_now

        async def _emit(_self, _item):
            return None

        f = FlopsRunner.__new__(FlopsRunner)
        f.model_for_user = "gpt-x"
        f.available_tools = []
        f.step = 0
        f.request_id = "r1"
        f.conversation_id = "c1"
        f.user_id = "u1"
        f.request_start_time = 0.0
        f._step_system_content = "SYS"
        f.session = SN(meta={})
        f.chat_messages = [{"role": "user", "content": "/verify"}, _asst_ask()]
        f.stale_wire_snapshot_before_answer = snapshot_before
        f.reply_rescue = None
        f.reply_rescue_attempts = 0
        f.thinking_strength_request = None
        f.mark_timing = None
        f.timing_kw_built_marked = False
        f.step_timings = None
        f._timing_step_emitted = False
        f.chat_run_id = "run1"
        f.continue_agent = False
        f.background_trigger = False
        f.runtime = SN(llm_stream_retry=None)
        f.run = SN(id="run1", stop_requested=False, interrupted=False)
        f.project_messages = types.MethodType(_project_messages, f)
        f.emit = types.MethodType(_emit, f)

        wire = asyncio.run(FlopsRunner._build_completion_kw(f, context_prepared=True))["messages"]
    finally:
        for k, v in originals.items():
            setattr(frmod, k, v)

    tool_contents = [m.get("content") for m in wire if m.get("role") == "tool"]
    assert any('"status": "answered"' in (c or "") for c in tool_contents), \
        "现算投影后首步 wire 必须含 answered（不能还是悬空）"
    assert all(c != _DANGLING_TOOL_CALL_FILLER for c in tool_contents), "现算投影后不得再补占位"
    assert wire and wire[0].get("role") == "system", "system 段必须保留"


def test_without_rebuild_stale_snapshot_would_yield_filler_negative_control():
    """负对照：不调用重建（即修复前行为）时，旧快照里 ask 悬空 → balance 必然补占位。
    钉住 bug 边界，证明修复确有必要、且正是重建这一步消除了占位。"""
    stale = _prestep_snapshot_before_inject()
    wire = balance_tool_calls_for_wire(stale)
    tool_contents = [m.get("content") for m in wire if m.get("role") == "tool"]
    assert any(c == _DANGLING_TOOL_CALL_FILLER for c in tool_contents), \
        "未重建的旧快照应暴露悬空→占位（这正是被修复的 bug）"


# ─────────────── 占位文案中性化：不得含 cancelled 误导形态 ───────────────

def test_filler_wording_is_neutral_not_cancelled():
    """占位文案不得再是 cancelled/已取消/历史打断残留 形态，避免模型误读为「问询已取消」。"""
    assert "cancelled" not in _DANGLING_TOOL_CALL_FILLER
    assert "取消" not in _DANGLING_TOOL_CALL_FILLER
    assert "历史打断残留" not in _DANGLING_TOOL_CALL_FILLER
    obj = json.loads(_DANGLING_TOOL_CALL_FILLER)
    assert obj.get("status") == "pending", "占位应表达 pending/尚未就绪"
    assert "note" in obj and ("尚未" in obj["note"] or "请勿" in obj["note"]), "应显式提示别据此假设取消"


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
