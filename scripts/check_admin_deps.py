#!/usr/bin/env python3
"""routers/admin.py 依赖完整性静态守门员。

admin router 是从 server.py 机械抽取的，函数体大量引用 server.py 的模块级
helper / 常量，只能靠 register_admin_routes 的 late-bound 注入补齐。这类缺失
不会在 import 时暴露 —— 只在某个 admin 端点被真实调用时才炸 NameError
（正是 2026-07-21 连炸三次的那类 bug）。

本脚本用 AST 正确处理嵌套作用域（闭包可见外层函数的参数 / 局部变量），
把 admin.py 里所有无处可解析的名字列出来；再与 server.py 实际注入的 key
求差集，报出「引用了但没注入」与「注入了但没用」。

用法：
    python3 scripts/check_admin_deps.py          # 退出码 0 = 依赖完整
    python3 scripts/check_admin_deps.py --list   # 打印全部待注入名字
"""
from __future__ import annotations

import ast
import builtins
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ADMIN = ROOT / "backend" / "routers" / "admin.py"
SERVER = ROOT / "server.py"

BUILTIN = set(dir(builtins)) | {"__file__", "__name__", "__doc__"}


def _collect_scope_bindings(node: ast.AST) -> set[str]:
    """一个作用域自身直接绑定的名字（不下钻进嵌套函数/类体）。"""
    out: set[str] = set()

    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
        a = node.args
        for arg in [*a.posonlyargs, *a.args, *a.kwonlyargs]:
            out.add(arg.arg)
        if a.vararg:
            out.add(a.vararg.arg)
        if a.kwarg:
            out.add(a.kwarg.arg)

    if isinstance(node, ast.Lambda):
        return out  # lambda 体无语句，参数已收集完毕

    body = node.body

    def walk_stmt(n: ast.AST) -> None:
        for child in ast.iter_child_nodes(n):
            # 嵌套函数/类：只登记其名字，不下钻（它们是独立作用域）
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                out.add(child.name)
                continue
            if isinstance(child, (ast.Import, ast.ImportFrom)):
                for alias in child.names:
                    out.add((alias.asname or alias.name).split(".")[0])
                continue
            if isinstance(child, ast.Name) and isinstance(child.ctx, (ast.Store, ast.Del)):
                out.add(child.id)
            elif isinstance(child, ast.ExceptHandler) and child.name:
                out.add(child.name)
            elif isinstance(child, (ast.Global, ast.Nonlocal)):
                out.update(child.names)
            walk_stmt(child)

    for stmt in body:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            out.add(stmt.name)
            continue
        walk_stmt(ast.Module(body=[stmt], type_ignores=[]))
    return out


def find_unresolved(path: Path) -> dict[str, list[int]]:
    tree = ast.parse(path.read_text(encoding="utf-8"), str(path))
    missing: dict[str, list[int]] = {}

    def visit(node: ast.AST, enclosing: set[str]) -> None:
        scope = enclosing | _collect_scope_bindings(node)

        # 本作用域内的 Name load（不含嵌套函数体，那些递归处理）
        def scan(n: ast.AST) -> None:
            for child in ast.iter_child_nodes(n):
                if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
                    visit(child, scope)
                    # 装饰器/默认值在外层作用域求值
                    for d in getattr(child, "decorator_list", []):
                        scan(d)
                    continue
                if isinstance(child, ast.Name) and isinstance(child.ctx, ast.Load):
                    if child.id not in scope and child.id not in BUILTIN:
                        missing.setdefault(child.id, []).append(child.lineno)
                scan(child)

        scan(node)

    visit(tree, set())
    return missing


def injected_names() -> set[str]:
    """注入来源有二：
    1. server.py 的 register_admin_routes(...) 调用里的 kwargs；
    2. admin.py 的 register_admin_routes 内部直接写 globals()（如 g["app"] = app）。
    """
    src = SERVER.read_text(encoding="utf-8")
    names: set[str] = set()
    m = re.search(r"register_admin_routes\(\n(.*?)^\)", src, re.S | re.M)
    if m:
        names |= set(re.findall(r"^\s+(\w+)=", m.group(1), re.M))
    names |= set(re.findall(r'g\["(\w+)"\]\s*=', ADMIN.read_text(encoding="utf-8")))
    return names


def main() -> int:
    unresolved = find_unresolved(ADMIN)
    injected = injected_names()

    need = set(unresolved) - injected
    # admin.py 里以模块级占位变量声明、由注入赋值的名字（如 _current_user_id_impl）
    # 在 AST 里已解析得到，不会出现在 unresolved 里 —— 不算"注入了但没用"。
    declared = set(re.findall(r"^(_\w+) = None", ADMIN.read_text(encoding="utf-8"), re.M))
    unused = injected - set(unresolved) - declared - {"app"}

    if "--list" in sys.argv:
        for name in sorted(unresolved):
            print(name)
        return 0

    if unused:
        print(f"⚠️  注入了但 admin.py 未使用（可清理）: {', '.join(sorted(unused))}")

    if need:
        print(f"❌ admin.py 引用了 {len(need)} 个未注入的名字 —— 调用对应端点会 NameError：")
        for name in sorted(need):
            lines = unresolved[name]
            print(f"    {name:48s} admin.py:{lines[0]} （{len(lines)} 处）")
        return 1

    print(f"✅ admin.py 依赖完整：{len(injected)} 个注入符号覆盖全部外部引用")
    return 0


if __name__ == "__main__":
    sys.exit(main())
