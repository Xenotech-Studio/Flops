"""Server-side golden harness — 锁定 chat_v2 的 SSE 协议契约。

原为 flip（内联循环 → AgentLoop.run()）的字节级护栏；内联老路径已于 2026-07-21
删除后，这批 golden 转为**前后端 SSE 协议的长期回归网**：任何人改帧格式、工具
分发顺序、timing 埋点、收尾整形，跑一次 ``--check`` 就知道有没有误伤前端契约。

* 录制：in-process 驱动真实 ``/api/conversations/{cid}/chat_v2`` 请求（真 Redis、
  真产品中间件），LLM 打桩为脚本化 chunk 流。录制点是
  ``_sse_serialize(generate_response())`` —— coalescer / 订阅层不动，所以在这层
  tee 到的帧序列就是前端实际会收到的东西。
* 对比：改动后重录，与已存 golden 归一化后 diff（``normalize_frames``）。
  有差异 = 要么是 bug，要么是有意变更（那就得能解释清楚，并显式重录 golden）。

产物（backend/tests/golden/server/）：
  <scenario>.frames.txt        归一化后的帧流（golden，diff 用这份）
  <scenario>.frames.raw.txt    原始帧流（含易变值，调试用，不参与断言）
  inventory.json               全场景帧型盘点（type → 出现次数）

用法（只在服务器上跑；本地沙箱 import server 会失败）：
  python3 backend/tests/server_golden_harness.py            # 录制全部场景
  python3 backend/tests/server_golden_harness.py --check    # 与已有 golden 对比（flip 用）
  python3 backend/tests/server_golden_harness.py --scenario plain_text

安全设计：SQLite 与 Redis 均为临时独立实例，测试专用用户（golden_harness_test）；
FLOPS_MEMORY_STEWARD=0 + 标题 agent 打桩，测试进程内零真实 LLM 调用；
每场景新建一个会话，运行结束清理临时数据库。
"""
import argparse
import asyncio
import json
import os
import re
import sys
from types import SimpleNamespace as SN

# 必须在 import server 之前：关掉会在后台打真 LLM 的记忆管家
os.environ["FLOPS_MEMORY_STEWARD"] = "0"

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(_HERE, ".."))          # backend/
sys.path.insert(0, os.path.join(_HERE, "..", ".."))    # repo root (server.py)
# stream_chunks imports the framework before server.py can select the pinned copy.
sys.path.insert(0, os.path.join(_HERE, "..", "flops_agent", "src"))

from agent.llm_system.stream_chunks import openai_chunk_to_stream_chunks  # noqa: E402

GOLDEN_DIR = os.path.join(_HERE, "golden", "server")
TEST_USER = "golden_harness_test"
DEVICE_ID = "golden-harness-dev"

# Pin the deterministic golden-contract flags in-memory before importing server /
# tool_defs / compress so host-specific config.py overrides (e.g. unset
# SUSPEND_RESUME_USER_INPUT causing ask_suspend to block in-place, or stale
# FLOPS_TOK_* overrides shifting context_token_estimate_v1) never cause false
# hangs or cross-machine DRIFT.
_GOLDEN_CONFIG_DEFAULTS = {
    "SUSPEND_RESUME_USER_INPUT": True,
    "FLOPS_TOK_CJK_CHARS_PER_TOKEN": 1.5,
    "FLOPS_TOK_LATIN_CHARS_PER_TOKEN": 4.0,
    "FLOPS_TOK_IMAGE_TOKENS": 1500,
    "FLOPS_TOK_SAFETY_MARGIN": 1.25,
    "FLOPS_TOK_GLOBAL_CALIBRATION": 1.0,
    "FLOPS_CONTEXT_COMPRESS_ENABLED": True,
}


