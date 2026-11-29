"""执行端掉线对账 —— 「这些登记在册的后台任务，还活着吗」。

登记表（会话运行集 + 设备反向索引）是**推断**出来的：执行端说「我开始跑了」就记一
笔，说「跑完了」就销一笔。这个推断唯一的破绽是**执行端没机会说完就消失了** ——
断电、拔网线、进程被 kill -9。此时登记还在，任务却早已不存在，前端 tab 永远挂着 ⏳。

两条收敛路径
------------

1. **重连快照差集**（快）：执行端重连后补发「我现在还在跑的任务」全量快照，
   与索引做差集，索引里有而快照里没有的即已死。断电重启是典型 —— 内存注册表清空，
   快照为空，该设备名下全部僵尸一次剔清。
2. **宽限逾期对账**（兜底）：执行端再没回来时，登记逾期由 sweeper 剔除。

路径 1 覆盖「回来了」，路径 2 覆盖「没回来」，合起来是全集。

对账的失败方向
--------------

两种错法的代价**不对称**：

- **误剔**（活着的任务被判死）：⏳ 提前熄灯，用户以为跑完了，结果与后续通知全丢，
  且**没有任何机制会把它恢复回来** —— 登记已删，执行端下次说话时对不上号。
- **漏剔**（死任务留在册上）：⏳ 多挂一会儿，但宽限 sweeper 90 秒内必然兜住。

所以判死必须要求**肯定的证据**：快照得是一份能读懂的列表，才允许拿它做差集。
读不懂的快照（字段缺失、类型不对、协议改了）一律**不判死**，交给 sweeper 走慢路 ——
慢 90 秒是小事，把用户正在跑的任务从面板上抹掉不是。
"""
from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple, cast

# 执行端 WS 掉线后给多久宽限等它重连（覆盖网抖 / server --reload 重启）。
# 逾期未回才对账其僵尸任务；断电重启的执行端通常在这之前就重连并靠快照差集收敛了。
EXECUTOR_PENDING_DEATH_GRACE_SECONDS = 90


class ExecutorReconciliationHold:
    """Delay timeout-based reconciliation until a maintenance window releases it."""

    def __init__(self, release_file: Path | None) -> None:
        if release_file is not None:
            if not release_file.is_absolute() or not release_file.parent.is_dir():
                raise ValueError("Executor reconciliation release file requires an existing absolute parent")
            if release_file.exists() or release_file.is_symlink():
                raise ValueError("Executor reconciliation release file must be fresh")
        self._release_file = release_file
        self._resume_at: float | None = None

    def ready(self, monotonic_now: float) -> bool:
        if self._release_file is None:
            return True
        if self._resume_at is None:
            if not self._release_file.is_file() or self._release_file.is_symlink():
                return False
            self._resume_at = monotonic_now + EXECUTOR_PENDING_DEATH_GRACE_SECONDS
        return monotonic_now >= self._resume_at


def parse_snapshot_task_ids(payload: Dict[str, Any]) -> Optional[Set[str]]:
    """从 task_snapshot 事件里读「当前还在跑的任务 id」。

    返回 ``None`` 表示**这份快照读不懂**，调用方不得据此判死（见模块头「失败方向」）。
    空集合与 ``None`` 是两件不同的事：

    - ``running_task_ids: []`` —— 执行端明确说「我这儿一个都没在跑」。断电重启后
      内存注册表清空正是这个形态，**必须**能触发全量剔除，否则最典型的场景失效。
    - 字段缺失 / 不是列表 —— 我们不知道它在跑什么。当成空集会把该设备名下所有活任务
      一次抹光，而这个错误不可恢复。
    """
    if not isinstance(payload, dict):  # pyright: ignore[reportUnnecessaryIsInstance] —— payload 来自执行端 WS 快照事件，标注是承诺非保证
        return None
    raw = payload.get("running_task_ids")
    if not isinstance(raw, list):
        return None
    raw_list = cast(List[Any], raw)
    # 先滤掉非字符串再 strip：str(None) 是 "None"，会混进一个假 id。
    return {t.strip() for t in raw_list if isinstance(t, str) and t.strip()}


def dead_tasks_from_snapshot(
    indexed: Sequence[Tuple[str, str]], live_task_ids: Optional[Set[str]]
) -> List[Tuple[str, str]]:
    """索引里有、快照里没有的任务 = 已死。``live_task_ids`` 为 ``None`` 时一律不判死。"""
    if live_task_ids is None:
        return []
    return [(conv_id, task_id) for (conv_id, task_id) in indexed if task_id not in live_task_ids]


def pending_death_deadline(
    now_epoch: float, grace_seconds: float = EXECUTOR_PENDING_DEATH_GRACE_SECONDS
) -> float:
    """执行端掉线时登记的对账到期时刻。"""
    return float(now_epoch) + float(grace_seconds)


def should_reconcile_disconnected(*, still_connected: bool) -> bool:
    """宽限到期的设备是否真要对账。

    到期只说明「登记的那次掉线过了 90 秒」，不说明「现在是断的」—— 中途重连过的设备
    此刻在连接表里。对一台正连着的执行端做对账 = 把它正在跑的任务全判死，属于误剔。
    """
    return not still_connected


__all__ = [
    "EXECUTOR_PENDING_DEATH_GRACE_SECONDS",
    "ExecutorReconciliationHold",
    "parse_snapshot_task_ids",
    "dead_tasks_from_snapshot",
    "pending_death_deadline",
    "should_reconcile_disconnected",
]
