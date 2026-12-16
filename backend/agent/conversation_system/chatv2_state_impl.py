"""
chat_v2 run 的 Redis 持久化。

目的：让 SSE buffer 与 run 元数据跨进程存活，使 server reload / SIGTERM
后前端 subscribe_only 能拿到完整事件历史；并为后续 worker resume 提供
"被中断 → 应被新进程接管"的索引（active_runs 集合）。

键：
- chatv2:run:{run_id}:meta     Hash
- chatv2:run:{run_id}:buffer   List（合并后的 SSE 字符串，每条已是 "data: ...\\n\\n" 形式）
- chatv2:active_runs           Set of run_id（仅含未 done 的 run）

meta 字段：
- run_id, user_id, conversation_id
- status: "running" | "done" | "interrupted_by_reload"
- created_at, finished_at（finished_at 为空字符串表示未完成）
- resume_count（int，初始 0；每次重启后 worker 接管时 +1）

完结策略：
- 正常 done：mark_finished(status="done") 设 30min TTL，并从 active_runs 移除
- SIGTERM：mark_interrupted() 不动 TTL、不动 active_runs，保留待恢复
- 启动恢复：mark_resuming() 把 status 改回 "running"、resume_count +1

注：所有方法直接调同步 redis client；调用方多在 asyncio 中，单条 LIST/HASH 操作在
本机 Redis 上 < 1ms，可接受短阻塞。批量回放走 lrange 也是一次 round-trip。
"""
from __future__ import annotations

import json
import time
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Set, cast


def _json_dumps(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False)

_KEY_PREFIX = "chatv2"
_DONE_TTL_SECONDS = 1800  # 30 分钟，用于完结后历史回放
_MAX_RESUME_COUNT = 10  # 同一 run 连续"无进展"地被自动 resume 这么多次才止损。这是抓"毒丸 run
                        # (resume 一跑就崩) / 紧致死循环"的断路器，不是限制总重启次数——legit 的长会话
                        # (agent 边改 server 边被热更新打断) 可能重启远超 10 次。故计数会被"真实进展"和
                        # "够长的时间间隔"清零(见 note_progress / mark_resuming)，只有真正空转才累加撞顶。
                        # 撞顶 → mark_finished("resume_failed") + 写 v2_resume_failed 事件给前端体面收尾。
_RESUME_COUNT_RESET_GAP_SECONDS = 300  # 两次自动 resume 间隔 > 5min → 不是"崩了立刻重拉"的紧致循环，清零计数。


def _meta_key(run_id: str) -> str:
    return f"{_KEY_PREFIX}:run:{run_id}:meta"


def _buffer_key(run_id: str) -> str:
    return f"{_KEY_PREFIX}:run:{run_id}:buffer"


def _active_runs_key() -> str:
    return f"{_KEY_PREFIX}:active_runs"


def _latest_key(user_id: str, conversation_id: str) -> str:
    return f"{_KEY_PREFIX}:conv:{user_id}:{conversation_id}:latest_run"


def pending_tool_calls_key(run_id: str) -> str:
    """run 的派发登记（Redis HASH：tool_call_id → JSON 记录）。框架 RunStore 的
    record_dispatch / pending_dispatches / clear_dispatches 三个可选方法落在这把键上。"""
    return f"pending_tool_calls:{run_id}"


_PENDING_DISPATCH_TTL_SECONDS = 1800  # 派发登记的保底过期：run 没走到 settle（崩溃 / 挂起后被放弃）时自清


def conversation_cancel_key(user_id: str, conversation_id: str) -> str:
    """打断意愿键（按会话）。历史沿用：/cancel 写、新 run 起跑时端点清。"""
    return f"conversation_cancel:{user_id}:{conversation_id}"


def _decode(v: Any) -> str:
    if v is None:
        return ""
    if isinstance(v, bytes):
        return v.decode("utf-8", errors="replace")
    return str(v)


@dataclass
class ChatV2RunMeta:
    run_id: str
    user_id: str
    conversation_id: str
    status: str
    created_at: float
    finished_at: Optional[float]
    resume_count: int


