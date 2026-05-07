"""
将 TTY 流（CSI 光标/擦除/清屏与 SGR 颜色）归一为控制语义执行后的静态文本。
与 FlopsDesktop/FlopsWeb 的 terminalOutputNormalize.js 行为对齐；无第三方依赖。
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Tuple


Token = Dict[str, str]  # {"t": "s", "raw": "..."} | {"t": "c", "ch": "..."}


def _join_tokens(tokens: List[Token]) -> str:
    out = []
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


def _split_incomplete_escape_suffix(s: str) -> Tuple[str, str]:
    """流式 chunk 可能在 ESC/CSI/OSC 中间截断；末尾不完整序列不参与模拟，原样拼回。"""
    esc = "\x1b"
    li = s.rfind(esc)
    if li < 0:
        return s, ""
    suf = s[li:]
    if len(suf) == 1:
        return s[:li], suf
    c1 = suf[1]
    if c1 == "[":
        for i in range(2, len(suf)):
            code = ord(suf[i])
            if 0x40 <= code <= 0x7E:
                return s, ""
        return s[:li], suf
    if c1 == "]":
        rest = suf[2:]
        if "\x07" in rest:
            return s, ""
        if esc + "\\" in rest:
            return s, ""
        return s[:li], suf
    if len(suf) == 2:
        code = ord(suf[1])
        if 0x40 <= code <= 0x5F:
            return s, ""
    if len(suf) >= 2 and c1 in "()#":
        if len(suf) < 3:
            return s[:li], suf
    return s, ""


def normalize_terminal_output(input_s: str, *, keep_sgr: bool = True) -> str:
    if not isinstance(input_s, str) or not input_s:
        return ""
    body, suffix = _split_incomplete_escape_suffix(input_s)
    return _normalize_terminal_output_core(body, keep_sgr=keep_sgr) + suffix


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
    out = dict(result)
    for key in ("stdout", "stderr"):
        v = out.get(key)
        if isinstance(v, str) and v:
            out[key] = normalize_terminal_output(v, keep_sgr=keep_sgr)
    return out