def _pin_golden_config():
    """Apply deterministic golden-contract flags onto ``config`` in-memory."""
    from types import ModuleType
    try:
        import config as _cfg
    except ModuleNotFoundError:
        _cfg = ModuleType("config")
        sys.modules["config"] = _cfg
    prev = {}
    for key, value in _GOLDEN_CONFIG_DEFAULTS.items():
        prev[key] = _cfg.__dict__.get(key, None) if key in _cfg.__dict__ else _UNSET_CFG
        setattr(_cfg, key, value)
    # If tool_defs / flops_runner were already imported earlier in this process,
    # synchronize their module-level SUSPEND_RESUME_USER_INPUT binding as well.
    for mod_name in ("agent.tools.tool_defs", "agent.conversation_system.flops_runner"):
        mod = sys.modules.get(mod_name)
        if mod is not None and hasattr(mod, "SUSPEND_RESUME_USER_INPUT"):
            setattr(mod, "SUSPEND_RESUME_USER_INPUT", True)
    return _cfg, prev


_UNSET_CFG = object()


def _restore_golden_config(cfg, prev):
    for key, old in prev.items():
        if old is _UNSET_CFG:
            cfg.__dict__.pop(key, None)
        else:
            setattr(cfg, key, old)


# ── 脚本化 LLM ───────────────────────────────────────────────────────────────

def _chunk(**delta):
    """一个 litellm 鸭子 chunk 的最小形状（finish_reason/usage 均为 None 兜底）。"""
    return SN(choices=[SN(delta=SN(**{
        "content": None, "reasoning_content": None, "tool_calls": None, **delta
    }), finish_reason=None, index=0)], usage=None, model="scripted")


def _tc(index=0, id=None, name=None, arguments=None):
    return SN(index=index, id=id, type="function",
              function=SN(name=name, arguments=arguments))


class _ScriptedLLM:
    """按 step 回放固定 chunk 列表；被叫超过脚本数直接抛错（防旁路真调用）。

    step 形态：
      [chunk, ...]           正常流；列表项若为 dict 标记则执行副作用不产出 chunk：
                             {"__cancel__": True} = 给当前会话设取消标记（模拟流中用户点停）
      {"raise": "msg"}       acompletion 直接抛 RuntimeError（模拟供应商错误）
    """

    def __init__(self, scripts):
        self._scripts = scripts
        self._i = 0
        self.run_ctx = {}  # harness 每请求前填 {server, user_id, conversation_id}

    async def acompletion(self, **kw):
        if self._i >= len(self._scripts):
            raise AssertionError(
                f"ScriptedLLM exhausted: call #{self._i + 1} but only "
                f"{len(self._scripts)} step(s) scripted"
            )
        step = self._scripts[self._i]
        self._i += 1
        if isinstance(step, dict) and step.get("raise"):
            raise RuntimeError(step["raise"])
        _ctx = self.run_ctx

        async def _gen():
            for c in step:
                if isinstance(c, dict) and c.get("__cancel__"):
                    _srv = _ctx.get("server")
                    if _srv is not None:
                        # 与生产同语义的两个动作：store 意愿（供 watcher/跨进程）+
                        # 进程内 run.stop()（保证下一 chunk 检查点确定性看到 ——
                        # watcher tick 不进 golden 时序）。
                        _srv.redis_client_user.set(
                            _srv.get_conversation_cancel_key(_ctx["user_id"], _ctx["conversation_id"]),
                            "1", ex=30,
                        )
                        _run_obj = _srv.runtime.runs.find(_ctx["conversation_id"])
                        if _run_obj is not None:
                            await _run_obj.stop()
                    continue
                # 脚本写的是供应商鸭子 chunk；生产 seam（_FlopsLLMStreamClient）在这个
                # 位置套 adapt_litellm_stream，假 LLM 照做，下游只见四型 StreamChunk。
                for typed in openai_chunk_to_stream_chunks(c):
                    yield typed
        return _gen()


# ── 场景（与 kernel 级 test_golden_frames.py 对齐，工具用真实注册工具） ─────────

