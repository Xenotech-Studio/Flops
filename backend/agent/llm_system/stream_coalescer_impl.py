"""
chat_v2 服务端：对同一 run 的 SSE 在写入 buffer 时做与前端等价的按块合并，
减少回放 buffer 条数；实时订阅侧仍推送合并前的原始条，并在 JSON 上附加 `_replay_from`
（或流末尾 `v2_buffer_cursor`）以便客户端 replay_from 与 buffer 下标一致。

与 FlopsWeb `toolResultPatch.js` 的 mergeToolResultChunk 语义对齐。
"""
from __future__ import annotations

import json
import os
import time
from typing import Any, Callable, Dict, List, Optional, cast

from flops_agent import LogWrite

# 合并中的 tool_result_chunk 每隔这么久向 buffer 落一条「累计快照」：
# 否则长跑工具（如 subagent 几分钟全是 trc）期间 pending 一直不落 buffer，
# 中途 reload/重连的订阅者重放不到任何已发生的工具直播（卡片只剩"正在输出…"）。
# 快照是 set 整键覆盖语义（stdout/agent_blocks 均为 pending 起点以来的累计），重放逐条覆盖等价于终态。
_TRC_SNAPSHOT_INTERVAL_SECONDS = 2.0

# 这些快照**原地覆写同一个 buffer 位置**（LogWrite.replaces_open_slot），不逐份追加。
#
# 逐份追加是 O(n²)：第 k 份携带前 2k 秒的全量输出，n 份加起来 ≈ n/2 × 终态大小。线上
# 实测一个 9 分钟的 subagent run 已有 57 份快照 / 1.92MB，而终态只有 0.063MB（30 倍冗余）；
# 40 分钟的装环境命令外推到 ~1200 份、GB 级 —— 既撑爆 Redis，刷新对话时又要把这上千帧
# 逐帧重放给客户端（用户看到的「把过去 40 分钟快进演绎一遍」）。
#
# 覆写之所以成立：快照是 set 整键覆盖语义，后一份完全包含前一份，只留最新一份**无损**。
# 而 LSET 不改变 LIST 长度、不移动元素，所以 replay_from（= LIST 绝对下标）语义原封不动。
#
# 灰度开关：设 FLOPS_CHATV2_INPLACE_SNAPSHOT=0 一秒退回「逐份追加」的历史行为。
_INPLACE_SNAPSHOT_ENV = "FLOPS_CHATV2_INPLACE_SNAPSHOT"

# 快照里 stdout 的滚动尾部上限。快照**只喂 UI 回放** —— 模型读的是落库路径产出的折叠
# 终态（finalize_exec_terminal_result，12000 字符），最终 tool_result 事件也会整份覆盖它。
# 不封顶的话，一条 40 分钟的进度条命令能把单份快照堆到几十 MB，每 2 秒 LSET 一次就是几十
# GB 的写流量 —— 存储治好了，写放大还在。256KB 远超任何终端视口，回放观感无损。
# 与 tools/chat_dispatch._EXEC_STREAM_RAW_ACCUM_CAP 同口径。
_TRC_SNAPSHOT_STDOUT_TAIL_CAP = 262144


def _inplace_snapshot_enabled() -> bool:
    """每次读环境变量（而非模块加载时定死）：热更新改配置即刻生效，回退不用重启。"""
    return str(os.environ.get(_INPLACE_SNAPSHOT_ENV, "1")).strip().lower() not in ("0", "false", "no")


def _get_at_path(root: Any, path_str: str) -> Any:
    if not path_str:
        return root
    cur: Any = root
    for p in path_str.split("."):
        if not p:
            continue
        if cur is None or not isinstance(cur, (dict, list)):
            return None
        if p.isdigit() and isinstance(cur, list):
            cur = cast(List[Any], cur)[int(p)]
        elif isinstance(cur, dict):
            cur = cast(Dict[str, Any], cur).get(p)
        else:
            return None
    return cur


def _set_at_path(root: Any, path_str: str, value: Any) -> None:
    parts = [x for x in path_str.split(".") if x]
    if not parts:
        return
    cur: Any = root
    for i, p in enumerate(parts[:-1]):
        nxt = parts[i + 1]
        next_is_index = nxt.isdigit()
        if p.isdigit() and isinstance(cur, list):
            cur = cast(List[Any], cur)
            idx = int(p)
            while len(cur) <= idx:
                cur.append([] if next_is_index else {})
            if cur[idx] is None or not isinstance(cur[idx], (dict, list)):
                cur[idx] = [] if next_is_index else {}
            cur = cur[idx]
        elif isinstance(cur, dict):
            cur = cast(Dict[str, Any], cur)
            if p not in cur or cur[p] is None or not isinstance(cur[p], (dict, list)):
                cur[p] = [] if next_is_index else {}
            cur = cur[p]
    last = parts[-1]
    if last.isdigit() and isinstance(cur, list):
        cur = cast(List[Any], cur)
        idx = int(last)
        while len(cur) <= idx:
            cur.append(None)
        cur[idx] = value
    elif isinstance(cur, dict):
        cast(Dict[str, Any], cur)[last] = value


