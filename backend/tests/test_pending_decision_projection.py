"""P0：归一化待决策出口 pending_decision（与四个旧 pending_* 并存）。

挂起的底座早已统一（内核单槽 marker + kind + apply_resume 统一续跑），但对外是四套形状各异的
键 / 路径 / 载荷，于是每个新前端都要把四类各实现一遍 —— CLI 实现了 0 类。本测锁住归一化出口的
契约：kind / request_id / prompt / options / needs / submit 四类各自正确，且不动旧键。
"""
import os
import sys
from typing import Any, Dict

_BACKEND = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_ROOT = os.path.dirname(_BACKEND)
sys.path.insert(0, _BACKEND)
sys.path.insert(0, _ROOT)

import server

CID = "conv-abc"


def _b(kind: str, detail: Dict[str, Any]) -> Dict[str, Any]:
    out = server._build_pending_decision(kind, CID, detail)
    assert out is not None, f"{kind} 应能归一化"
    return out


# ── 四类各自的归一化 ────────────────────────────────────────────────────────

def test_sensitive_review_normalizes():
    d = _b("sensitive_review", {
        "review_id": "rv1", "tool_call_id": "tc1", "tool_name": "local_exec_command",
        "command": "rm -rf /tmp/x", "cwd": "/tmp",
        "review": {"decision": "warn", "reason": "删除目录不可撤回"},
    })
    assert d["kind"] == "sensitive_review"
    assert d["request_id"] == "rv1", "review_id 要归一进 request_id"
    assert "高风险" in d["prompt"] and "rm -rf /tmp/x" in d["prompt"]
    assert "删除目录不可撤回" in d["prompt"], "检察员判断要进 prompt"
    assert [o["value"] for o in d["options"]] == ["approve", "reject"]
    assert d["needs"] == [], "safety 不需要客户端自备材料 → headless 可自助"
    assert d["submit"] == {"path": f"/api/conversations/{CID}/safety/decision", "method": "POST"}


def test_ask_single_question_exposes_options():
    d = _b("ask_user_question", {
        "tool_call_id": "tc2", "tool_name": "ask_user_question",
        "questions": [{"header": "选个方案", "question": "用哪个？",
                       "options": [{"label": "方案A"}, {"label": "方案B"}]}],
    })
    assert d["kind"] == "ask_user_question"
    assert "用哪个？" in d["prompt"]
    assert [o["label"] for o in d["options"]] == ["方案A", "方案B"], "单题应把选项摊出来给 CLI"
    assert d["needs"] == []
    assert d["submit"]["path"].endswith("/ask/answer")


def test_ask_multi_question_defers_to_detail():
    d = _b("ask_user_question", {
        "tool_call_id": "tc3", "tool_name": "ask_user_question",
        "questions": [{"question": "Q1"}, {"question": "Q2"}],
    })
    assert "2 个问题" in d["prompt"]
    assert d["options"] == [], "多题不摊选项，交给 detail.questions"
    assert len(d["detail"]["questions"]) == 2


def test_titles_authorization_needs_titles():
    d = _b("titles_authorization", {
        "request_id": "tr1", "tool_call_id": "tc4", "tool_name": "list_conversations",
        "target_ids": ["a", "b", "c"], "count": 3,
    })
    assert d["request_id"] == "tr1"
    assert "3 个" in d["prompt"] and "只给标题" in d["prompt"]
    assert d["needs"] == ["titles"], "标题明文要客户端解"
    assert d["submit"]["path"].endswith("/access/titles_decision")


def test_conversation_access_needs_reflect_keys():
    """needs 要忠实反映本次要哪几把钥（这正是上几轮 400 的根因处）。"""
    read_only = _b("conversation_access", {
        "request_id": "ar1", "tool_call_id": "tc5", "tool_name": "subagent_get_session",
        "target_conversation_id": "conv-B", "action": "read", "reason": "要看它的结论",
        "need_conv_key": True, "need_agent_key": False,
    })
    assert read_only["needs"] == ["target_k_conv"]
    assert "读取" in read_only["prompt"] and "conv-B" in read_only["prompt"]
    assert "要看它的结论" in read_only["prompt"]
    assert read_only["options"][0]["label"] == "允许本次读取"

    both = _b("conversation_access", {
        "request_id": "ar2", "tool_call_id": "tc6", "tool_name": "subagent_continue",
        "target_conversation_id": "conv-C", "action": "send",
        "need_conv_key": True, "need_agent_key": True,
    })
    assert both["needs"] == ["target_k_conv", "target_k_agent"]
    assert both["options"][0]["label"] == "允许本次发送"

    agent_only = _b("conversation_access", {
        "request_id": "ar3", "tool_call_id": "tc7", "tool_name": "subagent_start",
        "target_conversation_id": "", "action": "use_agent",
        "need_conv_key": False, "need_agent_key": True,
    })
    assert agent_only["needs"] == ["target_k_agent"], "use_agent 档只要 agent 钥"
    assert agent_only["options"][0]["label"] == "允许使用该 agent"


def test_unknown_kind_returns_none():
    assert server._build_pending_decision("nope", CID, {}) is None


def test_core_autofills_contract_is_explicit():
    """needs 只约束直连端；经 core 的 CLI/桌面端由 core 补齐 —— 这条契约要显式写在载荷里。"""
    d = _b("conversation_access", {"request_id": "x", "need_conv_key": True})
    assert d["core_autofills_needs"] is True


def test_submit_paths_cover_all_four_kinds():
    assert set(server._PENDING_DECISION_SUBMIT) == {
        "sensitive_review", "ask_user_question",
        "titles_authorization", "conversation_access",
    }, "四类必须全覆盖，新增第五类时这里会先红"


def test_projection_derives_from_legacy_key_without_extra_read():
    """归一化出口是从旧键派生的 —— 源码层面确认没有重复读 redis、也没动旧键。"""
    src = open(os.path.join(_ROOT, "server.py"), encoding="utf-8").read()
    i = src.index("def _project_pending_interaction")
    j = src.index("from agent.tools.executor_memory import", i)
    body = src[i:j]
    assert 'out["pending_decision"]' in body
    assert "_build_pending_decision(kind, conversation_id" in body
    for legacy in ("pending_safety_review", "pending_ask_user_question",
                   "pending_titles_authorization", "pending_conversation_access"):
        assert f'out["{legacy}"]' in body, f"旧键 {legacy} 不得被移除"


if __name__ == "__main__":
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for fn in fns:
        fn(); print("PASS", fn.__name__)
    print(f"ALL PASS ({len(fns)})")
