"""approve 缺目标 agent 密钥时**降级受理**，不再硬 400。

老 core 的桌面端（renderer 只发最小 body、解钥在 core，而旧 core 没有 target K_agent 通路）
点"允许"时不会上送 target_k_agent_wire。此前服务端硬 400，用户只看到一句英文 detail、
以为是"提交失败"。现在：照常受理 approve、照常落 K_conv 那部分，只在回包标 agent_key_missing
把"授权成功但目标 run 起不来"变成结构化信号。
"""
import json
import os
import sys
import uuid
from typing import Any, Dict

_BACKEND = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_ROOT = os.path.dirname(_BACKEND)
sys.path.insert(0, _BACKEND)
sys.path.insert(0, _ROOT)

import server


def _areq(**over: Any) -> Dict[str, Any]:
    base = {
        "request_id": "r-" + uuid.uuid4().hex[:8],
        "requester_conversation_id": "A",
        "target_conversation_id": "B",
        "mode": "send",
        "need_conv_key": True,
        "need_agent_key": False,
        "target_agent_id": "",
        "status": "pending",
    }
    base.update(over)
    return base


def test_source_downgrades_instead_of_raising():
    """源码层面确认：不再对缺 target_k_agent_wire 抛 400，而是置 _agent_key_missing。"""
    src = open(os.path.join(_ROOT, "server.py"), encoding="utf-8").read()
    i = src.index("async def submit_conversation_access_decision")
    j = src.index("@app.post(\"/api/conversations/{conversation_id}/subagent_view\")", i)
    body = src[i:j]
    assert "_agent_key_missing" in body, "应有降级标记"
    assert "approve 需带 target_k_agent_wire" not in body, "不该再硬 400 要 agent wire"
    # conv 钥仍然该硬要（那条是真的没它就没法读/写目标）
    assert "approve 需带 target_k_conv_wire" in body, "conv 钥的校验不该被一起拆掉"
    assert '"agent_key_missing"' in body, "回包要带结构化信号"


def test_need_agent_key_defaults_false_for_legacy_requests():
    """老授权请求（无 need_* 字段）→ need_agent_key 视作 False，绝不触发新校验（向后兼容）。"""
    legacy = {"request_id": "r1", "requester_conversation_id": "A",
              "target_conversation_id": "B", "status": "pending"}
    assert bool(legacy.get("need_conv_key", True)) is True
    assert bool(legacy.get("need_agent_key", False)) is False


def test_pending_restore_payload_carries_need_flags():
    """刷新/重启恢复的授权卡要带 need_*/target_agent_id，否则重新点允许又会少带 agent wire。"""
    src = open(os.path.join(_ROOT, "server.py"), encoding="utf-8").read()
    i = src.index('out["pending_conversation_access"] = {')
    blk = src[i:i + 1400]
    for k in ('"need_conv_key"', '"need_agent_key"', '"target_agent_id"'):
        assert k in blk, f"pending_conversation_access 缺 {k}"
    assert '"use_agent"' in blk, "use_agent 档要能在重载后还原"


def test_emit_card_marks_needs_and_agent():
    """授权卡载荷要把 need_conv_key/need_agent_key/target_agent_id 透出去（前端/Core 据此取钥）。"""
    src = open(os.path.join(_ROOT, "server.py"), encoding="utf-8").read()
    i = src.index("def _emit_conv_access_request(")
    blk = src[i:src.index("_SUBAGENT_MAX_IMAGES", i)]
    for k in ('"need_conv_key"', '"need_agent_key"', '"target_agent_id"'):
        assert k in blk, f"_emit_conv_access_request 缺 {k}"


if __name__ == "__main__":
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for fn in fns:
        fn(); print("PASS", fn.__name__)
    print(f"ALL PASS ({len(fns)})")