def _append_at_path(root: Any, path_str: str, suffix: Any) -> None:
    # suffix 来自上游 patch 的 Any 字段（chunk["value"]），标注 str 只是契约，运行时防非 str
    if not isinstance(suffix, str):  # pyright: ignore[reportUnnecessaryIsInstance]
        suffix = str(suffix or "")
    cur = _get_at_path(root, path_str)
    if cur is None:
        nxt = suffix
    elif isinstance(cur, str):
        nxt = cur + suffix
    else:
        nxt = str(cur) + suffix
    if cur is None and not path_str:
        return
    _set_at_path(root, path_str, nxt)


def apply_tool_result_patches(result: Any, patches: Any) -> Dict[str, Any]:
    out: Dict[str, Any]
    if not isinstance(result, dict):
        out = {}
    else:
        out = {**cast(Dict[str, Any], result)}
    if patches is None:
        return out
    lst: List[Any] = cast(List[Any], patches) if isinstance(patches, list) else [patches]
    for p in lst:
        if not isinstance(p, dict):
            continue
        p = cast(Dict[str, Any], p)
        op = p.get("op")
        path = p.get("path") if isinstance(p.get("path"), str) else ""
        if not path:
            continue
        if op == "append":
            _append_at_path(out, path, p.get("value", ""))
        elif op == "set":
            _set_at_path(out, path, p.get("value"))
    return out


def _merge_attachment_transfer(prev_at: Any, inc_at: Any) -> Dict[str, Any]:
    """合并 stream_meta 分条上报的 attachment_transfer（含 server_receive / cos_upload 子对象）。"""
    out: Dict[str, Any] = dict(cast(Dict[str, Any], prev_at)) if isinstance(prev_at, dict) else {}
    if not isinstance(inc_at, dict):
        return out
    inc_at = cast(Dict[str, Any], inc_at)
    for k, v in inc_at.items():
        if k in ("server_receive", "cos_upload") and isinstance(v, dict):
            base = out.get(k)
            bdict = dict(cast(Dict[str, Any], base)) if isinstance(base, dict) else {}
            out[k] = {**bdict, **cast(Dict[str, Any], v)}
        elif v is not None:
            out[k] = v
    return out


def merge_tool_result_chunk(
    prev_result: Optional[Dict[str, Any]], chunk: Dict[str, Any]
) -> Dict[str, Any]:
    result: Dict[str, Any] = {**prev_result} if prev_result is not None else {}
    if chunk.get("patches") is not None:
        result = apply_tool_result_patches(result, chunk.get("patches"))
    _stdout_append = chunk.get("stdout_append")
    if isinstance(_stdout_append, str):
        _merged_stdout = str(result.get("stdout") or "") + _stdout_append
        # 滚动封顶：只留末尾。见 _TRC_SNAPSHOT_STDOUT_TAIL_CAP —— 这份累计态只供 UI 回放，
        # 模型侧的完整/折叠输出走的是另一条累积器（runner 的 acc_partial）。
        if len(_merged_stdout) > _TRC_SNAPSHOT_STDOUT_TAIL_CAP:
            _merged_stdout = _merged_stdout[-_TRC_SNAPSHOT_STDOUT_TAIL_CAP:]
        result["stdout"] = _merged_stdout
    _set = chunk.get("set")
    if isinstance(_set, dict):
        s = dict(cast(Dict[str, Any], _set))
        if "attachment_transfer" in s:
            s["attachment_transfer"] = _merge_attachment_transfer(
                result.get("attachment_transfer"), s["attachment_transfer"]
            )
        result = {**result, **s}
    _readings_by_url = chunk.get("readings_by_url")
    if isinstance(_readings_by_url, dict):
        base = result.get("readings")
        rbu2: Dict[str, Any] = {**cast_dict(base), **cast_dict(_readings_by_url)}
        result = {**result, "readings": rbu2}
    _pages_by_url = chunk.get("pages_by_url")
    if isinstance(_pages_by_url, dict):
        base = result.get("pages")
        pbu2: Dict[str, Any] = {**cast_dict(base), **cast_dict(_pages_by_url)}
        result = {**result, "pages": pbu2}
    return result