SCENARIOS = {
    # 1) 纯文本回复
    "plain_text": {
        "message": "golden: say hello",
        "scripts": [[_chunk(content="Hello "), _chunk(content="world.")]],
    },
    # 2) thinking 后接正文（覆盖 thinking/thinking_delta 帧 + 思考耗时口径）
    "reasoning_then_text": {
        "message": "golden: think then answer",
        "scripts": [[
            _chunk(reasoning_content="thinking..."),
            _chunk(reasoning_content=" more."),
            _chunk(content="Answer: 42"),
        ]],
    },
    # 3) 一次工具调用（真实工具 get_current_time，结果易变 → 归一化掩掉）再收尾
    "single_tool": {
        "message": "golden: what time is it",
        "scripts": [
            [_chunk(tool_calls=[_tc(0, "call_1", "get_current_time", "{}")])],
            [_chunk(content="It is now.")],
        ],
    },
    # 4) 多步：正文+工具混合步 → 收尾步（覆盖每步 timings_stream 重发 / 带文本的
    #    assistant.tool_calls 消息形态 / step_complete 后续步）
    "multi_step_tool_with_text": {
        "message": "golden: check then summarize",
        "scripts": [
            [_chunk(content="Let me check. "),
             _chunk(tool_calls=[_tc(0, "call_1", "get_current_time", "{}")])],
            [_chunk(content="Done.")],
        ],
    },
    # 5) LLM 供应商错误：走产品统一异常分类/持久化/友好文案（kernel 须 raise-through）
    "llm_error": {
        "message": "golden: provoke provider error",
        "scripts": [{"raise": "scripted provider boom"}],
    },
    # 6) 非法工具参数（尾部截断）：DENY 槽帧序 + 错误结果回喂后模型收尾
    "malformed_args": {
        "message": "golden: malformed tool args",
        "scripts": [
            [_chunk(tool_calls=[_tc(0, "call_1", "get_current_time", '{"broken": ')])],
            [_chunk(content="I will retry later.")],
        ],
    },
    # 7) ask_user_question 挂起：PUI 标记 + aq redis 记录 + suspended 终帧
    "ask_suspend": {
        "message": "golden: ask me something",
        "scripts": [
            [_chunk(tool_calls=[_tc(
                0, "call_1", "ask_user_question",
                '{"questions": [{"question": "继续吗？", "options": ["是", "否"]}]}',
            )])],
        ],
    },
    # 8) 流中取消：chunk 间设取消标记 → 后续 token 不再产出，落打断快照 + cancelled
    "cancel_midstream": {
        "message": "golden: cancel me midway",
        "scripts": [
            [_chunk(content="partial "), {"__cancel__": True}, _chunk(content="never seen")],
        ],
    },
    # 9) 挂起 → 回答 → 自动续起（两阶段）。第二阶段由 /ask/answer 触发的 resume run
    #    走 apply_resume_user_interaction 把答案应用回 messages，再让模型收尾。
    #    这条覆盖 kernel 路径的挂起重入 —— 单请求场景够不到的端到端行为。
    # 10) 重新生成：先正常回一轮，再带 regenerate + after_user_index 重发。
    #     覆盖 regenerate 分支（截断历史到指定 user 之后重跑 + usage_run.regenerate 标记）。
    "regenerate": {
        "message": "golden: first answer",
        "follow_up": {"regenerate": True, "after_user_index": 0},
        "scripts": [
            [_chunk(content="First answer.")],
            [_chunk(content="Regenerated answer.")],
        ],
    },
    # 10b) 编辑后重新生成：follow_up 带改写正文 → 走 apply_client_edit（截断 + 尾部
    #      user 替换 + 标题重推导）。2026-07-23 词汇改名把这条无覆盖路径打断过
    #      （kwarg 跨模块失配 TypeError）——断言型堵回归。
    "regenerate_with_edit": {
        "message": "golden: original question",
        "follow_up": {"regenerate": True, "after_user_index": 0,
                      "message": "golden: edited question"},
        "expect_frames": ["content_delta", "done"],
        "scripts": [
            [_chunk(content="First answer.")],
            [_chunk(content="Answer to edited question.")],
        ],
    },
    # 11) 继续生成：先回一轮（模拟被打断的半截），再带 continue_agent 续写。
    #     覆盖 continue_agent 分支（尾部 assistant 追加而非覆盖 + ZWSP 投影注入）。
    "continue_agent": {
        "message": "golden: partial answer",
        "follow_up": {"continue_agent": True},
        "scripts": [
            [_chunk(content="AAAA BBBB")],
            [_chunk(content=" CCCC")],
        ],
    },
    #    注：续起 run 由 /ask/answer 后台 spawn，与"答案写库"存在代码里已注明的竞态
    #    （输了就 "response not resolved, ending resume run"，两条路径同源）。故本场景
    #    不做字节 diff，改断言必须出现的帧型 —— 挂起 + 续起收尾。
    "ask_suspend_then_resume": {
        "message": "golden: ask then resume",
        "answer_after": [{"header": "确认", "question": "继续吗？", "answer": "是"}],
        "expect_frames": ["ask_user_question_required", "suspended_awaiting_user",
                          "content_delta", "done"],
        "scripts": [
            [_chunk(tool_calls=[_tc(
                0, "call_1", "ask_user_question",
                '{"questions": [{"question": "继续吗？", "options": ["是", "否"]}]}',
            )])],
            # resume run 的那一步：模型看到答案后收尾
            [_chunk(content="Got it, continuing.")],
        ],
    },
}


