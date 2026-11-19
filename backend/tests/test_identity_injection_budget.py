"""Window-scaled SOUL / MEMORY / MEMORY_RECENT injection (isolated Redis from root conftest)."""
import asyncio
import json
import unicodedata
from types import SimpleNamespace
from uuid import uuid4

import pytest
import redis

from agent.conversation_system.flops_memory import FlopsAgent, FlopsMemory
from agent.identity_system import storage
from agent.llm_system.prompts import (
    clip_injection_middle,
    identity_injection_limits,
    memory_injection_retrieval_hint,
    safe_cut_index,
)
from agent.tools import memory_recall
from agent.tools.output_truncate import MAX_TOOL_OUTPUT_LENGTH
from infra import redis_clients


@pytest.mark.parametrize("window, expected", [
    (2_000_000, (32_000, 32_000, 32_000)),
    (1_000_000, (32_000, 32_000, 32_000)),
    (500_000, (16_000, 16_000, 16_000)),
    (250_000, (8_000, 8_000, 8_000)),
    (128_000, (4_096, 4_096, 4_096)),
    (200_000, (6_400, 6_400, 6_400)),   # FLOPS_RING_MODEL_MAX_INPUT_TOKENS_DEFAULT fallback
])
def test_limits_scale_with_window(window, expected):
    limits = identity_injection_limits(window)
    assert (limits.soul, limits.memory_long, limits.memory_recent) == expected


def test_short_text_is_untouched_and_long_text_keeps_head_and_tail_within_cap():
    assert clip_injection_middle("短文本", 100, original_chars=3, retrieval_hint="H") == "短文本"
    text = "".join(f"第{i}段内容。" for i in range(5_000))
    hint = memory_injection_retrieval_hint("default", "MEMORY.md")
    out = clip_injection_middle(text, 4_000, original_chars=len(text), retrieval_hint=hint)
    assert len(out) <= 4_000
    head, rest = out.split("……【", 1)
    marker, tail = rest.split("】……", 1)
    head, tail = head.rstrip("\n"), tail.lstrip("\n")
    assert text.startswith(head) and text.endswith(tail)
    assert abs(len(head) - len(tail)) <= 1
    kept = len(head) + len(tail)
    assert f"存储原文 {len(text)} 字符" in marker
    assert f"共 {kept} 字符" in marker and f"省略中间 {len(text) - kept} 字符" in marker
    assert 'memory_recall 并只传 url="flops-memory://default/MEMORY.md"' in marker


def test_cap_too_small_for_fragments_keeps_only_the_note():
    out = clip_injection_middle("x" * 5_000, 40, original_chars=5_000, retrieval_hint="完整内容见 H。")
    assert len(out) <= 40 and "完整内容见 H。" in out and "x" not in out


def _assert_no_broken_cluster(original: str, head: str, tail: str) -> None:
    if head:
        assert head[-1] != "‍"
    if tail:
        first = tail[0]
        assert unicodedata.combining(first) == 0 and not (0xFE00 <= ord(first) <= 0xFE0F)
        assert not (0x1F3FB <= ord(first) <= 0x1F3FF)
    # Flags are pairs of regional indicators: an even run must remain even on each side.
    for part in (head, tail):
        run = 0
        for ch in part:
            if 0x1F1E6 <= ord(ch) <= 0x1F1FF:
                run += 1
        assert run % 2 == 0
    assert original.startswith(head) and original.endswith(tail)


@pytest.mark.parametrize("unit", [
    "👨‍👩‍👧‍👦",     # ZWJ family
    "é",                        # combining acute
    "🇨🇳",                            # flag (regional indicator pair)
    "👍🏽",                            # skin tone modifier
    "❤️",                        # variation selector
    "\r\n",
])
def test_cuts_land_on_grapheme_boundaries(unit):
    text = unit * 3_000
    for cap in range(300, 340):
        out = clip_injection_middle(text, cap, original_chars=len(text), retrieval_hint="H")
        assert len(out) <= cap
        head, _, rest = out.partition("\n\n……【")
        tail = rest.split("】……\n\n", 1)[1]
        _assert_no_broken_cluster(text, head, tail)
        assert len(head) % len(unit) == 0 and len(tail) % len(unit) == 0


def test_safe_cut_index_moves_only_in_the_requested_direction():
    text = "ab👨‍👩cd"
    zwj = text.index("‍")
    assert safe_cut_index(text, zwj, toward_start=True) < zwj
    assert safe_cut_index(text, zwj + 1, toward_start=False) > zwj + 1


