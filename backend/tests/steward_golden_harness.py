"""记忆管理员（memory_system.steward）行为基准 —— steward 换框架循环前的对拍锚。

steward 跑在回合后的后台，chat 双点 golden 覆盖不到；本 harness 单独立基准：
- 脚本化 litellm.completion（逐调用回放固定响应；耗尽即抛，防旁路真调用）；
- 独立临时 Redis（db=7 测试用户/agent，运行结束清理）；
- 行为轨迹 = memstew 日志（本就逐 turn 记录 phase/tool_call/args/result）归一化
  + agent 记录终态 JSON（掩时间戳）。

用法：
  python3 backend/tests/steward_golden_harness.py          # 录制
  python3 backend/tests/steward_golden_harness.py --check  # 对拍
"""
import argparse
import json
import os
import re
import sys
from pathlib import Path
from types import SimpleNamespace as SN

os.environ.setdefault("FLOPS_MEMORY_STEWARD", "1")

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(_HERE, ".."))
sys.path.insert(0, os.path.join(_HERE, "..", ".."))
sys.path.insert(0, os.path.join(_HERE, "..", "flops_agent", "src"))

GOLDEN_DIR = Path(_HERE) / "golden" / "steward"
UID = "steward_golden_test"
AID = "stewgold_agent"
TODAY = "2026-01-01"


def _resp(content=None, tool_calls=None):
    return SN(choices=[SN(message=SN(role="assistant", content=content, tool_calls=tool_calls),
                          finish_reason="stop")])


def _tc(i, name, args):
    return SN(id=f"tc_{i}", type="function",
              function=SN(name=name, arguments=json.dumps(args, ensure_ascii=False)))


class _ScriptedCompletion:
    def __init__(self, scripts):
        self._scripts = list(scripts)
        self._i = 0

    def __call__(self, **kw):
        if self._i >= len(self._scripts):
            raise AssertionError(f"scripted completion exhausted at call #{self._i + 1}")
        r = self._scripts[self._i]
        self._i += 1
        return r


SCENARIOS = {
    # 1) 四阶段全走：印象 → day 读+写 → recent 写 → long 读+写（含一响应多工具调用）
    "four_phase_full": {
        "phases": ["conversation", "day", "recent", "long"],
        "scripts": [
            _resp(tool_calls=[
                _tc(1, "update_conversation_impression",
                    {"conversation_impression_markdown": "- 用户在调试重构，偏好中文注释"}),
                _tc(2, "memory_steward_done", {}),
            ]),
            _resp(tool_calls=[_tc(3, "memory_read_file", {"target": "day"})]),
            _resp(tool_calls=[
                _tc(4, "memory_apply_edit",
                    {"target": "day", "old_string": "", "new_string": "- 完成了 steward 基准"}),
                _tc(5, "memory_steward_done", {}),
            ]),
            _resp(tool_calls=[
                _tc(6, "memory_apply_edit",
                    {"target": "recent", "old_string": "", "new_string": "- 本周在做内核统一"}),
                _tc(7, "memory_steward_done", {}),
            ]),
            _resp(tool_calls=[_tc(8, "memory_read_file", {"target": "long"})]),
            _resp(tool_calls=[
                _tc(9, "memory_apply_edit",
                    {"target": "long", "old_string": "", "new_string": "- 长期：用户是 Flops 作者"}),
                _tc(10, "memory_steward_done", {}),
            ]),
        ],
    },
    # 2) 白名单守卫：conversation 步碰文件被拒；day 步写 long 被拒；随后各自收尾
    "guard_refusals": {
        "phases": ["conversation", "day"],
        "scripts": [
            _resp(tool_calls=[_tc(1, "memory_read_file", {"target": "day"})]),
            _resp(tool_calls=[
                _tc(2, "update_conversation_impression",
                    {"conversation_impression_markdown": "- 印象"}),
                _tc(3, "memory_steward_done", {}),
            ]),
            _resp(tool_calls=[
                _tc(4, "memory_apply_edit",
                    {"target": "long", "old_string": "", "new_string": "越权写"}),
            ]),
            _resp(tool_calls=[_tc(5, "memory_steward_done", {})]),
        ],
    },
    # 3) 无工具轮：nudge 一次后仍无 → 阶段无 done 结束（WARNING 路径）
    "nudge_then_stop": {
        "phases": ["day"],
        "scripts": [
            _resp(content="我觉得没什么可写的。"),
            _resp(content="确实没有。"),
        ],
    },
}