def cast_dict(x: Any) -> Dict[str, Any]:
    return cast(Dict[str, Any], x) if isinstance(x, dict) else {}


def _is_pure_content_stream(d: Dict[str, Any]) -> bool:
    if d.get("error"):
        return False
    if d.get("type") is not None:
        return False
    if "content" not in d or not isinstance(d.get("content"), str):
        return False
    keys = set(d.keys())
    if not keys <= {"content", "done", "llm_call"}:
        return False
    return True


def _merge_content_dict(a: Dict[str, Any], b: Dict[str, Any]) -> Dict[str, Any]:
    c1 = a.get("content", "") or ""
    c2 = b.get("content", "") or ""
    out = {**a, "content": c1 + c2, "done": b.get("done", False)}
    return out


def _format_sse(d: Dict[str, Any]) -> str:
    return f"data: {json.dumps(d, ensure_ascii=False)}\n\n"


def _parse_data_json(chunk: str) -> Optional[Dict[str, Any]]:
    s = chunk.strip()
    if not s.startswith("data:"):
        return None
    raw = s[5:].strip()
    if not raw:
        return None
    try:
        j = json.loads(raw)
    except (json.JSONDecodeError, TypeError, ValueError):
        return None
    return cast(Dict[str, Any], j) if isinstance(j, dict) else None


def sse_inject_replay_cursor(chunk: str, buf_len: int) -> str:
    """为实时订阅 SSE 注入 `_replay_from`（当前已写入 buffer 的条数），供重连对齐。"""
    d = _parse_data_json(chunk)
    if not isinstance(d, dict):
        return chunk
    if d.get("type") == "v2_buffer_cursor":
        return chunk
    out = dict(d)
    out["_replay_from"] = int(buf_len)
    return _format_sse(out)


