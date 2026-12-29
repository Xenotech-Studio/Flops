"""
将 TTY 流（CSI 光标/擦除/清屏与 SGR 颜色）归一为控制语义执行后的静态文本。
与 FlopsDesktop/FlopsWeb 的 terminalOutputNormalize.js 行为对齐；无第三方依赖。
"""

from __future__ import annotations

import os
import re
from typing import Any, Dict, List, Optional, Tuple, cast


Token = Dict[str, str]  # {"t": "s", "raw": "..."} | {"t": "c", "ch": "..."}


# ── 护栏：有状态终端模拟器(_normalize_terminal_output_core)是按列定位的，单行 O(行长²)。
# 一条不带换行/大量 \r 覆盖的超大输出会把它打成 O(n²) 钉死事件循环（线上全站超时）。
# 故：只在「输入够小且无超长行」时跑模拟器；否则退化为 O(n) 的线性兜底（同 Claude Code
# stripAnsi 思路——笨但安全：\r 取每行最后一段近似覆盖语义、剥 CSI/OSC/控制符，颜色丢弃）。
_TERMNORM_OSC_RE = re.compile(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")
_TERMNORM_CSI_RE = re.compile(r"\x1b\[[0-9;:?]*[ -/]*[@-~]")
_TERMNORM_OTHER_ESC_RE = re.compile(r"\x1b[@-Z\\-_]|\x1b[ -/]*[0-9A-Za-z]")
_TERMNORM_CTRL_RE = re.compile(r"[\x00-\x09\x0b-\x1f\x7f]")
_TERMNORM_SGR = r"\x1b\[[0-9;:]*m"
_TERMNORM_SGR_RE = re.compile(_TERMNORM_SGR)
_TERMNORM_STATIC_RE = re.compile(rf"({_TERMNORM_SGR})|{_TERMNORM_CTRL_RE.pattern}")


def _termnorm_emulator_max_chars() -> int:
    try:
        return max(4096, int(os.environ.get("FLOPS_TERMNORM_EMULATOR_MAX_CHARS", "32768")))
    except (TypeError, ValueError):
        return 32768


def _termnorm_emulator_max_line() -> int:
    try:
        return max(512, int(os.environ.get("FLOPS_TERMNORM_EMULATOR_MAX_LINE", "4096")))
    except (TypeError, ValueError):
        return 4096


def _termnorm_has_overlong_line(s: str, limit: int) -> bool:
    last = -1
    for i, ch in enumerate(s):
        if ch == "\n":
            if i - last - 1 > limit:
                return True
            last = i
    return (len(s) - last - 1) > limit


def _cheap_linear_normalize(input_s: str) -> str:
    """O(n) 线性兜底：跳过按列定位的模拟器，只做控制符清理。用于超大/超长行输入。"""
    s = _TERMNORM_OSC_RE.sub("", input_s)
    out: List[str] = []
    for line in s.split("\n"):
        if "\r" in line:
            line = line.rsplit("\r", 1)[-1]
        line = _TERMNORM_CSI_RE.sub("", line)
        line = _TERMNORM_OTHER_ESC_RE.sub("", line)
        line = _TERMNORM_CTRL_RE.sub("", line)
        out.append(line)
    return "\n".join(out).rstrip("\n")


def _join_tokens(tokens: List[Token]) -> str:
    out: List[str] = []
    for t in tokens:
        if t["t"] == "s":
            out.append(t["raw"])
        else:
            out.append(t["ch"])
    return "".join(out)


def _erase_line_from_vcol(tokens: List[Token], vcol0: int) -> List[Token]:
    v = 0
    out: List[Token] = []
    pending: List[Token] = []
    for t in tokens:
        if t["t"] == "s":
            pending.append(t)
            continue
        if v < vcol0:
            out.extend(pending)
            out.append(t)
            pending = []
            v += 1
        else:
            pending = []
    return out


def _erase_line_to_vcol(tokens: List[Token], vcol0: int) -> List[Token]:
    v = 0
    out: List[Token] = []
    pending: List[Token] = []
    for t in tokens:
        if t["t"] == "s":
            pending.append(t)
            continue
        if v >= vcol0:
            out.extend(pending)
            out.append(t)
            pending = []
            v += 1
        else:
            pending = []
            v += 1
    return out


def _insert_sgr(tokens: List[Token], vcol0: int, raw: str) -> None:
    v = 0
    ti = 0
    while ti < len(tokens):
        t = tokens[ti]
        if t["t"] == "s":
            ti += 1
            continue
        if v == vcol0:
            break
        v += 1
        ti += 1
    tokens.insert(ti, {"t": "s", "raw": raw})


def _put_char(tokens: List[Token], vcol0: int, ch: str) -> None:
    v = 0
    ti = 0
    while ti < len(tokens):
        t = tokens[ti]
        if t["t"] == "s":
            ti += 1
            continue
        if v == vcol0:
            break
        v += 1
        ti += 1
    if ti < len(tokens) and tokens[ti]["t"] == "c":
        tokens[ti] = {"t": "c", "ch": ch}
    else:
        tokens.insert(ti, {"t": "c", "ch": ch})


def _parse_csi(s: str, esc_idx: int) -> Optional[Tuple[str, str, str, int]]:
    if esc_idx >= len(s) or ord(s[esc_idx]) != 0x1B or esc_idx + 1 >= len(s) or s[esc_idx + 1] != "[":
        return None
    j = esc_idx + 2
    while j < len(s):
        ch = s[j]
        code = ord(ch)
        if 0x40 <= code <= 0x7E:
            raw = s[esc_idx : j + 1]
            param_str = s[esc_idx + 2 : j]
            return raw, param_str, ch, j + 1
        j += 1
    return None


def _parse_nums(param_str: str) -> List[int]:
    if not param_str or param_str.startswith("?"):
        return []
    out: List[int] = []
    for p in param_str.split(";"):
        if not p:
            out.append(0)
        else:
            try:
                out.append(int(p))
            except ValueError:
                out.append(0)
    return out


def _skip_osc(s: str, esc_idx: int) -> Optional[int]:
    if esc_idx >= len(s) or ord(s[esc_idx]) != 0x1B or esc_idx + 1 >= len(s) or s[esc_idx + 1] != "]":
        return None
    j = esc_idx + 2
    while j < len(s):
        if s[j] == "\x07":
            return j + 1
        if s[j] == "\x1b" and j + 1 < len(s) and s[j + 1] == "\\":
            return j + 2
        j += 1
    return len(s)


def _strip_incomplete_escape_suffix(s: str) -> str:
    """工具终态不保留尚未收齐的末尾控制序列。"""
    esc = "\x1b"
    li = s.rfind(esc)
    if li < 0:
        return s
    suf = s[li:]
    if len(suf) == 1:
        return s[:li]
    c1 = suf[1]
    if c1 == "[":
        for i in range(2, len(suf)):
            code = ord(suf[i])
            if 0x40 <= code <= 0x7E:
                return s
        return s[:li]
    if c1 == "]":
        rest = suf[2:]
        if "\x07" in rest:
            return s
        if esc + "\\" in rest:
            return s
        return s[:li]
    if len(suf) == 2:
        code = ord(suf[1])
        if 0x40 <= code <= 0x5F:
            return s
    if len(suf) >= 2 and c1 in "()#":
        if len(suf) < 3:
            return s[:li]
    return s


def normalize_terminal_output(input_s: str, *, keep_sgr: bool = True) -> str:
    if not isinstance(input_s, str) or not input_s:  # pyright: ignore[reportUnnecessaryIsInstance] —— 运行时防御：上游工具结果字段来自 Any
        return ""
    # 静态文本可以包含 SGR 颜色。无论大小，已生成的终态都直接复用。
    plain = _TERMNORM_SGR_RE.sub("", input_s) if "\x1b" in input_s else input_s
    if not _TERMNORM_CTRL_RE.search(plain):
        return (input_s if keep_sgr else plain).rstrip("\n")

    body = _strip_incomplete_escape_suffix(input_s.replace("\r\n", "\n"))
    if len(body) > _termnorm_emulator_max_chars() or _termnorm_has_overlong_line(
        body, _termnorm_emulator_max_line()
    ):
        return _cheap_linear_normalize(body)
    rendered = _normalize_terminal_output_core(body, keep_sgr=keep_sgr)
    return _TERMNORM_STATIC_RE.sub(r"\1" if keep_sgr else "", rendered).rstrip("\n")


def _normalize_terminal_output_core(input_s: str, *, keep_sgr: bool = True) -> str:
    if not input_s:
        return ""

    lines: List[List[Token]] = [[]]
    row = 0
    vcol = 0

    def ensure_row(r: int) -> None:
        nonlocal lines
        while len(lines) <= r:
            lines.append([])

    i = 0
    n = len(input_s)
    while i < n:
        c0 = input_s[i]
        code0 = ord(c0)

        if c0 == "\r":
            vcol = 0
            i += 1
            continue
        if c0 == "\n":
            row += 1
            ensure_row(row)
            vcol = 0
            i += 1
            continue
        if c0 == "\b":
            vcol = max(0, vcol - 1)
            i += 1
            continue
        if c0 == "\t":
            tab = 8
            vcol = vcol + tab - (vcol % tab)
            i += 1
            continue

        if code0 == 0x1B:
            osc_end = _skip_osc(input_s, i)
            if osc_end is not None and i + 1 < n and input_s[i + 1] == "]":
                i = osc_end
                continue

            csi = _parse_csi(input_s, i)
            if not csi:
                ensure_row(row)
                _put_char(lines[row], vcol, c0)
                vcol += 1
                i += 1
                continue

            raw, param_str, final, end = csi
            i = end

            if param_str.startswith("?"):
                continue

            nums = _parse_nums(param_str)
            n0 = nums[0] if nums else 0
            n1 = nums[1] if len(nums) > 1 else 0

            if final == "m":
                if keep_sgr:
                    ensure_row(row)
                    _insert_sgr(lines[row], vcol, raw)
                continue

            ensure_row(row)

            if final == "A":
                row = max(0, row - (n0 or 1))
                continue
            if final in ("B", "e"):
                row += n0 or 1
                ensure_row(row)
                continue
            if final in ("C", "a"):
                vcol += n0 or 1
                continue
            if final == "D":
                vcol = max(0, vcol - (n0 or 1))
                continue
            if final == "E":
                row += n0 or 1
                ensure_row(row)
                vcol = 0
                continue
            if final == "F":
                row = max(0, row - (n0 or 1))
                vcol = 0
                continue
            if final == "G":
                vcol = max(0, (n0 or 1) - 1)
                continue
            if final in ("H", "f"):
                rr = (n0 or 1) - 1
                cc = (n1 or 1) - 1
                row = max(0, rr)
                ensure_row(row)
                vcol = max(0, cc)
                continue

            if final == "J":
                mode = n0
                if mode in (2, 3):
                    lines = [[]]
                    row = 0
                    vcol = 0
                    continue
                if mode == 1:
                    for r in range(0, row):
                        lines[r] = []
                    lines[row] = _erase_line_to_vcol(lines[row], vcol)
                    for r in range(row + 1, len(lines)):
                        lines[r] = []
                    continue
                lines[row] = _erase_line_from_vcol(lines[row], vcol)
                for r in range(row + 1, len(lines)):
                    lines[r] = []
                continue

            if final == "K":
                mode = n0
                if mode == 1:
                    lines[row] = _erase_line_to_vcol(lines[row], vcol)
                    continue
                if mode == 2:
                    lines[row] = []
                    continue
                lines[row] = _erase_line_from_vcol(lines[row], vcol)
                continue

            if final in ("S", "T", "L", "M", "@", "s", "u"):
                continue
            continue

        ch = c0
        adv = 1
        if 0xD800 <= code0 <= 0xDBFF and i + 1 < n:
            c1 = input_s[i + 1]
            c1c = ord(c1)
            if 0xDC00 <= c1c <= 0xDFFF:
                ch = c0 + c1
                adv = 2

        ensure_row(row)
        _put_char(lines[row], vcol, ch)
        vcol += 1
        i += adv

    while len(lines) > 1 and _join_tokens(lines[-1]) == "":
        lines.pop()

    return "\n".join(_join_tokens(L) for L in lines)


def normalize_tool_result_terminal_fields(result: Any, *, keep_sgr: bool = True) -> Any:
    if result is None or not isinstance(result, dict):
        return result
    out: Dict[str, Any] = dict(cast(Dict[str, Any], result))
    for key in ("stdout", "stderr"):
        v: Any = out.get(key)
        if isinstance(v, str) and v:
            out[key] = normalize_terminal_output(v, keep_sgr=keep_sgr)
    return out


# 折叠后仍保留的 stdout/stderr 尾部上限（字符）。
EXEC_TERMINAL_FOLDED_TAIL_CAP = 12000


def finalize_exec_terminal_result(
    result: Any,
    *,
    raw_stream_stdout: Optional[str] = None,
    cap: int = EXEC_TERMINAL_FOLDED_TAIL_CAP,
) -> Any:
    """把 exec 类工具结果归一为「折叠后的最终态」——agent 读取、token 统计、是否需要截断均以此版本为准。
    1) 若提供完整流式原始 stdout（raw_stream_stdout，未被执行端 [-12000:] 截断过），用它覆盖 result.stdout，
       使折叠发生在「完整原始输出」上，而非已被截断的尾段；
    2) 折叠 stdout/stderr 的终端控制符（\\r 回车覆盖 / \\b / CSI 光标擦除等，keep_sgr 保留颜色供前端着色）；
    3) 折叠后仍超 cap，才在「折叠版」基础上按末尾截断——即先折叠再按最终态计数/截断，不对未折叠版下手。
    非 dict 原样返回。（原 server.py `_finalize_exec_terminal_result`，随 Run 统一第 8 步搬入。）"""
    if not isinstance(result, dict):
        return result
    out: Dict[str, Any] = dict(cast(Dict[str, Any], result))
    if isinstance(raw_stream_stdout, str) and raw_stream_stdout:
        out["stdout"] = raw_stream_stdout
    normalized: Any = normalize_tool_result_terminal_fields(out, keep_sgr=True)
    if isinstance(normalized, dict):
        out = cast(Dict[str, Any], normalized)
        for _k in ("stdout", "stderr"):
            _v: Any = out.get(_k)
            if isinstance(_v, str) and len(_v) > cap:
                start = len(_v) - cap
                # 截断点落在颜色序列内部时，跳过整段序列。
                for sgr in _TERMNORM_SGR_RE.finditer(_v):
                    if sgr.start() >= start:
                        break
                    if sgr.end() > start:
                        start = sgr.end()
                        break
                out[_k] = _v[start:]
        return out
    return normalized
