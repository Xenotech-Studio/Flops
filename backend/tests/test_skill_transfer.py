"""技能转全局单测 —— 闸门顺序即成本，拒绝措辞即可用性。

这条流程里有一次付费 LLM 调用和一次网络往返，所以「什么时候拒绝」和「拒绝时说什么」
都是实打实的东西：前者决定花不花钱，后者决定用户能不能自己解决。
"""
import inspect
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(_HERE, ".."))

from agent.tool_system.skill_transfer import (  # noqa: E402
    empty_source_refusal,
    global_skill_record as record,
    impure_skill_refusal as impure,
    read_succeeded as read_ok,
    reserved_name_refusal as reserved,
    source_body as body,
    storage_unavailable_refusal,
    transfer_success_payload as success,
    unreadable_source_refusal as unreadable,
    write_failed_refusal,
)


# ── 读取结果的判定 ───────────────────────────────────────────────────────────

def test_read_requires_an_explicit_ok():
    """与工具结果的宽松判定**相反**：这边认不出按失败处理。

    因为下一步是拿这份正文写进用户的云端存储 —— 写进去一份空的/错的，用户要在别的
    设备上激活时才发现，而那时原始内容已经不在手边了。
    """
    assert read_ok({"ok": True})
    for bad in [{}, {"ok": False}, {"ok": "true"}, {"success": True}, None, "text", []]:
        assert not read_ok(bad), bad
    print("test_read_requires_an_explicit_ok OK")


def test_body_extraction_is_trimmed_and_safe():
    assert body({"body": "  # Skill\n"}) == "# Skill"
    for empty in [{"body": "   "}, {"body": None}, {}, None, "junk", 42]:
        assert body(empty) == "", empty
    print("test_body_extraction_is_trimmed_and_safe OK")


# ── 拒绝要能让人自己解决 ────────────────────────────────────────────────────

def test_unreadable_refusal_asks_the_actual_likely_question():
    """最常见的原因不是「读失败」而是「这技能根本没装在这台机上」。"""
    r = unreadable({"ok": False, "error": "no such file"})
    assert "Is the skill installed?" in r["error"]
    assert r["executor_result"] == {"ok": False, "error": "no such file"}
    assert unreadable("junk")["executor_result"] == {}       # 非 dict 不外泄原样
    print("test_unreadable_refusal_asks_the_actual_likely_question OK")


def test_impure_refusal_shows_its_evidence():
    """用户多半不认同这个结论 —— 得让他看见是什么让技能被判为「不纯」。"""
    r = impure({"confidence": "high", "reasoning": "调用了 ./build.sh",
                "detected_local_dependencies": ["./build.sh"]})
    assert r["error_code"] == "not_pure_prompt" and r["is_pure_prompt"] is False
    assert r["purity_reasoning"] == "调用了 ./build.sh"
    assert r["detected_local_dependencies"] == ["./build.sh"]
    print("test_impure_refusal_shows_its_evidence OK")


def test_impure_refusal_says_it_still_works_locally():
    """不说清楚的话，这个拒绝读起来像技能坏了。"""
    assert "invoke_skill_on_executor" in impure({})["hint"]
    print("test_impure_refusal_says_it_still_works_locally OK")


def test_impure_refusal_tolerates_a_bare_verdict():
    """评估器只回了个结论、没给依据时也不该炸。"""
    r = impure({})
    assert r["detected_local_dependencies"] == [] and r["success"] is False
    print("test_impure_refusal_tolerates_a_bare_verdict OK")


def test_reserved_name_refusal_names_the_slug():
    r = reserved("search")
    assert r["error_code"] == "native_slug_conflict" and r["slug"] == "search"
    assert "search" in r["error"]
    print("test_reserved_name_refusal_names_the_slug OK")


def test_every_refusal_carries_success_false_and_a_reason():
    for r in [reserved("s"), unreadable({}), empty_source_refusal(), impure({}),
              storage_unavailable_refusal(), write_failed_refusal({"error": "boom"})]:
        assert r["success"] is False and r["error"]
    assert "boom" in write_failed_refusal({"error": "boom"})["error"]
    print("test_every_refusal_carries_success_false_and_a_reason OK")


# ── 成功与落库 ───────────────────────────────────────────────────────────────

def test_success_tells_the_user_how_to_use_it():
    """转移成功后用户唯一关心的事：现在怎么用。"""
    r = success(slug="writer", purity={"confidence": "high"},
                write_result={"installed_at": "2026-07-22"})
    assert r["ok"] is True and r["success"] is True
    assert 'invoke_skill(skill_slug="writer")' in r["message"]
    assert r["installed_at"] == "2026-07-22"
    print("test_success_tells_the_user_how_to_use_it OK")


def test_record_archives_the_verdict_not_just_the_body():
    """判定口径将来会变 —— 存档结论才能查出哪些是按老标准放行的。"""
    r = record(body="# S", purity={"confidence": "low", "reasoning": "看着还行",
                                   "detected_local_dependencies": []}, device_id="d1")
    assert r["skill_md_body"] == "# S" and r["is_pure_prompt"] is True
    assert r["purity_confidence"] == "low" and r["purity_reasoning"] == "看着还行"
    assert r["source"] == {"source": "transfer", "device_id": "d1"}
    print("test_record_archives_the_verdict_not_just_the_body OK")


def test_record_confidence_defaults_rather_than_writing_none():
    """评估器没给信心值时落一个默认值 —— 库里存 None 会让将来的审计无从分档。"""
    assert record(body="x", purity={}, device_id="d")["purity_confidence"] == "high"
    assert record(body="x", purity={}, device_id="d")["purity_reasoning"] == ""
    print("test_record_confidence_defaults_rather_than_writing_none OK")


def test_record_matches_the_storage_function_signature():
    """record 是靠 ** 展开传进去的 —— 多一个键就是 TypeError，少一个是静默丢字段。

    这类错误没有测试就只能在生产上第一次转移时发现，所以直接对签名校验。
    """
    import agent.skill_system.user_global as ug

    sig = inspect.signature(ug.write_global_skill)
    sig.bind(None, "u", "s", **record(body="b", purity={}, device_id="d"))
    print("test_record_matches_the_storage_function_signature OK")


_TESTS = [v for k, v in sorted(globals().items()) if k.startswith("test_")]

if __name__ == "__main__":
    for t in _TESTS:
        t()
    print(f"\nALL {len(_TESTS)} SKILL-TRANSFER TESTS PASSED")
