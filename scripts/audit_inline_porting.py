"""删除内联老循环前的移植完整性审计。

把内联块（15396-17778）里调用的所有函数/方法名，与 kernel 侧（kernel 块
14483-15396 + _FlopsRunHooks + _FlopsAgentHooks 全部方法体）做差集。
出现在内联、不出现在 kernel 侧的调用 = 可能漏移植的行为（挂起重入
apply_resume_user_interaction 当初就是这样漏掉的）。
"""
import ast
import sys
from pathlib import Path

SRC = Path("/home/ubuntu/flowseries/Flops/server.py").read_text(encoding="utf-8")
lines = SRC.split("\n")

# 行号会随改动漂移：从标记注释自动定位
def _find(marker: str) -> int:
    for i, l in enumerate(SRC.split("\n"), 1):
        if marker in l:
            return i
    raise SystemExit(f"找不到标记: {marker}")


KERNEL_START = _find("kernel flip（FLOPS_CHATV2_KERNEL_LOOP")
KERNEL_END = _find("kernel flip 块结束")
INLINE_START = KERNEL_END
INLINE_END = _find("            except Exception as e:")


def calls_in(text: str) -> set[str]:
    """文本片段里被调用的名字（f(...) 与 obj.f(...) 都算）。"""
    out: set[str] = set()
    try:
        tree = ast.parse(text)
    except SyntaxError:
        # 片段缩进不完整 → 退化到逐行正则
        import re
        for m in re.finditer(r"(?<![\w.])([A-Za-z_]\w*)\s*\(", text):
            out.add(m.group(1))
        for m in re.finditer(r"\.([A-Za-z_]\w*)\s*\(", text):
            out.add(m.group(1))
        return out
    for n in ast.walk(tree):
        if isinstance(n, ast.Call):
            f = n.func
            if isinstance(f, ast.Name):
                out.add(f.id)
            elif isinstance(f, ast.Attribute):
                out.add(f.attr)
    return out


def slice_lines(a: int, b: int) -> str:
    return "\n".join(lines[a - 1 : b])


inline_txt = slice_lines(INLINE_START, INLINE_END)
kernel_txt = slice_lines(KERNEL_START, KERNEL_END)

# hooks 类体：_FlopsAgentHooks + _FlopsRunHooks
tree = ast.parse(SRC)
hooks_txt = ""
for node in tree.body:
    if isinstance(node, ast.ClassDef) and node.name in ("_FlopsAgentHooks", "_FlopsRunHooks"):
        hooks_txt += "\n" + ast.get_source_segment(SRC, node)

inline_calls = calls_in(inline_txt)
kernel_calls = calls_in(kernel_txt) | calls_in(hooks_txt)

# 噪音：Python 内建 / 常见工具方法 / 纯本地闭包
NOISE = {
    "len", "str", "int", "float", "bool", "list", "dict", "set", "tuple", "print",
    "isinstance", "getattr", "hasattr", "setattr", "range", "enumerate", "sorted",
    "min", "max", "sum", "abs", "round", "any", "all", "type", "repr", "id",
    "append", "extend", "pop", "get", "keys", "values", "items", "update", "add",
    "discard", "remove", "strip", "lower", "upper", "split", "join", "replace",
    "startswith", "endswith", "find", "format", "encode", "decode", "copy",
    "dumps", "loads", "sleep", "time", "monotonic", "now", "isoformat", "date",
    "info", "warning", "error", "exception", "debug", "hexdigest", "sha256",
    "setdefault", "count", "index", "sort", "reverse", "clear", "insert",
    "Exception", "ValueError", "TypeError", "KeyError", "RuntimeError",
    "create_task", "to_thread", "put_nowait", "Queue", "wait_for", "gather",
    "uuid4", "hex", "fromtimestamp", "timestamp", "total_seconds",
}

missing = sorted(c for c in inline_calls - kernel_calls if c not in NOISE)
print(f"内联独有调用 {len(missing)} 个（需人工判定是否漏移植）：\n")
for name in missing:
    # 找首次出现行号
    ln = next((INLINE_START + i for i, l in enumerate(inline_txt.split("\n")) if name + "(" in l), "?")
    print(f"  {name:52s} server.py:{ln}")