# ── 归一化：掩掉必然易变的值，留下结构与顺序 ─────────────────────────────────

_MASK_KEY_RULES = [
    # (key 正则, 替换值)。命中的 JSON 字段整值替换。
    (re.compile(r"^(run_id|request_id|conversation_id|message_id|id|input_id|\w+_msg_id|\w+_message_id)$"), "<ID>"),
    (re.compile(r"^(created_at|updated_at|timestamp|started_at)$"), "<TS>"),
    (re.compile(r"^(\w*(_ms|_seconds|_at)|as_of)$"), "<T>"),
    # 投影内容指纹：随消息 id 与当日日期变化
    (re.compile(r"^\w*_fingerprint$"), "<FP>"),
    (re.compile(r"^(step_timings|timings)$"), "<TIMINGS>"),
    (re.compile(r"^(usage|usage_stats)$"), "<USAGE>"),
    # 系统提示含当日日期 → 各类尺寸估算跨天必漂；结构在、数值掩掉
    (re.compile(r"^\w+(_chars|_tokens)$"), "<N>"),
]


def _mask(obj):
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            for pat, rep in _MASK_KEY_RULES:
                if pat.match(str(k)):
                    out[k] = rep
                    break
            else:
                out[k] = _mask(v)
        return out
    if isinstance(obj, list):
        return [_mask(v) for v in obj]
    return obj


def normalize_frames(frames):
    """帧列表 → 归一化文本。非 data: 帧（keepalive 等）原样保留。"""
    lines = []
    for f in frames:
        s = f.strip()
        if not s.startswith("data: "):
            lines.append(s or "<blank>")
            continue
        try:
            payload = json.loads(s[len("data: "):])
        except Exception:
            lines.append(s)  # 非 JSON data 帧原样
            continue
        # 工具结果内容易变（如真实时间）：保留形状、掩掉值
        if payload.get("type") == "tool_result":
            payload["result"] = "<TOOL_RESULT>"
        # server_version 随发版漂（v2_run prelude 帧带它）：掩值（与 sub 归一化一致）
        if "server_version" in payload:
            payload["server_version"] = "<V>"
        lines.append(json.dumps(_mask(payload), ensure_ascii=False, sort_keys=True))
    return "\n".join(lines) + "\n"


def normalize_system(records: list) -> str:
    """主 system prompt 全文 → 归一化文本（身份组装迁移字节基准）。

    system 逐步确定性构建（build_chat_system_prompt_content），与帧时序无关，故所有
    场景都做字节对拍。仅掩必然每日漂移的：ISO 日期 / 时刻（运行时上下文含当日日期）。
    多步 run 会采到多条（每步一条 system），按顺序全拼——顺序也是契约的一部分。
    """
    joined = "\n<<<SYSTEM-STEP>>>\n".join(records)
    joined = re.sub(r"\d{4}-\d{2}-\d{2}([ T]\d{2}:\d{2}(:\d{2})?)?", "<DATE>", joined)
    return joined + "\n"


def split_sse_bytes(raw: bytes):
    """HTTP 响应字节流 → SSE 帧列表（含尾分隔符，与 record 帧同形）。"""
    text = raw.decode("utf-8", errors="replace")
    return [seg + "\n\n" for seg in text.split("\n\n") if seg.strip()]