@pytest.fixture
def agent_store(monkeypatch):
    r = redis.Redis(decode_responses=True)
    monkeypatch.setattr(redis_clients, "redis_client_user", r)
    uid, aid = "identity-budget-" + uuid4().hex[:8], "default"

    def put(*, soul="你是测试助手。", long="", recent=""):
        storage.set_agentf_text(r, uid, f"{aid}/SOUL.md", soul)
        if long:
            storage.set_agentf_text(r, uid, f"{aid}/MEMORY.md", long)
        if recent:
            storage.set_agentf_text(r, uid, f"{aid}/MEMORY_RECENT.md", recent)

    return SimpleNamespace(r=r, uid=uid, aid=aid, put=put)


def _paragraphs(prefix, count, size=180):
    return "\n\n".join(f"{prefix}{i:04d}：" + "记" * size for i in range(count))


def test_memory_section_is_capped_per_window_and_storage_is_unchanged(agent_store):
    long = _paragraphs("长期", 160)[:32_000]
    recent = _paragraphs("近期", 180)[:32_000]
    agent_store.put(long=long, recent=recent)
    raw_before = agent_store.r.get(f"agent:{agent_store.uid}:{agent_store.aid}")

    full = storage.get_agent_memory_system_section_text(agent_store.r, agent_store.uid, agent_store.aid,
                                                         window_tokens=1_000_000)
    assert "未注入" not in full and long.strip() in full and recent.strip() in full

    quarter = storage.get_agent_memory_system_section_text(agent_store.r, agent_store.uid, agent_store.aid,
                                                            window_tokens=250_000)
    assert "flops-memory://default/MEMORY.md" in quarter
    assert "flops-memory://default/MEMORY_RECENT.md" in quarter
    # Each layer's injected body (with its note) respects 8000 characters each.
    long_block = quarter.split("】\n", 1)[1].split("\n\n【你最近的经历", 1)[0]
    recent_block = quarter.split("【你最近的经历与延续中的事项", 1)[1].split("】\n", 1)[1].split("\n\n非常重要", 1)[0]
    assert len(long_block) <= 8_000 and len(recent_block) <= 8_000
    assert agent_store.r.get(f"agent:{agent_store.uid}:{agent_store.aid}") == raw_before
    # Legacy (no window) callers keep the uncapped behaviour.
    assert storage.get_agent_memory_system_section_text(agent_store.r, agent_store.uid, agent_store.aid) == full


def test_dedupe_uses_the_injected_text_not_the_omitted_middle(agent_store):
    long_units = [f"长期段落{i:03d}：" + "甲乙丙丁" * 40 for i in range(60)]
    long = "\n\n".join(long_units)
    head_dup = long_units[0]             # stays visible in the clipped long memory
    middle_dup = long_units[30]          # falls into the omitted middle
    recent = "\n\n".join([head_dup, middle_dup, "近期独有的一段内容，用来确认近期层仍然注入。" * 3])
    agent_store.put(long=long, recent=recent)
    out = storage.get_agent_memory_system_section_text(agent_store.r, agent_store.uid, agent_store.aid,
                                                        window_tokens=250_000)
    recent_part = out.split("【你最近的经历与延续中的事项", 1)[1]
    assert middle_dup in recent_part      # only copy the model can see
    assert head_dup not in recent_part    # already visible in long memory


def test_soul_is_capped_with_an_honest_hint_and_memory_dedupes_against_visible_soul(agent_store):
    soul_units = [f"人设第{i:03d}条：" + "温和坦诚耐心" * 30 for i in range(100)]
    soul = "\n\n".join(soul_units)[:32_000]
    omitted_unit = soul_units[50]
    agent_store.put(soul=soul, long=omitted_unit + "\n\n长期独有记忆。" * 2)
    session = SimpleNamespace(owner_id=agent_store.uid, meta={"bound_agent_id": agent_store.aid})
    persona = asyncio.run(FlopsAgent(memory=FlopsMemory()).persona(session, agent_id=agent_store.aid,
                                                                  window_tokens=250_000))
    note = persona.split("【中段未注入", 1)[1].split("】", 1)[0]
    assert "对话中没有读取完整人设的工具" in note and "memory_recall" not in note
    assert omitted_unit not in persona
    mem = asyncio.run(FlopsMemory().recall(session, agent_id=agent_store.aid, window_tokens=250_000))
    assert omitted_unit in mem            # not deduped away: the persona copy was not injected
    full_persona = asyncio.run(FlopsAgent(memory=FlopsMemory()).persona(session, agent_id=agent_store.aid,
                                                                       window_tokens=1_000_000))
    assert soul.strip() in full_persona and "未注入" not in full_persona