class ChatV2StreamCoalescer:
    """
    对 generate_response 产出的逐条 SSE 做合并：合并结果只进 buffer；
    实时订阅在 server 侧另发未经合并的原始条（见 sse_inject_replay_cursor）。
    """

    def __init__(self, *, protect_frame: Optional[Callable[[str], str]] = None) -> None:
        self._protect_frame = protect_frame
        self._pending: Optional[Dict[str, Any]] = None
        self._call_identity: Optional[Dict[str, Any]] = None
        self._kind: Optional[str] = None  # "content" | "trc" | "tcd"
        # trc: _pending is merged result dict + index; we store in _trc_index, _trc_merged
        self._trc_index: int = 0
        self._trc_merged: Dict[str, Any] = {}
        # 周期快照计时：pending trc 起点 / 上次快照时间（见 _TRC_SNAPSHOT_INTERVAL_SECONDS）
        self._trc_last_snapshot_ts: float = 0.0
        # 上一次落进槽位的快照原文：完全相同就跳过这次覆写（local_task_wait 这类空转
        # 工具每 2 秒都在发同样的内容，写它纯属浪费 Redis）。
        self._trc_last_snapshot_payload: Optional[str] = None
        # tcd: _tcd_index, _tcd_args
        self._tcd_index: int = 0
        self._tcd_args: str = ""

    def set_protect_frame(self, protect_frame: Optional[Callable[[str], str]]) -> None:
        """Install or clear the per-frame buffer protector (e.g. K_conv AES-GCM sealing)."""
        self._protect_frame = protect_frame

    def _trc_snapshot_sse(self) -> str:
        return _format_sse(
            {
                **({"llm_call": self._call_identity} if self._call_identity else {}),
                "type": "tool_result_chunk",
                "index": int(self._trc_index),
                "set": self._trc_merged,
            }
        )

    def _trc_snapshot_part(self, payload: str) -> Any:
        """快照段：开着原地覆写就包成 LogWrite（覆写槽位），否则退回裸字符串（追加）。"""
        return LogWrite(payload, replaces_open_slot=True) if _inplace_snapshot_enabled() else payload

    def _flush_pending(self) -> List[Any]:
        out: List[Any] = []
        if not self._kind:
            return out
        if self._kind == "content" and self._pending:
            out.append(_format_sse(self._pending))
        elif self._kind == "trc":
            # 收尾这份**一定要吐**（哪怕与上一份逐字节相同）：它既是该窗口的终态，也是
            # finish() 判断要不要给在线订阅者补 v2_buffer_cursor 尾帧的依据。
            out.append(self._trc_snapshot_part(self._trc_snapshot_sse()))
        elif self._kind == "tcd":
            out.append(
                _format_sse(
                    {
                        **({"llm_call": self._call_identity} if self._call_identity else {}),
                        "type": "tool_call_delta",
                        "index": int(self._tcd_index),
                        "arguments_delta": self._tcd_args,
                    }
                )
            )
        self._clear_pending()
        return out

    def _clear_pending(self) -> None:
        self._kind = None
        self._call_identity = None
        self._pending = None
        self._trc_merged = {}
        self._trc_index = 0
        self._trc_last_snapshot_ts = 0.0
        self._trc_last_snapshot_payload = None
        self._tcd_args = ""
        self._tcd_index = 0

    def can_merge_trc(self, a: Optional[str], d: Dict[str, Any]) -> bool:
        if a != "trc" or d.get("type") != "tool_result_chunk":
            return False
        try:
            idx = int(d.get("index", 0))
        except (TypeError, ValueError):
            return False
        if idx != int(self._trc_index):
            return False
        # attachment_transfer（本地↔附件进度）需逐条到达前端；合并会导致直到 tool_result 才 flush，界面长时间无进度。
        inc_set = d.get("set")
        if isinstance(inc_set, dict) and "attachment_transfer" in inc_set:
            return False
        if "attachment_transfer" in self._trc_merged:
            return False
        return True

    def feed(self, event: str) -> List[Any]:
        return self._protect_parts(self._feed(event))

    def _protect_parts(self, parts: List[Any]) -> List[Any]:
        protect = self._protect_frame
        if protect is None:
            return parts
        return [
            LogWrite(protect(part.event), replaces_open_slot=part.replaces_open_slot)
            if isinstance(part, LogWrite) else protect(part)
            for part in parts
        ]

    def _feed(self, chunk: str) -> List[Any]:
        # 元素多为裸 SSE 字符串（追加语义）；trc 滚动快照是 LogWrite（覆写槽位）。
        out: List[Any] = []
        d = _parse_data_json(chunk)
        if d is None:
            out.extend(self._flush_pending())
            out.append(chunk)
            return out

        # 非合并类或切换：先冲掉 pending
        def classify_mergeable() -> Optional[str]:
            if _is_pure_content_stream(d):
                return "content"
            if d.get("type") == "tool_result_chunk" and "index" in d:
                return "trc"
            if d.get("type") == "tool_call_delta" and "index" in d:
                return "tcd"
            return None

        if self._kind and d.get("llm_call") != self._call_identity:
            out.extend(self._flush_pending())
        k = classify_mergeable()

        if k == "content" and self._kind == "content" and self._pending and _is_pure_content_stream(d):
            self._pending = _merge_content_dict(self._pending, d)
            return out

        if k == "trc" and self.can_merge_trc(self._kind, d):
            self._trc_merged = merge_tool_result_chunk(self._trc_merged, d)
            # 长跑工具期间周期性把累计快照落 buffer（不清空、继续累计），让中途重连者重放得到已发生的直播。
            # 这些快照共用一个 buffer 位置、逐次覆写（见 _TRC_SNAPSHOT_STDOUT_TAIL_CAP 上方的说明）。
            now = time.time()
            if now - self._trc_last_snapshot_ts >= _TRC_SNAPSHOT_INTERVAL_SECONDS:
                self._trc_last_snapshot_ts = now
                payload = self._trc_snapshot_sse()
                if payload != self._trc_last_snapshot_payload:
                    self._trc_last_snapshot_payload = payload
                    out.append(self._trc_snapshot_part(payload))
            return out

        if k == "tcd" and self._kind == "tcd" and d.get("type") == "tool_call_delta":
            try:
                idx2 = int(d.get("index", 0))
            except (TypeError, ValueError):
                idx2 = -1
            if idx2 == int(self._tcd_index):
                self._tcd_args += str(d.get("arguments_delta") or "")
                return out

        out.extend(self._flush_pending())

        self._call_identity = d.get("llm_call")
        k2 = classify_mergeable()
        if k2 == "content":
            self._kind = "content"
            self._pending = dict(d)
            return out
        if k2 == "trc":
            self._kind = "trc"
            self._trc_index = int(d.get("index", 0))
            self._trc_merged = merge_tool_result_chunk({}, d)
            self._trc_last_snapshot_ts = time.time()
            self._trc_last_snapshot_payload = None
            return out
        if k2 == "tcd":
            self._kind = "tcd"
            self._tcd_index = int(d.get("index", 0))
            self._tcd_args = str(d.get("arguments_delta") or "")
            return out

        out.append(_format_sse(d))
        return out

    def flush(self) -> List[Any]:
        return self._protect_parts(self._flush_pending())
