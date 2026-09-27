#!/usr/bin/env python3
"""覆写标注校验 / 修正：继承 flops_agent 框架类的产品类，覆写基类方法必须标 ``@override``；
标了 ``@override`` 的方法基类里必须真有（框架改名 / 删方法时子类当场报，不再悄悄变死代码）。

- ``@override`` 来自 ``typing_extensions``（Python 3.12 起在 ``typing``，PEP 698）。
- 只看**继承**（``class X(Runner)``）；Protocol 实现（``class FlopsMemory:``）不是覆写，不标。
- 双下划线方法（``__init__`` / ``__repr__``）同样要标 —— 与 pyright 的 reportImplicitOverride 口径一致。
- ``--fix``：给缺标的方法插 ``@override``（放在现有装饰器之上）并补 import。

扫描范围：backend/**（含 flops_agent/docs/sample_product）与 server.py。pre-commit 与 CI 共用本脚本。
退出码：0 通过；1 有失败（逐条打印 文件:行号 → 原因）。
"""
from __future__ import annotations

import argparse
import ast
import importlib
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
# 与 server.py 的 sys.path 顺序保持一致：flops_agent/src 必须先于 backend/ 插入，
# 否则 "import flops_agent" 会落到 pip editable 装的独立开发副本（可能落后于随主仓提交的子模块）。
sys.path.insert(0, str(ROOT / "backend" / "flops_agent" / "src"))
sys.path.insert(0, str(ROOT / "backend"))
sys.path.insert(0, str(ROOT))

# 框架里"设计上给人继承"的具体类：名字 → 导入路径
KERNEL_CLASSES = {
    "Runner": "flops_agent.engine.runner",
    "Runtime": "flops_agent.engine.runtime",
    "Run": "flops_agent.engine.execution",
    "Session": "flops_agent.entities.session",
    "Agent": "flops_agent.entities.agent",
    "InMemoryDatabase": "flops_agent.seams.database",
    "InMemoryRunStore": "flops_agent.seams.run_store",
    "DefaultToolExecutor": "flops_agent.seams.executor",
    "WireCodec": "flops_agent.wire",
}
SCAN = [ROOT / "backend", ROOT / "server.py"]
SKIP_DIRS = {"node_modules", "__pycache__", "tests", "flow_upload", "user_system", "golden", "logs"}


def _kernel_cls(name: str):
    mod = importlib.import_module(KERNEL_CLASSES[name])
    return getattr(mod, name)


def _base_name(node: ast.expr) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return ""


def _has_override(fn: ast.AST) -> bool:
    for d in getattr(fn, "decorator_list", []):
        target = d.func if isinstance(d, ast.Call) else d
        if _base_name(target) == "override":
            return True
    return False


def _py_files():
    for base in SCAN:
        if base.is_file():
            yield base
            continue
        for p in base.rglob("*.py"):
            if any(part in SKIP_DIRS for part in p.relative_to(ROOT).parts):
                continue
            yield p


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--fix", action="store_true")
    args = ap.parse_args()
    failures: list[str] = []
    checked = fixed = 0
    for path in sorted(_py_files()):
        try:
            src = path.read_text(encoding="utf-8")
            tree = ast.parse(src)
        except Exception:
            continue
        inserts: list[int] = []      # 要在其上插 @override 的行号（1-based，插在该行之前）
        need_import = False
        has_import = "from typing_extensions import override" in src or "from typing import override" in src
        for cls in [n for n in ast.walk(tree) if isinstance(n, ast.ClassDef)]:
            kernel_bases = [b for b in (_base_name(x) for x in cls.bases) if b in KERNEL_CLASSES]
            if not kernel_bases:
                continue
            base_members: set[str] = set()
            for b in kernel_bases:
                try:
                    base_members |= set(dir(_kernel_cls(b)))
                except Exception as exc:  # 框架导入失败：整体报错，别静默
                    failures.append(f"{path.relative_to(ROOT)}:{cls.lineno} → 导入框架类 {b} 失败: {exc}")
                    continue
            for fn in cls.body:
                if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    continue
                checked += 1
                where = f"{path.relative_to(ROOT)}:{fn.lineno}"
                marked, in_base = _has_override(fn), fn.name in base_members
                if marked and not in_base:
                    failures.append(f"{where} → {cls.name}.{fn.name} 标了 @override 但基类 {'/'.join(kernel_bases)} 没有这个方法（框架改名或删了？）")
                elif in_base and not marked:
                    if args.fix:
                        first = min([fn.lineno] + [d.lineno for d in fn.decorator_list])
                        inserts.append(first)
                        need_import = not has_import
                        fixed += 1
                    else:
                        failures.append(f"{where} → {cls.name}.{fn.name} 覆写了基类方法但没标 @override（跑 --fix 自动补）")
        if args.fix and (inserts or need_import):
            lines = src.splitlines(keepends=True)
            for ln in sorted(set(inserts), reverse=True):
                indent = lines[ln - 1][: len(lines[ln - 1]) - len(lines[ln - 1].lstrip())]
                lines.insert(ln - 1, f"{indent}@override\n")
            if need_import:
                # 放在 __future__ 之后、第一条普通 import 之前
                idx = 0
                for i, l in enumerate(lines):
                    if l.startswith("from __future__"):
                        idx = i + 1
                for i in range(idx, len(lines)):
                    if lines[i].startswith(("import ", "from ")):
                        idx = i
                        break
                lines.insert(idx, "from typing_extensions import override\n")
            path.write_text("".join(lines), encoding="utf-8")
    for f in failures:
        print("✗", f)
    tail = f"，--fix 补标 {fixed} 处" if args.fix else ""
    print(f"{'✗' if failures else '✓'} 覆写标注校验：{checked} 个方法，{len(failures)} 处失败{tail}")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
