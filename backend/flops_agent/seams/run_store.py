"""RunStore —— Run 日志与终态的持久化协议。

服务式框架的运行监护（后台执行、优雅关停、重启续跑、跨进程接流）需要 run 的
事件日志与状态**跨进程存活**；用哪种存储（Redis / SQLite / 内存）是产品层的事，
框架只认这组操作 —— 与 ``Database`` 协议同构的边界：**编排机制在框架，部署
事实走协议注入**。

接线：``Runtime(run_store=...)``（或启动时赋 ``runtime.run_store``）。接上后：

- ``Run`` 构造即 ``create_run``（产品层可据此建 meta：状态 running、起始时间）；
- 每段合并产物随 ``emit`` 落 ``append_chunks``（**合并后**的日志段 —— 与框架
  log / 重连游标同一口径，见 execution.Delivery 的警告）；
- ``finish`` 落 ``mark_finished`` / ``mark_interrupted``（后者对应关停打断，
  见 ``Runtime.shutdown``）；
- 重启后旧 run_id 重连：产品层经 ``get_meta`` + ``buffer_range`` 重建只读 run 回放。

所有方法同步（现有后端是快 Redis 调用）；实现内部失败应自行兜底（记日志、
不上抛）—— 持久化是尽力而为的副轨，绝不该炸断正在跑的 run。
"""
from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Protocol, runtime_checkable


@runtime_checkable
class RunStore(Protocol):
    """Run 日志/终态的持久化边界。"""

    def create_run(self, run_id: str, owner_id: str, session_id: str) -> None:
        """登记一个新 run（状态 running）。"""
        ...

    def append_chunks(self, run_id: str, parts: List[str]) -> None:
        """追加若干段**合并后**日志（下标即重连游标）。"""
        ...

    def replace_chunk(self, run_id: str, index: int, part: str) -> bool:
        """（可选）**原地覆写**已存在的第 ``index`` 段，长度不变、其余位置不移动。

        给「滚动快照」用（见 ``execution.LogWrite``）：长跑工具期间合并器周期性落一份
        全量累计态供中途重连者补历史，后一份完全覆盖前一份 —— 逐份追加就是 O(n²)。

        **返回 False 或抛异常 = 拒绝**，调用方会退回追加并对该 run 永久关闭原地覆写。
        实现必须自行确保下标越界时不写坏别的位置（宁可拒绝）。
        未实现此方法的 store 完全合法：Run 检测不到就一直走追加。

        另：``buffer_len`` / ``buffer_range`` 若实现，Run 会在构造时用它们预热续跑
        run 的日志 —— 既修「续跑后新订阅者看不到 reload 之前内容」，也是本方法下标
        对齐的前提。
        """
        ...

    def mark_finished(self, run_id: str, status: str = "done") -> None:
        """正常终态。"""
        ...

    def mark_interrupted(self, run_id: str) -> None:
        """被关停/重载打断（非用户取消）：产品层的恢复流程据此找回续跑。"""
        ...

    def request_stop(self, run_id: str) -> None:
        """（可选）把打断意愿写进共享存储 —— 跨进程与重启窗口存活。

        存储形态（按 run 还是按会话、TTL 多长）是实现的部署事实。未实现此语义的
        store 仍然合法：打断退化为进程内 ``run.stop()``。"""
        ...

    def stop_requested(self, run_id: str) -> bool:
        """（可选）共享存储里是否已有打断意愿。Runtime 的 stop watcher 轮询它并
        搬成 ``run.stop()``；检查点只读内存标志，不直接触存储。"""
        ...

    def list_active_run_ids(self) -> List[str]:
        """（可选）待恢复 run 的枚举 —— 上一进程留下的未完结 run。
        ``Runtime.recover`` 据此驱动重启续跑；未实现则恢复为 no-op。"""
        ...

    def mark_resuming(self, run_id: str) -> int:
        """（可选）恢复前的状态过渡 + 断路器：返回新的 resume 计数，
        **返回 0 = 熔断**（毒丸 run 反复崩起；实现应自行 finalize 并让订阅者
        体面收场），Runtime.recover 据此放弃并触发产品层的 on_gave_up。"""
        ...

    def delete_run(self, run_id: str) -> None:
        """（可选）清除一个 run 的全部持久化痕迹（元数据缺失时的孤儿清理）。"""
        ...

    def get_meta(self, run_id: str) -> Optional[Any]:
        """run 元信息（owner/session/状态/起止时间…），无则 None。形态由实现定义。"""
        ...

    def get_latest_run_id(self, owner_id: str, session_id: str) -> str:
        """这场会话最近一个 run 的 id（无则空串）。

        「这场对话现在有没有 run 在跑」的跨进程一半：进程内问 ``runtime.runs``，
        跨进程靠本索引 + ``get_meta().status`` 判活（``Runtime.active_run`` /
        ``stop_session`` 便捷面用）。"""
        ...

    def buffer_range(self, run_id: str, start: int) -> List[str]:
        """从 ``start`` 起读日志段（重连回放用）。"""
        ...

    # ── 派发登记（可选）：「派出去了、还没收齐」的工具调用 ──────────────────
    #
    # 进程若死在工具执行期间，重启后续起的 run 看到尾条 assistant.tool_calls + 这里
    # 有登记，就知道该**接着派**而不是再问一次模型（Runner.resume_dispatch_plan）。
    # 记录以 LLM 生成的 tool_call_id 为键；值是字段字典 —— 框架写 tool_name /
    # dispatched_at，执行器可追加远端任务号等派发事实（ToolContext.record_dispatch），
    # 续派时经 ctx.resume_of 原样取回。三个方法都未实现的 store 完全合法：续派退化为
    # 「重启后这一步重新问模型」。

    def record_dispatch(self, run_id: str, tool_call_id: str, record: Dict[str, Any]) -> None:
        """（可选）登记或**合并更新**一条派发记录（同键多次调用字段叠加）。"""
        ...

    def pending_dispatches(self, run_id: str) -> Dict[str, Dict[str, Any]]:
        """（可选）这个 run 尚未收齐的派发记录 ``{tool_call_id: record}``；无则空字典。"""
        ...

    def clear_dispatches(self, run_id: str) -> None:
        """（可选）本步工具全部收齐：清掉登记。"""
        ...