def normalize_sub_frames(frames):
    """订阅出口帧 → 归一化文本。

    实时订阅侧转发的是合并前原始帧（coalescer 只作用于回放 buffer），确定性的
    差异只有：keepalive 注释帧（时序性，丢弃）、``_replay_from`` 装饰与
    ``v2_buffer_cursor`` 尾帧（buffer 下标受 trc 快照节流影响，掩值）、
    ``server_version``（随发版漂，掩值）。其余与主采样点同一套掩码。"""
    lines = []
    for f in frames:
        s = f.strip()
        if not s.startswith("data: "):
            continue  # keepalive / 注释帧：时序性，不进基准
        try:
            payload = json.loads(s[len("data: "):])
        except Exception:
            lines.append(s)
            continue
        payload.pop("_replay_from", None)
        if payload.get("type") == "v2_buffer_cursor":
            payload["replay_from"] = "<N>"
        if "server_version" in payload:
            payload["server_version"] = "<V>"
        if payload.get("type") == "tool_result":
            payload["result"] = "<TOOL_RESULT>"
        lines.append(json.dumps(_mask(payload), ensure_ascii=False, sort_keys=True))
    return "\n".join(lines) + "\n"


def frame_type(frame: str) -> str:
    s = frame.strip()
    if not s.startswith("data: "):
        return "<keepalive/raw>"
    try:
        p = json.loads(s[len("data: "):])
    except Exception:
        return "<non-json>"
    if "type" in p:
        return str(p["type"])
    if p.get("done") is True:
        return "done" if not p.get("error") else "error_done"
    if "content" in p:
        return "content_delta"
    return "<untyped:" + ",".join(sorted(p.keys()))[:60] + ">"


# ── 录制主体 ─────────────────────────────────────────────────────────────────