def test_runner_window_follows_the_current_step_model(monkeypatch):
    from agent.conversation_system import flops_runner

    windows = {"m-small": 128_000, "m-large": 1_000_000}
    monkeypatch.setattr(flops_runner, "model_max_input_tokens_for", lambda mid: windows.get(mid or "", 200_000))
    runner = flops_runner.FlopsRunner.__new__(flops_runner.FlopsRunner)
    current = {"model": "m-large"}
    monkeypatch.setattr(runner, "_run_model", lambda: current["model"], raising=False)
    assert runner._identity_window_tokens() == 1_000_000
    current["model"] = "m-small"          # model switched: next system build uses the new window
    assert runner._identity_window_tokens() == 128_000
    current["model"] = ""                 # unknown model: same fallback as the compaction budget
    assert runner._identity_window_tokens() == 200_000


def test_memory_recall_url_pages_long_memory_without_loss():
    body = ("长期记忆内容👨‍👩‍👧" * 2_000)[:32_000]
    pieces, offset, calls = [], 0, 0

    def build(chunk, start, next_offset):
        return {"success": True, "result": {"memory_direct": {"text": chunk, "offset": start,
                                                              "next_offset": next_offset}}}

    while True:
        calls += 1
        res = memory_recall._page_direct_body(body, offset, build)
        assert len(json.dumps(res, ensure_ascii=False)) <= MAX_TOOL_OUTPUT_LENGTH
        direct = res["result"]["memory_direct"]
        assert direct["offset"] == offset
        pieces.append(direct["text"])
        if direct["next_offset"] is None:
            break
        assert not direct["text"].endswith("‍")
        offset = direct["next_offset"]
    assert "".join(pieces) == body and calls >= 2
    small = memory_recall._page_direct_body("短", 0, build)
    assert small["result"]["memory_direct"] == {"text": "短", "offset": 0, "next_offset": None}


def test_memory_recall_url_mode_end_to_end(agent_store):
    long = _paragraphs("长期", 160)[:32_000]
    agent_store.put(long=long)
    texts, offset = [], 0
    while True:
        res = asyncio.run(memory_recall.memory_recall_handler(
            url=f"flops-memory://{agent_store.aid}/MEMORY.md", offset=offset, user_id=agent_store.uid,
            conversation_id="tool-test", main_model_id="", redis_client=agent_store.r,
            bound_agent_id_override=agent_store.aid))
        assert res["success"] is True and "preview" not in res
        direct = res["result"]["memory_direct"]
        assert direct["total_chars"] == len(long.strip())
        texts.append(direct["text"])
        if direct["next_offset"] is None:
            break
        offset = direct["next_offset"]
    assert "".join(texts) == long.strip()
    bad = asyncio.run(memory_recall.memory_recall_handler(
        url=f"flops-memory://{agent_store.aid}/MEMORY.md", offset=10**9, user_id=agent_store.uid,
        conversation_id="tool-test", main_model_id="", redis_client=agent_store.r,
        bound_agent_id_override=agent_store.aid))
    assert bad["success"] is False and "offset" in bad["error"]

def test_recent_memory_storage_limit_and_server_tool_pagination(agent_store, monkeypatch):
    import server

    monkeypatch.setattr(server, "redis_client_user", agent_store.r)
    monkeypatch.setattr(server, "get_conversation_model", lambda *args, **kwargs: "")
    body = _paragraphs("近期", 200)[:32_000]
    agent_store.put(recent=body)
    with pytest.raises(ValueError, match="32000"):
        agent_store.put(recent=body + "字")

    ctx = SimpleNamespace(user_id=agent_store.uid, conversation_id="tool-test")
    offset = 0
    pieces = []
    while offset is not None:
        response = asyncio.run(server._u_memory_recall({
            "url": "flops-memory://default/MEMORY_RECENT.md",
            "offset": offset,
            "_test_bound_agent_id": agent_store.aid,
        }, ctx))
        assert response["success"] and "preview" not in response
        page = response["result"]["memory_direct"]
        assert page["offset"] == offset
        pieces.append(page["text"])
        offset = page["next_offset"]
    assert len(pieces) > 1 and "".join(pieces) == body.strip()
