#!/usr/bin/env python3
"""扫出「用了但根本没定义」的全局名 —— 会在运行到那一行时才 NameError 的那种。

为什么需要它
------------

Python 不在导入时检查函数体里的全局名，只在**执行到那一行**时才查。于是把一个函数
搬进别的模块却忘了在 import 列表里加上它，代码照常 import 成功、测试照常绿、服务照常
起来 —— 直到某个用户点到那条路径。

这不是假想：``_flatten_conv_meta_for_api`` 与 ``_executor_online_state`` 都是这么进
生产的，后者从搬迁那天起坏了 9 个调用点，两周后才由用户报上来。py_compile 查不出
（语法没问题），import 查不出（函数没被调），单测查不出（没覆盖到那些端点）。

怎么查
------

用 ``symtable``：它做完整的作用域分析，能准确区分「这个名字是全局引用」还是局部变量
或属性访问。然后把每个全局引用与**真实导入后的模块命名空间**比对 —— 不是靠 AST 猜
import 了什么，而是直接问已经加载好的模块。

    python3 scripts/check_undefined_globals.py server.py

返回码非 0 表示有发现。

局限：晚绑定注入
----------------

``backend/subsystems/admin_system/api.py`` 刻意不 import 依赖，而是在接线时把符号**注入**进模块
命名空间（为了破循环依赖）。静态分析看不见那些注入，会把它们全报成未定义 —— 那是
误报。该文件由 ``scripts/check_admin_deps.py`` 专门校验注入完整性，不要用本脚本查它，
更不要为了让本脚本闭嘴而给它补静态 import：那会与注入机制重复，并可能把循环依赖引回来。
"""
from __future__ import annotations

import builtins
import importlib.util
import os
import symtable
import sys
from typing import List, Set, Tuple

SKIP = {"admin.py"}          # 见模块头「局限：晚绑定注入」

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def collect_global_refs(table: symtable.SymbolTable, path: List[str]) -> List[Tuple[str, str, int]]:
    """递归收集每个作用域里的全局引用，返回 (名字, 所在作用域, 行号)。"""
    found: List[Tuple[str, str, int]] = []
    where = ".".join(path) or "<module>"
    for sym in table.get_symbols():
        # is_global(): 名字解析到模块或内建作用域；is_assigned(): 本作用域里赋过值
        if sym.is_global() and not sym.is_assigned() and sym.is_referenced():
            found.append((sym.get_name(), where, table.get_lineno()))
    for child in table.get_children():
        found.extend(collect_global_refs(child, path + [child.get_name()]))
    return found


def dotted_name(source_path: str) -> str:
    """从路径推出包内点分名，例如 backend/flops_agent/runner.py → flops_agent.runner。

    包内模块用相对 import（``from .events import ...``），按文件路径单独加载会
    ImportError —— 必须以真实包名导入，Python 才知道 ``.`` 指向哪里。
    """
    rel = os.path.relpath(source_path, REPO)
    parts = os.path.splitext(rel)[0].split(os.sep)
    if parts and parts[0] == "backend":
        parts = parts[1:]
    if parts and parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts)


def load_module(source_path: str):
    """真正导入目标模块 —— 命名空间要问它本人，不能靠读 import 语句猜。"""
    for extra in (REPO, os.path.join(REPO, "backend")):
        if extra not in sys.path:
            sys.path.insert(0, extra)
    dotted = dotted_name(source_path)
    if "." in dotted or os.path.exists(
        os.path.join(os.path.dirname(source_path), "__init__.py")
    ):
        return importlib.import_module(dotted)
    name = os.path.splitext(os.path.basename(source_path))[0]
    spec = importlib.util.spec_from_file_location(name, source_path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def check(source_path: str) -> int:
    source = open(source_path, encoding="utf-8").read()
    table = symtable.symtable(source, source_path, "exec")
    refs = collect_global_refs(table, [])

    module = load_module(source_path)
    known: Set[str] = set(dir(module)) | set(dir(builtins)) | {"__file__", "__name__"}

    missing = sorted({(n, w) for n, w, _ in refs if n not in known})
    if not missing:
        print(f"OK: {os.path.basename(source_path)} 没有未定义的全局名")
        return 0

    print(f"发现 {len(missing)} 个未定义的全局名（会在执行到那一行时 NameError）：\n")
    for name, scope in missing:
        print(f"  {name}\n      被 {scope} 引用")
    print("\n多半是把函数搬进别的模块后忘了加进 import 列表。")
    return 1


if __name__ == "__main__":
    targets = sys.argv[1:] or [os.path.join(REPO, "server.py")]
    codes = []
    for t in targets:
        if os.path.basename(t) in SKIP:
            print(f"跳过 {os.path.basename(t)}：走晚绑定注入，用 check_admin_deps.py 校验")
            continue
        codes.append(check(os.path.abspath(t)))
    sys.exit(max(codes) if codes else 0)