@dataclass
class RunMeta:
    """``InMemoryRunStore.get_meta`` 的返回形态（产品层实现可自定义字段）。"""

    run_id: str
    owner_id: str
    session_id: str
    status: str
    created_at: float
    finished_at: Optional[float] = None
    resume_count: int = 0


class InMemoryRunStore:
    """``RunStore`` 的零配置参考实现（对齐 ``InMemoryDatabase``）—— 进程内 dict。

    足够跑通断线重连 / 打断 / 恢复的**全部**协议语义，用于示例、测试、单机小工具。
    真实部署换成跨进程存储（Redis 等）：日志段落盘、latest 索引、取消意愿键都是
    实现里的部署事实。**不跨进程**（进程一死就没了），所以别拿它上生产。
    """

    def __init__(self) -> None:
        self._buffers: Dict[str, List[str]] = {}
        self._meta: Dict[str, RunMeta] = {}
        self._stop: set[str] = set()
        self._latest: Dict[tuple[str, str], str] = {}
        self._dispatches: Dict[str, Dict[str, Dict[str, Any]]] = {}

    # 日志段 + 终态
    def create_run(self, run_id: str, owner_id: str, session_id: str) -> None:
        self._meta[run_id] = RunMeta(run_id, owner_id, session_id, "running", time.time())
        self._buffers.setdefault(run_id, [])
        self._latest[(owner_id, session_id)] = run_id

    def get_latest_run_id(self, owner_id: str, session_id: str) -> str:
        return self._latest.get((owner_id, session_id), "")

    def append_chunks(self, run_id: str, parts: List[str]) -> None:
        self._buffers.setdefault(run_id, []).extend(parts)

    def buffer_range(self, run_id: str, start: int) -> List[str]:
        return self._buffers.get(run_id, [])[max(0, start):]

    def buffer_len(self, run_id: str) -> int:
        return len(self._buffers.get(run_id, []))

    def replace_chunk(self, run_id: str, index: int, part: str) -> bool:
        """原地覆写第 index 段。越界一律拒绝（返回 False）而不是静默扩展 —— 调用方
        会据此退回追加，比写坏位置安全。"""
        buf = self._buffers.get(run_id)
        if buf is None or index < 0 or index >= len(buf):
            return False
        buf[index] = part
        return True

    def get_meta(self, run_id: str) -> Optional[RunMeta]:
        return self._meta.get(run_id)

    def mark_finished(self, run_id: str, status: str = "done") -> None:
        m = self._meta.get(run_id)
        if m is not None:
            m.status = status
            m.finished_at = time.time()

    def mark_interrupted(self, run_id: str) -> None:
        m = self._meta.get(run_id)
        if m is not None:
            m.status = "interrupted"

    # 打断意愿（跨进程/重启存活的那份；内存版仅进程内）
    def request_stop(self, run_id: str) -> None:
        self._stop.add(run_id)

    def stop_requested(self, run_id: str) -> bool:
        return run_id in self._stop

    # 恢复
    def list_active_run_ids(self) -> List[str]:
        return [rid for rid, m in self._meta.items() if m.status in ("running", "interrupted")]

    def mark_resuming(self, run_id: str) -> int:
        m = self._meta.get(run_id)
        if m is None:
            return 0
        m.status = "running"
        m.resume_count += 1
        return m.resume_count

    def delete_run(self, run_id: str) -> None:
        self._meta.pop(run_id, None)
        self._buffers.pop(run_id, None)
        self._dispatches.pop(run_id, None)

    # 派发登记
    def record_dispatch(self, run_id: str, tool_call_id: str, record: Dict[str, Any]) -> None:
        self._dispatches.setdefault(run_id, {}).setdefault(tool_call_id, {}).update(record)

    def pending_dispatches(self, run_id: str) -> Dict[str, Dict[str, Any]]:
        return {k: dict(v) for k, v in self._dispatches.get(run_id, {}).items()}

    def clear_dispatches(self, run_id: str) -> None:
        self._dispatches.pop(run_id, None)


__all__ = ["RunStore", "RunMeta", "InMemoryRunStore"]