_TS = re.compile(
    r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})?"
)


def _normalize_trace(text: str) -> str:
    out = _TS.sub("<T>", text)
    return out


def _mask(obj):
    if isinstance(obj, dict):
        return {k: ("<T>" if re.match(r".*(_at|timestamp|date)$", str(k)) else _mask(v))
                for k, v in obj.items()}
    if isinstance(obj, list):
        return [_mask(v) for v in obj]
    if isinstance(obj, str) and _TS.search(obj):
        return _TS.sub("<T>", obj)
    return obj


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true")
    args = ap.parse_args()

    import redis as _redis
    from subsystems.user_system import user_apis as _uapis
    r = _redis.Redis(host=_uapis.REDIS_HOST, port=_uapis.REDIS_PORT,
                     db=_uapis.REDIS_USER_DB, decode_responses=False)

    import agent.memory_system.steward as steward_mod
    from agent.identity_system.storage import _agent_record_key
    # 模型解析与 completion 全打桩：零真实外呼、零配置依赖
    steward_mod.get_litellm_model_and_kwargs = lambda m: (m, {})
    steward_mod.parse_usage_from_chunk_or_response = lambda resp: None

    GOLDEN_DIR.mkdir(parents=True, exist_ok=True)
    failures = []
    for name, spec in SCENARIOS.items():
        cid = f"stewgold_{name}"
        r.delete(_agent_record_key(UID, AID))
        log_path = steward_mod.memstew_log_file_path(UID, cid)
        try:
            os.remove(log_path)
        except FileNotFoundError:
            pass

        steward_mod.litellm = SN(completion=_ScriptedCompletion(spec["scripts"]))
        usage, applied = steward_mod.run_memory_steward_after_turn_sync(
            r, UID, AID,
            [{"role": "user", "content": "基准输入"}, {"role": "assistant", "content": "基准回复"}],
            "deepseek:deepseek-chat",
            "REQID", 0.0, lambda t: "+0.0s", TODAY, cid,
            requested_phases=spec["phases"],
        )

        trace = _normalize_trace(Path(log_path).read_text(encoding="utf-8"))
        raw = r.get(_agent_record_key(UID, AID))
        state = _mask(json.loads(raw)) if raw else None
        blob = json.dumps(
            {"applied": applied, "state": state}, ensure_ascii=False, indent=1, sort_keys=True
        )

        tp = GOLDEN_DIR / f"{name}.trace.txt"
        sp = GOLDEN_DIR / f"{name}.state.json"
        if args.check:
            ok = tp.read_text(encoding="utf-8") == trace and sp.read_text(encoding="utf-8") == blob
            if not ok:
                failures.append(name)
                (GOLDEN_DIR / f"{name}.trace.txt.produced").write_text(trace, encoding="utf-8")
                (GOLDEN_DIR / f"{name}.state.json.produced").write_text(blob, encoding="utf-8")
            print(f"  [{name}] {'OK' if ok else 'DRIFT'} (applied={applied})")
        else:
            tp.write_text(trace, encoding="utf-8")
            sp.write_text(blob, encoding="utf-8")
            print(f"  [{name}] captured (applied={applied})")

    if failures:
        print("FAILURES:", failures)
        sys.exit(1)
    print("CHECK PASSED" if args.check else "CAPTURE DONE")


if __name__ == "__main__":
    from scripts.test_sandbox import TestSandbox
    with TestSandbox():
        main()
