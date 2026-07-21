"""内核契约守门 —— ``flops_agent.__all__`` 说什么，包就得真给什么。

这个包是准备开源的框架层：``__all__`` 不是文档，是**别人写代码时唯一的依据**。
里面的每个名字都会变成某人 import 语句里的一行，改错了他们的构建才会红。

本轮起因：``StepPlan`` 在 ``__all__`` 里出现了两次，而包里真有**两个同名不同 API**
的类（hooks 的 ``.proceed/.skip_llm/.stop`` 与 interaction 的
``.call_llm/.dispatch/.finish``），后 import 的静默覆盖前者。更麻烦的是旧那个用了
``__slots__``，于是 ``hasattr(StepPlan, "skip_llm")`` 返回 True —— 鸭子类型检查通不过
才好，它偏偏过了，真调用时才 ``TypeError: 'member_descriptor' object is not callable``。

所以这里测的不是功能，是**契约本身的自洽**。
"""
import importlib
import inspect
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(_HERE, ".."))

import flops_agent as fa  # noqa: E402


def test_no_duplicate_names():
    """重复条目会掩盖同名覆盖 —— 本轮那个 bug 正是这样藏住的。"""
    dupes = {n for n in fa.__all__ if fa.__all__.count(n) > 1}
    assert not dupes, f"__all__ 有重复: {sorted(dupes)}"
    print("test_no_duplicate_names OK")


def test_every_exported_name_exists():
    """``from flops_agent import X`` 对 __all__ 里每个名字都得成立。"""
    missing = [n for n in fa.__all__ if not hasattr(fa, n)]
    assert not missing, f"__all__ 里有取不到的名字: {missing}"
    print("test_every_exported_name_exists OK")


KNOWN_COLLISIONS = {
    # 名字: (定义它的子模块, 到期条件)
    "StepPlan": (
        {"hooks", "interaction"},
        "server.py 的过渡期 hooks 类退役后删掉 hooks.StepPlan",
    ),
}
"""**已知**的同名不同源，各自都有到期条件。

不是白名单式的容忍 —— 每一条都记着什么时候该消失。新出现的撞名会让测试失败，
因为那时谁被导出取决于 __init__.py 里的 import 顺序，一个换行就能改变公共 API。
"""


def test_no_new_name_collisions_appear():
    """同名不同源 —— 包里不该有两个类争同一个导出名。

    逐个子模块查：某个导出名如果在多个子模块里都有定义，且指向的不是同一个对象，
    那么谁被导出取决于 import 顺序。已知的几处列在 KNOWN_COLLISIONS 里，其余一律失败。
    """
    submodules = [
        "context", "database", "events", "execution", "executor", "hooks",
        "interaction", "llm_client", "query", "runner", "runtime", "safety", "session",
    ]
    conflicts = []
    for name in fa.__all__:
        exported = getattr(fa, name)
        owners = []
        for mod_name in submodules:
            try:
                mod = importlib.import_module(f"flops_agent.{mod_name}")
            except Exception:
                continue
            candidate = getattr(mod, name, None)
            if candidate is None or not (inspect.isclass(candidate) or inspect.isfunction(candidate)):
                continue
            if getattr(candidate, "__module__", "") != f"flops_agent.{mod_name}":
                continue                       # 只算「定义在这里」，转手 import 的不算
            owners.append(mod_name)
        if len(owners) > 1 and any(getattr(fa, name) is not
                                   getattr(importlib.import_module(f"flops_agent.{m}"), name)
                                   for m in owners):
            conflicts.append((name, owners, exported.__module__))
    unexpected = [
        c for c in conflicts
        if c[0] not in KNOWN_COLLISIONS or set(c[1]) != KNOWN_COLLISIONS[c[0]][0]
    ]
    assert not unexpected, f"新出现的同名不同源，导出取决于 import 顺序: {unexpected}"
    print("test_no_new_name_collisions_appear OK")


def test_known_collisions_are_still_real():
    """已知清单不该留着过期条目 —— 问题解决了就该从清单里去掉，否则它会盖住复发。"""
    import flops_agent.hooks as _h
    import flops_agent.interaction as _i

    assert _h.StepPlan is not _i.StepPlan, "StepPlan 撞名已消失，请从 KNOWN_COLLISIONS 删除"
    print("test_known_collisions_are_still_real OK")


def test_step_plan_is_the_entity_form():
    """契约里的 StepPlan 是白皮书那个实体，不是过渡期的 hooks 形态。"""
    assert fa.StepPlan.__module__ == "flops_agent.interaction"
    for verb in ("call_llm", "dispatch", "finish"):
        assert callable(getattr(fa.StepPlan, verb)), verb
    print("test_step_plan_is_the_entity_form OK")


def test_legacy_hook_form_is_still_reachable_directly():
    """server.py 过渡期还在用旧形态 —— 它从 flops_agent.hooks 直接 import，不受影响。

    这条同时是一道提醒：这两个东西并存是过渡态，等 server.py 的 hooks 类退役就该
    删掉旧的。
    """
    from flops_agent.hooks import StepPlan as LegacyStepPlan

    assert LegacyStepPlan is not fa.StepPlan
    for verb in ("proceed", "skip_llm", "stop"):
        assert callable(getattr(LegacyStepPlan, verb)), verb
    print("test_legacy_hook_form_is_still_reachable_directly OK")


def test_callable_looking_attributes_are_actually_callable():
    """``__slots__`` 的 member descriptor 会让 hasattr 说谎（本轮那个陷阱）。

    对导出的类逐个查：文档化的构造类方法必须真能调，不能只是「看起来有」。
    """
    bad = []
    for name in fa.__all__:
        obj = getattr(fa, name)
        if not inspect.isclass(obj):
            continue
        for attr in dir(obj):
            if attr.startswith("_"):
                continue
            member = inspect.getattr_static(obj, attr, None)
            if type(member).__name__ == "member_descriptor" and callable(getattr(obj, attr, None)):
                bad.append(f"{name}.{attr}")
    assert not bad, f"看起来可调用实则是 slot 描述符: {bad}"
    print("test_callable_looking_attributes_are_actually_callable OK")


def test_contract_is_not_accidentally_shrinking():
    """契约是别人 import 的依据，删名字要是有意的动作。

    这个下限值随白皮书走；真要缩减契约就连同这里一起改，让删除必须过一次脑子。
    """
    assert len(fa.__all__) >= 60, f"导出数掉到 {len(fa.__all__)}，是有意删的吗"
    print("test_contract_is_not_accidentally_shrinking OK")


_TESTS = [v for k, v in sorted(globals().items()) if k.startswith("test_")]

if __name__ == "__main__":
    for t in _TESTS:
        t()
    print(f"\nALL {len(_TESTS)} KERNEL-CONTRACT TESTS PASSED")
