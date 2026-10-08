#!/usr/bin/env python3
"""backend/ 分层校验：import 只准往下指。

层（见 docs/devdoc/BACKEND-LAYOUT.md）：
  0  flops_agent            框架
  1  infra                  进程级资源与其类型协议
  2  subsystems/*           独立子系统
  3  agent/*                对框架的覆写与扩展
  4  server.py（及自报第 4 层的包）  装配与跨域端点

层号默认按目录；一个包可以在 ``__init__.py`` 里写 ``LAYER = N`` 自报（如 subsystems/admin_system：
不是 agent 的一部分所以是 subsystem，但要看 agent 层的一切所以自报第 4 层）。

硬规则（报错，pre-commit 与 CI 拦截）：
  * 高层可以 import 低层与同层；低层 import 高层 → 违规。
  * 已消失的包名（app_state / routers / database / helpers / *_system）不得再出现。

软规则（只统计、不拦截；``--strict`` 时也报错）：
  * 跨包只走公开面：``from subsystems.tts_system import X`` 合法，``from subsystems.tts_system.volc_client import X`` 是深 import
    （层 4 引用各包 ``api`` 除外）。
  * 只有 ``data.py`` / ``data/`` 碰 ``infra``。

用法：python3 scripts/check_layers.py [--strict]
"""
from __future__ import annotations

import ast
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
B = ROOT / "backend"

LAYER_OF_ROOT = {
    "flops_agent": 0,
    "infra": 1,
    "subsystems": 2,
    "agent": 3,
    "server": 4,
}
DEAD_NAMES = {
    "app_state", "routers", "database", "helpers", "common",
    "conversation_system", "llm_system", "memory_system", "agentf_system", "skill_system",
    "usage_system", "asr_system", "tts_system", "releasing_system", "resource_node_system",
    "auth_verify", "video_preview", "flops_wechat_terminal", "data_crypto", "devtools",
}
SKIP_DIRS = ("subsystems/user_system", "infra/flow_upload", "tests", "scripts", "__pycache__", "flops_agent/docs", "secrets", "logs")


_DECLARED: dict[str, int] = {}


def declared_layer(pkg_rel: str) -> int | None:
    """包 __init__.py 里的 ``LAYER = N``（只认字面整数）。"""
    if pkg_rel in _DECLARED:
        return _DECLARED[pkg_rel]
    init = ROOT / pkg_rel / "__init__.py"
    val: int | None = None
    if init.exists():
        for node in ast.parse(init.read_text(encoding="utf-8")).body:
            if (isinstance(node, ast.Assign) and len(node.targets) == 1
                    and isinstance(node.targets[0], ast.Name) and node.targets[0].id == "LAYER"
                    and isinstance(node.value, ast.Constant) and isinstance(node.value.value, int)):
                val = node.value.value
    _DECLARED[pkg_rel] = val
    return val


def layer_of_file(rel: str) -> int | None:
    if rel == "server.py":
        return 4
    if not rel.startswith("backend/"):
        return None
    parts = rel.split("/")
    root = parts[1]
    if root in ("subsystems", "agent") and len(parts) > 3:
        declared = declared_layer(f"backend/{root}/{parts[2]}")
        if declared is not None:
            return declared
    return LAYER_OF_ROOT.get(root.removesuffix(".py"))


def layer_of_module(mod: str) -> int | None:
    parts = mod.split(".")
    root = parts[0]
    if root in ("subsystems", "agent") and len(parts) >= 2:
        declared = declared_layer(f"backend/{root}/{parts[1]}")
        if declared is not None:
            return declared
    return LAYER_OF_ROOT.get(root)


def package_of(rel: str) -> str | None:
    """文件所属的包（分层单位）：subsystems/<x> 或 agent/<x>；其余返回顶层名。"""
    parts = rel.removeprefix("backend/").split("/")
    if parts[0] in ("subsystems", "agent") and len(parts) > 2:
        return f"{parts[0]}.{parts[1]}"
    return parts[0].removesuffix(".py")


def imports_of(path: Path) -> list[tuple[int, str]]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    out: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for a in node.names:
                out.append((node.lineno, a.name))
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            out.append((node.lineno, node.module))
    return out


def main() -> int:
    strict = "--strict" in sys.argv
    files = [ROOT / "server.py"] + [
        p for p in B.rglob("*.py")
        if not any(f"/{s}/" in p.as_posix() or p.as_posix().endswith(f"/{s}") for s in SKIP_DIRS)
    ]
    hard: list[str] = []
    deep: list[str] = []
    infra_misuse: list[str] = []
    for p in files:
        rel = p.relative_to(ROOT).as_posix()
        my_layer = layer_of_file(rel)
        if my_layer is None:
            continue
        my_pkg = package_of(rel)
        for lineno, mod in imports_of(p):
            root = mod.split(".")[0]
            if root in DEAD_NAMES:
                hard.append(f"{rel}:{lineno} → import 了已不存在的 `{mod}`")
                continue
            target_layer = layer_of_module(mod)
            if target_layer is None:
                continue
            if target_layer > my_layer:
                hard.append(f"{rel}:{lineno} → 第 {my_layer} 层 import 第 {target_layer} 层 `{mod}`")
            # 软规则
            parts = mod.split(".")
            if root in ("subsystems", "agent") and len(parts) >= 3:
                target_pkg = f"{parts[0]}.{parts[1]}"
                if target_pkg != my_pkg and not (my_layer == 4 and parts[2] == "api"):
                    deep.append(f"{rel}:{lineno} → 深 import `{mod}`（应走 {target_pkg} 公开面）")
            if root == "infra" and my_layer >= 2 and not mod.startswith(("infra.flow_upload", "infra.redis_types", "infra.paths")):
                # flow_upload 是上传库（子模块）、redis_types 只是类型协议、paths 只是路径常量，都不是进程资源句柄，不计入
                fname = p.name
                if fname != "data.py" and "/data/" not in rel:
                    infra_misuse.append(f"{rel}:{lineno} → 非 data 层碰 infra（`{mod}`）")
    for line in hard:
        print("✗", line)
    if strict:
        for line in deep + infra_misuse:
            print("✗", line)
    n_bad = len(hard) + (len(deep) + len(infra_misuse) if strict else 0)
    print(
        f"{'✗' if n_bad else '✓'} 分层校验：{len(files)} 个文件，硬违规 {len(hard)}；"
        f"软规则：深 import {len(deep)} 处、非 data 层碰 infra {len(infra_misuse)} 处"
        f"{'（--strict 下计入）' if strict else '（只统计）'}"
    )
    return 1 if n_bad else 0


if __name__ == "__main__":
    sys.exit(main())