class ChatV2RunStore:
    def __init__(self, redis_client: Any) -> None:
        self.r = redis_client

    # -------------------- meta --------------------
    def create_run(self, run_id: str, user_id: str, conversation_id: str) -> None:
        """幂等：若 meta 已存在（resume 路径），仅把 status 切回 running、清 finished_at；保留 created_at 与 resume_count。"""
        now = time.time()
        pipe = self.r.pipeline()
        existing = self.r.hgetall(_meta_key(run_id))
        if existing:
            pipe.hset(
                _meta_key(run_id),
                mapping={"status": "running", "finished_at": ""},
            )
        else:
            pipe.hset(
                _meta_key(run_id),
                mapping={
                    "run_id": run_id,
                    "user_id": user_id,
                    "conversation_id": conversation_id,
                    "status": "running",
                    "created_at": str(now),
                    "finished_at": "",
                    "resume_count": "0",
                },
            )
        # PERSIST 抵消上一轮 mark_finished 设置的 30min TTL；本 run 重新进入 running 阶段，不应被 TTL 过期。
        pipe.persist(_meta_key(run_id))
        pipe.persist(_buffer_key(run_id))
        pipe.sadd(_active_runs_key(), run_id)
        # latest 索引（进程 registry 退役后 run_id 为空的订阅经此找近完成 run）：
        # 运行期不设 TTL（run 时长无上界），完结时降为 _DONE_TTL 回放窗口。
        pipe.set(_latest_key(user_id, conversation_id), run_id)
        pipe.persist(_latest_key(user_id, conversation_id))
        pipe.execute()

    def get_meta(self, run_id: str) -> Optional[ChatV2RunMeta]:
        raw = self.r.hgetall(_meta_key(run_id))
        if not raw:
            return None
        d = {_decode(k): _decode(v) for k, v in raw.items()}
        try:
            fa = d.get("finished_at") or ""
            return ChatV2RunMeta(
                run_id=d.get("run_id") or run_id,
                user_id=d.get("user_id") or "",
                conversation_id=d.get("conversation_id") or "",
                status=d.get("status") or "running",
                created_at=float(d.get("created_at") or 0.0),
                finished_at=(float(fa) if fa else None),
                resume_count=int(d.get("resume_count") or 0),
            )
        except (TypeError, ValueError):
            return None

    def get_origin_attribution(self, run_id: str, user_id: str, conversation_id: str) -> Optional[Dict[str, Any]]:
        meta = self.get_meta(run_id)
        if meta is None:
            return None
        if (meta.user_id, meta.conversation_id) != (user_id, conversation_id):
            raise ValueError("run attribution ownership mismatch")
        raw = self.r.hget(_meta_key(run_id), "origin_attribution")
        try:
            value: Any = json.loads(_decode(raw)) if raw else None
            return cast(Dict[str, Any], value) if isinstance(value, dict) else None
        except (ValueError, TypeError):
            return None

    def save_origin_attribution(self, run_id: str, user_id: str, conversation_id: str,
                                device_id: str, input_id: str) -> None:
        from infra.device_attribution import sanitize_device_id
        meta = self.get_meta(run_id)
        if meta is None or (meta.user_id, meta.conversation_id) != (user_id, conversation_id):
            raise ValueError("run attribution ownership mismatch")
        self.r.hset(_meta_key(run_id), "origin_attribution", _json_dumps({
            "device_id": sanitize_device_id(device_id), "input_id": input_id,
        }))

    def list_active_run_ids(self) -> List[str]:
        members: Set[Any] = self.r.smembers(_active_runs_key()) or set()
        return sorted(_decode(x) for x in members)

    def get_thinking_selection(self, run_id: str, user_id: str, conversation_id: str) -> Any:
        """Product request facts, guarded by the same ownership as run replay."""
        meta = self.get_meta(run_id)
        if meta is None:
            return None
        if (meta.user_id, meta.conversation_id) != (user_id, conversation_id):
            raise ValueError("run thinking selection ownership mismatch")
        raw = self.r.hget(_meta_key(run_id), "thinking_selection")
        try:
            return json.loads(_decode(raw)) if raw else None
        except (ValueError, TypeError):
            return None

    def save_thinking_selection(self, run_id: str, user_id: str, conversation_id: str,
                                selection: Dict[str, Any]) -> None:
        from .run_thinking import ThinkingSelection

        meta = self.get_meta(run_id)
        if meta is None or (meta.user_id, meta.conversation_id) != (user_id, conversation_id):
            raise ValueError("run thinking selection ownership mismatch")
        checked = ThinkingSelection.load(selection)
        if checked is None:
            raise ValueError("invalid run thinking selection")
        self.r.hset(_meta_key(run_id), "thinking_selection", _json_dumps(checked.dump()))

    # -------------------- 打断意愿（RunStore 协议 stop 语义）--------------------
    #
    # 部署事实：按会话存而非按 run —— 与既有 /cancel 的 conversation 级取消键同一块
    # 存储，天然兼容全部既有写方；「取消这场对话当前的 run」也正是产品语义。
    # 新 run 起跑时端点清键（沿用既有行为），意愿不会误伤下一轮。

    def request_stop(self, run_id: str) -> None:
        m = self.get_meta(run_id)
        if not m or not m.user_id:
            return
        self.r.set(conversation_cancel_key(m.user_id, m.conversation_id), "1", ex=120)

    def stop_requested(self, run_id: str) -> bool:
        try:
            m = self.get_meta(run_id)
            if not m or not m.user_id:
                return False
            return bool(self.r.exists(conversation_cancel_key(m.user_id, m.conversation_id)))
        except Exception:
            return False

    def get_latest_run_id(self, user_id: str, conversation_id: str) -> str:
        """该会话最近一个 run 的 id（运行中或 30min 回放窗口内）；没有返回空串。"""
        try:
            return _decode(self.r.get(_latest_key(user_id, conversation_id))).strip()
        except Exception:
            return ""

    def is_active_member(self, run_id: str) -> bool:
        """run_id 是否在 chatv2:active_runs 集合中（= 未完结）。单次 SISMEMBER，供陈旧指针
        防护做「meta 已过期但集合里仍在」的兜底判活。失败按不活跃处理。"""
        try:
            return bool(self.r.sismember(_active_runs_key(), run_id))
        except Exception:
            return False

    def is_active_member_checked(self, run_id: str) -> bool:
        """同 is_active_member，但 Redis 异常向上抛出，供调用方区分「确定已死」与「状态未知」。"""
        return bool(self.r.sismember(_active_runs_key(), run_id))

    # -------------------- buffer --------------------
    def append_chunks(self, run_id: str, chunks: List[str]) -> int:
        """RPUSH 多个 chunk，返回 push 后 list 长度。空列表时返回当前长度。

        护栏：``mark_finished`` 给 buffer 设过 30min TTL，若之后还有迟到的 RPUSH 打进
        已过期的 key，Redis 会**重建一个不带 TTL 的新 key** —— meta 那边照常过期，于是
        buffer 单独活成永不回收的孤儿（线上实测捡到 8 个、4.73MB，最大那个 4.28MB 就是
        这么来的）。故 push 后若发现 key 无 TTL 而 meta 已不在，补一个回放窗口的 TTL。
        正常运行中的 run（meta 在）不受影响 —— 它本来就该无 TTL。
        """
        if not chunks:
            return self.buffer_len(run_id)
        key = _buffer_key(run_id)
        n = int(self.r.rpush(key, *chunks))
        try:
            if self.r.ttl(key) == -1 and not self.r.exists(_meta_key(run_id)):
                self.r.expire(key, _DONE_TTL_SECONDS)
        except Exception:
            pass
        return n

    def replace_chunk(self, run_id: str, index: int, chunk: str) -> bool:
        """原地覆写第 ``index`` 段（LSET）。成功 True，拒绝/失败 False。

        给长跑工具的「滚动累计快照」用：同一份快照每 2 秒更新一次，追加就是 O(n²)
        （实测 9 分钟的 run 已 30 倍冗余，40 分钟外推到 GB 级），覆写则是 O(1)。

        **LSET 不改变 LIST 长度、不移动任何元素** —— 这正是它能用的原因：
        ``replay_from`` 就是这个 LIST 的绝对下标，压缩/删元素会让在线客户端的游标错位，
        覆写不会。

        越界先查后写（LLEN 校验）：Redis 对越界 LSET 会报错，但先查一次能把「日志与
        store 不同步」这类真问题挡在写之前，并让调用方及早降级为追加。
        """
        try:
            key = _buffer_key(run_id)
            if index < 0 or index >= int(self.r.llen(key) or 0):
                return False
            self.r.lset(key, index, chunk)
            return True
        except Exception:
            # 竞态（刚好被 trim/过期）或连接抖动：拒绝即可，调用方会退回追加。
            return False

    def buffer_len(self, run_id: str) -> int:
        return int(self.r.llen(_buffer_key(run_id)) or 0)

    def buffer_range(self, run_id: str, replay_from: int = 0) -> List[str]:
        idx = max(0, int(replay_from or 0))
        raw: List[Any] = self.r.lrange(_buffer_key(run_id), idx, -1) or []
        return [_decode(x) for x in raw]

    # -------------------- 状态变更 --------------------
    def mark_finished(self, run_id: str, status: str = "done") -> None:
        now = time.time()
        pipe = self.r.pipeline()
        pipe.hset(
            _meta_key(run_id),
            mapping={"status": status, "finished_at": str(now)},
        )
        pipe.expire(_meta_key(run_id), _DONE_TTL_SECONDS)
        pipe.expire(_buffer_key(run_id), _DONE_TTL_SECONDS)
        pipe.srem(_active_runs_key(), run_id)
        pipe.execute()
        # latest 指针仍指向本 run → 降 TTL 进入回放窗口；已被新 run 覆盖则不动
        # （GET-比对与新 run 覆写存在微小竞态，最坏是指针 30min 后过期而新 run 仍在跑 ——
        # 运行中的查找由框架池回答，不受影响）。
        try:
            m = self.get_meta(run_id)
            if m and m.user_id and m.conversation_id:
                lk = _latest_key(m.user_id, m.conversation_id)
                if _decode(self.r.get(lk)) == run_id:
                    self.r.expire(lk, _DONE_TTL_SECONDS)
        except Exception:
            pass

    def mark_interrupted(self, run_id: str) -> None:
        """SIGTERM 时调用：保留 active_runs 与 buffer，不设 TTL，等待启动恢复扫描接管。"""
        if not self.r.exists(_meta_key(run_id)):
            return
        self.r.hset(_meta_key(run_id), mapping={"status": "interrupted_by_reload"})

    def mark_resuming(self, run_id: str) -> int:
        """recovery 拉起 worker 前的状态过渡：interrupted → running，resume_count += 1。

        返回新的 resume_count；若超过 _MAX_RESUME_COUNT，自动 finalize 该 run（mark_finished
        "resume_failed" + 给 buffer 追加一条 v2_resume_failed done=true 事件让前端流体面结束），
        返回 0 表示调用方应跳过 spawn worker。
        """
        m = self.get_meta(run_id)
        if not m:
            return 0
        now = time.time()
        # 时间闸：距上次自动 resume 已超过 5min，说明不是"崩了立刻被重拉"的紧致死循环
        # （毒丸 run 会被 recovery 飞快反复拉起），而是 run 正常跑了一阵才又撞上热更新 → 清零既往计数。
        prev_at_raw = _decode(self.r.hget(_meta_key(run_id), "last_resume_at"))
        try:
            prev_at = float(prev_at_raw) if prev_at_raw else 0.0
        except (TypeError, ValueError):
            prev_at = 0.0
        base = m.resume_count
        if prev_at and (now - prev_at) > _RESUME_COUNT_RESET_GAP_SECONDS:
            base = 0
        # 优雅热重载（SIGTERM 钩子已把状态标成 interrupted_by_reload）不是毒丸：run 是被外部
        # 重启打断的，不是自己把 worker 搞崩。agent 边改 server 边跑时，大上下文 prefill 还没
        # 出首个 step 就被下一次 reload 打断是常态，这类续跑一律不计数。只有异常死亡（状态仍停在
        # running = shutdown 钩子没跑到，疑似一拉起就崩）才累加，撞顶止损。
        if m.status == "interrupted_by_reload":
            new_count = base
        else:
            new_count = base + 1
        if new_count > _MAX_RESUME_COUNT:
            # 超限：写一条带 done=true 的失败事件给前端 + 标 resume_failed + 不再续跑。
            failed_chunk = (
                "data: "
                + _json_dumps(
                    {
                        "type": "v2_resume_failed",
                        "run_id": run_id,
                        "error": f"reload resume exceeded {_MAX_RESUME_COUNT} attempts",
                        "done": True,
                    }
                )
                + "\n\n"
            )
            try:
                self.r.rpush(_buffer_key(run_id), failed_chunk)
            except Exception:
                pass
            # 落框架终态词表里的 failed（前端靠 v2_resume_failed 事件区分）；写 resume_failed 会被
            # runtime.active_run 当成永远活着的 run，挡死待发队列直到 meta TTL 过期。
            self.mark_finished(run_id, status="failed")
            return 0
        self.r.hset(
            _meta_key(run_id),
            mapping={"status": "running", "resume_count": str(new_count), "last_resume_at": str(now)},
        )
        # 清掉上一轮 worker 在 SIGTERM/CancelledError 路径写入的 done=true 残留事件——
        # 否则 resume 后前端 subscribe_only replay 时遇到 done 即 streamCompleted=true 退出 reconnect loop。
        self._trim_trailing_done(run_id)
        # 返回 0 = 调用方跳过 spawn；优雅重载不计数时 new_count 可能为 0，仍须续跑。
        return max(new_count, 1)

    def note_progress(self, run_id: str) -> None:
        """run 完成了一个 step（提交了新消息）= 真实推进 → 清零 resume_count。
        崩在 step 之前的毒丸 run 走不到这里 → 计数照常累加、最终撞 _MAX_RESUME_COUNT 被止损。
        幂等、便宜（一次 HSET）；run meta 不存在则 no-op。"""
        try:
            if self.r.exists(_meta_key(run_id)):
                self.r.hset(_meta_key(run_id), "resume_count", "0")
        except Exception:
            pass

    def _trim_trailing_done(self, run_id: str, max_trim: int = 8) -> int:
        """RPOP 末尾连续 'done: true' / 'cancelled' 事件，最多 max_trim 条。"""
        key = _buffer_key(run_id)
        removed = 0
        for _ in range(max_trim):
            last = self.r.lrange(key, -1, -1)
            if not last:
                break
            s = _decode(last[0])
            if (
                '"done": true' in s
                or '"done":true' in s
                or '"type": "cancelled"' in s
                or '"type":"cancelled"' in s
                or '"_terminal": true' in s
                or '"_terminal":true' in s
            ):
                self.r.rpop(key)
                removed += 1
            else:
                break
        return removed

    def save_kconv_tag(self, run_id: str, kconv_tag: str) -> None:
        """Persist the per-run HMAC-SHA256 K_conv identity tag in ``chatv2:run:{run_id}:meta``."""
        if not run_id or not kconv_tag:
            return
        try:
            if self.r.exists(_meta_key(run_id)):
                self.r.hset(_meta_key(run_id), "kconv_tag", str(kconv_tag))
        except Exception:
            pass

    def get_kconv_tag(self, run_id: str) -> Optional[str]:
        """Read the per-run K_conv identity tag from ``chatv2:run:{run_id}:meta`` (or None)."""
        if not run_id:
            return None
        try:
            raw = self.r.hget(_meta_key(run_id), "kconv_tag")
        except Exception:
            return None
        val = _decode(raw).strip()
        return val or None

    def delete_run(self, run_id: str) -> None:
        pipe = self.r.pipeline()
        pipe.delete(_meta_key(run_id), _buffer_key(run_id), pending_tool_calls_key(run_id))
        pipe.srem(_active_runs_key(), run_id)
        pipe.execute()

    # -------------------- 派发登记（RunStore 协议可选方法）--------------------
    #
    # 「派出去了、还没收齐」的工具调用。框架派发前登记 tool_name / dispatched_at，
    # 执行端路由拿到 task_id / device_id 后经 ToolContext.record_dispatch 合并进来；
    # 重启续起时框架据尾条 assistant.tool_calls + 这里有记录判定「接着派、不问模型」，
    # 执行端路由据 ctx.resume_of 里的旧 task_id 只等结果不重发。

    def record_dispatch(self, run_id: str, tool_call_id: str, record: Dict[str, Any]) -> None:
        key = pending_tool_calls_key(run_id)
        existing: Dict[str, Any] = {}
        raw = self.r.hget(key, tool_call_id)
        if raw:
            try:
                loaded: Any = json.loads(_decode(raw))
                if isinstance(loaded, dict):
                    existing = cast(Dict[str, Any], loaded)
            except Exception:
                existing = {}
        existing.update(record)
        pipe = self.r.pipeline()
        pipe.hset(key, tool_call_id, _json_dumps(existing))
        pipe.expire(key, _PENDING_DISPATCH_TTL_SECONDS)
        pipe.execute()

    def pending_dispatches(self, run_id: str) -> Dict[str, Dict[str, Any]]:
        raw: Dict[Any, Any] = self.r.hgetall(pending_tool_calls_key(run_id)) or {}
        out: Dict[str, Dict[str, Any]] = {}
        for k, v in raw.items():
            try:
                loaded: Any = json.loads(_decode(v))
            except Exception:
                continue
            if isinstance(loaded, dict):
                out[_decode(k)] = cast(Dict[str, Any], loaded)
        return out

    def clear_dispatches(self, run_id: str) -> None:
        self.r.delete(pending_tool_calls_key(run_id))