async def _amain(args):
    import httpx
    import server  # 重量级：只在服务器上可 import

    # 0) 最小启动接线。绝不跑完整 lifespan：startup 钩子里有 recovery sweep（会把真实
    #    用户的挂起 run 标记续跑）、各类 janitor/sweeper 守护 —— 测试进程碰不得。
    #    只复刻第一个 startup_event 的接线，且先桩掉会重新入队真实 pending 任务的恢复步骤。
    import redis as _redis
    from subsystems.user_system import user_apis as _uapis
    server.app.state.redis_user = _redis.Redis(
        host=os.getenv("FLOWSYS_REDIS_HOST", _uapis.REDIS_HOST),
        port=int(os.getenv("FLOWSYS_REDIS_PORT", _uapis.REDIS_PORT)),
        db=int(os.getenv("FLOWSYS_REDIS_DB", _uapis.REDIS_USER_DB)),
        decode_responses=False,
    )
    server._video_preview_recover_pending_on_boot = lambda r: None
    server.startup_event()

    # 0.5) 测试用户种一个假 BYOK key：让模型路由（catalog/allowlist/key 门控）全真实走通。
    #      LLM 客户端整个被打桩，假 key 永远不会被真的用于外呼。
    from agent.llm_system import user_provider_keys as _upk
    _upk.set_user_provider_key(TEST_USER, "deepseek", "sk-golden-harness-fake")

    # 1) 零真实 LLM：标题 agent 打桩（返回"不更新"三元组）
    import agent.conversation_system.flops_runner as _flops_runner_mod
    _flops_runner_mod._suggest_conversation_title_sync = lambda *a, **k: (False, "", None)

    async def ignore_smart_summary(*args, **kwargs):
        return False

    _flops_runner_mod.refresh_conversation_summary_after_turn = ignore_smart_summary

    # 2) 鉴权注入测试用户（依赖对象是 server 里工厂造的那个，不是 user_apis 的原函数）
    server.app.dependency_overrides[server.get_current_user_id] = lambda: TEST_USER

    # 3) 帧录制：序列化搬进 FlopsRunner.emit 后，帧的必经之路是 emit 的 _FRAME_TAP
    #    钩子（每条落入 run 的 SSE 字符串）。取代旧的 server._sse_serialize tee。
    record: list = []
    system_records: list = []
    _flops_runner_mod._FRAME_TAP = record.append
    _flops_runner_mod._SYSTEM_TAP = system_records.append

    os.makedirs(GOLDEN_DIR, exist_ok=True)
    inventory: dict = {}
    failures = []

    transport = httpx.ASGITransport(app=server.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://harness",
                                 timeout=60.0) as client:
        for name, spec in SCENARIOS.items():
            if args.scenario and name != args.scenario:
                continue
            record.clear()
            system_records.clear()
            sub_raw = bytearray()
            _llm_stub = _ScriptedLLM(spec["scripts"])
            import agent.tools.chat_dispatch as _chat_dispatch
            _chat_dispatch.set_llm_stream_client(_llm_stub)

            r = await client.post("/api/conversations", json={},
                                  headers={"X-Flops-Device-Id": DEVICE_ID})
            r.raise_for_status()
            cid = r.json()["id"]
            _llm_stub.run_ctx = {"server": server, "user_id": TEST_USER, "conversation_id": cid}

            # 消费订阅流到结束（客户端视角，仅用于驱动请求走完）
            async with client.stream(
                "POST", f"/api/conversations/{cid}/chat_v2",
                json={"message": spec["message"], "device_id": DEVICE_ID},
                headers={"X-Flops-Device-Id": DEVICE_ID},
            ) as resp:
                resp.raise_for_status()
                async for _b in resp.aiter_bytes():
                    sub_raw.extend(_b)

            async def _settle(quiet: float = 0.5) -> None:
                """等 worker 把 generate_response 消费干净（record 长度静默 quiet 秒）。"""
                stable_len, stable_since = -1, asyncio.get_event_loop().time()
                while True:
                    if len(record) != stable_len:
                        stable_len = len(record)
                        stable_since = asyncio.get_event_loop().time()
                    elif asyncio.get_event_loop().time() - stable_since > quiet:
                        return
                    await asyncio.sleep(0.1)

            await _settle()

            # 两阶段场景之一：再发一次 chat_v2（regenerate / continue_agent 等需要
            # 前置对话状态的分支）。第二次请求的帧同样进 record，与首轮拼成一条 golden。
            if spec.get("follow_up"):
                body = {"device_id": DEVICE_ID, **spec["follow_up"]}
                async with client.stream(
                    "POST", f"/api/conversations/{cid}/chat_v2",
                    json=body, headers={"X-Flops-Device-Id": DEVICE_ID},
                ) as resp2:
                    if resp2.status_code >= 400:
                        await resp2.aread()
                        print(f"      [{name}] follow_up -> {resp2.status_code} {resp2.text[:140]}")
                    else:
                        async for _b in resp2.aiter_bytes():
                            sub_raw.extend(_b)
                await _settle()

            # 两阶段场景：提交答案 → 服务端自动 spawn resume run（走挂起重入路径），
            # 该 run 的帧同样被 tee 到 record，与首轮拼成一条完整 golden。
            if spec.get("answer_after"):
                r2 = await client.post(
                    f"/api/conversations/{cid}/ask/answer",
                    json={"answers": spec["answer_after"], "device_id": DEVICE_ID},
                    headers={"X-Flops-Device-Id": DEVICE_ID},
                )
                if r2.status_code >= 400:
                    print(f"      [{name}] /ask/answer -> {r2.status_code} {r2.text[:120]}")
                # resume run 是后台 spawn 的，给它更长的静默窗口
                await _settle(2.0)

            frames = list(record)
            normalized = normalize_frames(frames)
            sys_norm = normalize_system(list(system_records))
            sys_path = os.path.join(GOLDEN_DIR, f"{name}.system.txt")
            types = {}
            for f in frames:
                t = frame_type(f)
                types[t] = types.get(t, 0) + 1
            inventory[name] = {"frames": len(frames), "types": types, "conversation_id": cid}

            raw_path = os.path.join(GOLDEN_DIR, f"{name}.frames.raw.txt")
            gold_path = os.path.join(GOLDEN_DIR, f"{name}.frames.txt")
            with open(raw_path, "w", encoding="utf-8") as f:
                f.write("".join(frames))

            # 第二采样点：订阅出口（客户端可见流）。断言型场景时序不定，不做字节基准。
            sub_frames = split_sse_bytes(bytes(sub_raw))
            sub_norm = normalize_sub_frames(sub_frames)
            sub_path = os.path.join(GOLDEN_DIR, f"{name}.sub.frames.txt")

            expect = spec.get("expect_frames")
            if expect:
                # 断言型场景（时序天然不确定，不做字节 diff）：必须出现的帧型
                missing_types = [t for t in expect if t not in types]
                if missing_types:
                    failures.append(
                        f"{name}: 缺少必须出现的帧型 {missing_types}（实得 {sorted(types)}）"
                    )
                if args.check and os.path.exists(sys_path):
                    with open(sys_path, encoding="utf-8") as f:
                        if f.read() != sys_norm:
                            failures.append(f"{name}: SYSTEM-PROMPT DRIFT (diff {sys_path})")
                            open(sys_path + ".produced","w",encoding="utf-8").write(sys_norm)
                elif not args.check:
                    open(sys_path,"w",encoding="utf-8").write(sys_norm)
                print(f"  [{name}] {len(frames)} frames — "
                      + ("MISSING" if missing_types else "OK（断言型）"))
            elif args.check:
                if not os.path.exists(gold_path):
                    failures.append(f"{name}: golden missing ({gold_path})")
                else:
                    with open(gold_path, encoding="utf-8") as f:
                        golden = f.read()
                    if golden != normalized:
                        failures.append(f"{name}: FRAME DRIFT (diff {gold_path} 与重录版)")
                        with open(gold_path + ".produced", "w", encoding="utf-8") as f:
                            f.write(normalized)
                if os.path.exists(sub_path):
                    with open(sub_path, encoding="utf-8") as f:
                        sub_golden = f.read()
                    if sub_golden != sub_norm:
                        failures.append(f"{name}: SUB-POINT DRIFT (diff {sub_path} 与重录版)")
                        with open(sub_path + ".produced", "w", encoding="utf-8") as f:
                            f.write(sub_norm)
                if os.path.exists(sys_path):
                    with open(sys_path, encoding="utf-8") as f:
                        sys_golden = f.read()
                    if sys_golden != sys_norm:
                        failures.append(f"{name}: SYSTEM-PROMPT DRIFT (diff {sys_path} 与重录版)")
                        with open(sys_path + ".produced", "w", encoding="utf-8") as f:
                            f.write(sys_norm)
                print(f"  [{name}] {len(frames)} frames — "
                      + ("DRIFT" if any(name in x for x in failures) else "OK"))
            else:
                with open(gold_path, "w", encoding="utf-8") as f:
                    f.write(normalized)
                with open(sub_path, "w", encoding="utf-8") as f:
                    f.write(sub_norm)
                with open(sys_path, "w", encoding="utf-8") as f:
                    f.write(sys_norm)
                print(f"  [{name}] {len(frames)} frames + {len(sub_frames)} sub + system captured")
            for t, n in sorted(types.items(), key=lambda kv: -kv[1]):
                print(f"      {n:3d} × {t}")

    if not args.scenario and not args.check:
        with open(os.path.join(GOLDEN_DIR, "inventory.json"), "w", encoding="utf-8") as f:
            json.dump(inventory, f, ensure_ascii=False, indent=2)

    if failures:
        print("\nFAILURES:")
        for x in failures:
            print("  " + x)
        return 1
    print("\n" + ("CHECK PASSED" if args.check else "CAPTURE DONE"))
    return 0


def main():
    cfg, prev_cfg = _pin_golden_config()
    try:
        from agent.conversation_system import reply_recommendations

        # Keep scripted model responses for the main SSE stream. Recommendations
        # have their own coverage in test_reply_recommendations.py.
        reply_recommendations.schedule = lambda *args, **kwargs: None

        p = argparse.ArgumentParser()
        p.add_argument("--scenario", help="只跑一个场景")
        p.add_argument("--check", action="store_true",
                       help="与已有 golden 对比（flip 验证），不覆盖 golden")
        p.add_argument("--kernel", action="store_true",
                       help="已废弃（内联老路径已删除，只剩框架一条路）；保留以兼容旧命令行")
        args = p.parse_args()
        rc = asyncio.new_event_loop().run_until_complete(_amain(args))
    finally:
        _restore_golden_config(cfg, prev_cfg)
    sys.exit(rc)


if __name__ == "__main__":
    from scripts.test_sandbox import TestSandbox
    with TestSandbox():
        main()
