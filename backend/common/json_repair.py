"""LLM 工具参数 JSON 修复（纯函数）：括号配平检测与未引号值修补。
原 server.py，随 driver 收尾战役迁入。"""
from __future__ import annotations

import json
from typing import List, Optional

def _json_brackets_balanced(s: str) -> bool:  # pyright: ignore[reportUnusedFunction] —— 跨模块使用（server.py / conversation_system.flops_runner 导入）
    """粗判 JSON 字符串的 {}/[] 是否配平（忽略字符串字面量内部的括号）。

    配平 => 结构完整，多半不是"传输被截断"，而是语法非法（如某字段值缺引号）；
    不配平 => 尾部残缺，典型是流式响应被中断 / idle timeout 收到半截。
    """
    depth = 0
    in_str = False
    esc = False
    for ch in s:
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch in "{[":
            depth += 1
        elif ch in "}]":
            depth -= 1
            if depth < 0:
                return False
    return depth == 0 and not in_str


def _try_repair_unquoted_json_values(s: str) -> Optional[str]:  # pyright: ignore[reportUnusedFunction] —— 跨模块使用（server.py / conversation_system.flops_runner 导入）
    """容错修复：给对象里"冒号后未加引号的裸字符串值"补上引号后重试解析。

    典型畸形（某些模型在 CJK + 全角标点混排时偶发）：
        {"a": ["x"], "search_goal": 全面调研…信息, "search_mode": "y"}
    其中 search_goal 的值裸奔无引号。这里逐字符扫描，遇到对象层的 `:` 后若下一个
    非空白字符不是合法 JSON 值起始（" { [ - 0-9 t/f/n），就把该值一路读到同层的
    下一个 `,` / `}` / `]`，去掉首尾空白后整体用引号包起来（转义内部 " 与 \\）。
    修复后能 json.loads 成对象才返回修复串，否则返回 None（交给上层判失败）。
    """
    if not s or ":" not in s:
        return None
    out: List[str] = []
    i = 0
    n = len(s)
    in_str = False
    esc = False
    repaired = False
    _value_start = set('"{[-0123456789tfn')
    while i < n:
        ch = s[i]
        if in_str:
            out.append(ch)
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            i += 1
            continue
        if ch == '"':
            in_str = True
            out.append(ch)
            i += 1
            continue
        if ch != ":":
            out.append(ch)
            i += 1
            continue
        # 命中对象层的冒号：向后跳过空白，看值的起始字符
        out.append(ch)
        i += 1
        j = i
        while j < n and s[j] in " \t\r\n":
            out.append(s[j])
            j += 1
        if j >= n:
            i = j
            break
        if s[j] in _value_start:
            # 合法值起始，原样交给下一轮扫描
            i = j
            continue
        # 裸值：读到同层的 , / } / ]（不进字符串内部；此处裸值本就无引号）
        k = j
        while k < n and s[k] not in ",}]":
            k += 1
        raw = s[j:k].rstrip()
        trailing_ws = s[j + len(raw):k]  # 被 rstrip 掉的尾随空白，补回以保持位置
        esc_val = raw.replace("\\", "\\\\").replace('"', '\\"')
        # 去掉裸值内部可能的裸控制字符换行，避免再次非法
        esc_val = esc_val.replace("\r", "\\r").replace("\n", "\\n").replace("\t", "\\t")
        out.append('"' + esc_val + '"' + trailing_ws)
        repaired = True
        i = k
    if not repaired:
        return None
    candidate = "".join(out)
    try:
        obj: object = json.loads(candidate)
    except Exception:
        return None
    if not isinstance(obj, dict):
        return None
    return candidate
