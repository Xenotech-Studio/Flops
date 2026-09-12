"""加密 spawner 唤醒 —— keystash 桥的 TTL + peek 语义回归。

Bug：subagent_start(flops) spawn 的加密 child 完成后，subagent_done 完成信号没有自主唤醒加密
spawner 起 background run —— 信号只入队攒着，等用户手动发消息才 drain。根因在加密 spawner 唤醒
所依赖的 keystash 桥 kconv:sa:{child}（child 完成回收时是在 **child 自己的** crypto 上下文里，
唯有此寄存的 spawner K_conv 能唤醒 spawner）：

  ① 寄存用 keystash.put 默认 1h TTL —— 子 agent 异步长跑，完成超 1h 时寄存的 spawner K_conv
     已过期 → 唤醒 SKIP(无寄存 K_conv)。修：给足 7 天（与 watch 子对话桥同款）。
  ② 唤醒侧用 take（消费式）—— 唤醒可能因 spawner 正忙而 SKIP、择机重试；take 在 SKIP 时也把
     key 吞掉 → 重试无 key。修：改 peek（不消费，与 watch 桥同款），留给 subagent_stop / TTL 清理。

本测试直接对 agent.crypto_system.keystash 验证这两点语义（server.py 是生产服务不可 import）：
键名/TTL/peek 语义与 server.py 的 _subagent_spawner_keystash_names / _stash_spawner_keys_for_subagent /
_wake_spawner_for_subagent 一致。

Run: ``python3 backend/tests/test_subagent_spawner_wake_keystash.py``（无需 pytest）。
"""
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(_HERE, ".."))

from agent.crypto_system import keystash as _ks  # noqa: E402

# 与 server.py 一致
_SUBAGENT_SPAWNER_KEYSTASH_TTL = 7 * 24 * 3600


def _names(child):
    return (f"kconv:sa:{child}", f"kagent:sa:{child}")


def _cleanup(child):
    nk, na = _names(child)
    _ks.evict(nk)
    _ks.evict(na)


def test_keystash_available():
    assert _ks.available(), "内核 keyring 不可用（本机 libkeyutils 缺失？）——桥无法工作"


def test_stash_peek_is_nonconsuming_survives_retry():
    """核心修复②：peek 不消费——唤醒因 spawner 忙 SKIP 后，择机重试仍能读到 key。"""
    child = "__t_child_peek__"
    _cleanup(child)
    nk, na = _names(child)
    kc, ka = os.urandom(32), os.urandom(32)
    try:
        assert _ks.put(nk, kc, ttl_seconds=_SUBAGENT_SPAWNER_KEYSTASH_TTL)
        assert _ks.put(na, ka, ttl_seconds=_SUBAGENT_SPAWNER_KEYSTASH_TTL)
        # 第一次唤醒尝试（peek）→ 命中
        assert _ks.peek(nk) == kc and _ks.peek(na) == ka
        # SKIP(spawner 忙) 后择机重试 → **仍**命中（peek 没吞掉；这正是修 take 的点）
        assert _ks.peek(nk) == kc, "peek 必须非消费：重试仍要读到 spawner K_conv"
        assert _ks.peek(na) == ka
        # subagent_stop / 完成清理：evict 后不再命中
        _cleanup(child)
        assert _ks.peek(nk) is None and _ks.peek(na) is None
    finally:
        _cleanup(child)


def test_take_would_consume_documents_old_bug():
    """对照：旧实现用 take —— 第一次（哪怕唤醒 SKIP）就把 key 吞掉，重试拿不到（本 bug 的一半）。"""
    child = "__t_child_take__"
    _cleanup(child)
    nk, _ = _names(child)
    kc = os.urandom(32)
    try:
        assert _ks.put(nk, kc, ttl_seconds=_SUBAGENT_SPAWNER_KEYSTASH_TTL)
        assert _ks.take(nk) == kc          # 第一次消费
        assert _ks.take(nk) is None        # 重试已无 key —— 旧 take 语义下唤醒重试必失败
    finally:
        _cleanup(child)


def test_long_ttl_key_present_after_put():
    """核心修复①：7 天 TTL 的寄存 key 落定后可读（TTL 设置不报错、非默认 1h 立即失效那种）。"""
    child = "__t_child_ttl__"
    _cleanup(child)
    nk, _ = _names(child)
    kc = os.urandom(32)
    try:
        assert _ks.put(nk, kc, ttl_seconds=_SUBAGENT_SPAWNER_KEYSTASH_TTL)
        assert _ks.peek(nk) == kc, "7 天 TTL 寄存后应可 peek（长跑 child 完成时才不至于已过期）"
    finally:
        _cleanup(child)


if __name__ == "__main__":
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    failed = 0
    for t in tests:
        try:
            t()
            print(f"PASS {t.__name__}")
        except Exception as e:
            failed += 1
            import traceback
            print(f"FAIL {t.__name__}: {e}")
            traceback.print_exc()
    print(f"\n{len(tests) - failed}/{len(tests)} passed")
    sys.exit(1 if failed else 0)
