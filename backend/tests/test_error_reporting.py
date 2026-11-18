"""error_reporting 单测 —— 拆出纯函数后才能直接喂异常验文案。

原先这套归类埋在 chat_stream 的 except 块里，想验"429 会不会被当成未知错误"
只能真的去触发一次限流。现在一行断言搞定。
"""
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(_HERE, ".."))

from agent.llm_system import error_reporting as E  # noqa: E402


class _FakeResp:
    """可读正文的假 response。``readable=False`` 模拟连 read() 都没有的对象
    （纯传输断连常见形态：状态码有、正文完全拿不到）。"""

    def __init__(self, text=None, status=None, raises=False, readable=True):
        if text is not None:
            self.text = text
        self.status_code = status
        self._raises = raises
        if not readable:
            # 不定义 read，模拟无正文可读
            self.read = None

    def read(self):
        if self._raises:
            raise RuntimeError("boom")
        return b"from-read"


def test_classify_auth():
    for s in ["401 Unauthorized", "No cookie auth credentials", "got 401 back"]:
        msg, cat = E.classify_user_facing_error(s)
        assert cat == E.CATEGORY_AUTH, s
        assert "API Key 认证失败" in msg
    print("test_classify_auth OK")


def test_classify_rate_limit_variants():
    for s in ["Rate limit exceeded", "429 Too Many Requests", "concurrency limit reached"]:
        _, cat = E.classify_user_facing_error(s)
        assert cat == E.CATEGORY_RATE_LIMIT, s
    print("test_classify_rate_limit_variants OK")


def test_classify_timeout_and_5xx():
    assert E.classify_user_facing_error("Read timeout")[1] == E.CATEGORY_TIMEOUT
    assert E.classify_user_facing_error("TIMEOUT")[1] == E.CATEGORY_TIMEOUT   # 大小写不敏感
    assert E.classify_user_facing_error("Internal Server Error")[1] == E.CATEGORY_PROVIDER_5XX
    print("test_classify_timeout_and_5xx OK")


def test_classify_region_and_not_allowed_include_model():
    msg, cat = E.classify_user_facing_error("Model not available in your region", "deepseek/v4")
    assert cat == E.CATEGORY_REGION and "deepseek/v4" in msg
    msg, cat = E.classify_user_facing_error("Request not allowed", "kimi/k2")
    assert cat == E.CATEGORY_NOT_ALLOWED and "kimi/k2" in msg
    print("test_classify_region_and_not_allowed_include_model OK")


def test_classify_unknown_falls_through():
    msg, cat = E.classify_user_facing_error("something weird happened", "m1")
    assert cat == E.CATEGORY_UNKNOWN
    assert "m1" in msg and "something weird happened" in msg
    print("test_classify_unknown_falls_through OK")


def test_classify_priority_auth_before_5xx():
    # 同时含 401 与 500 时按 auth 归类（401 分支在前，且更具指导性）
    assert E.classify_user_facing_error("401 then 500")[1] == E.CATEGORY_AUTH
    print("test_classify_priority_auth_before_5xx OK")


def test_expected_category_drives_log_level():
    assert E.is_expected_category(E.CATEGORY_RATE_LIMIT)
    assert E.is_expected_category(E.CATEGORY_CONTEXT_OVERFLOW)
    assert E.is_expected_category(E.CATEGORY_REGION)
    assert not E.is_expected_category(E.CATEGORY_UNKNOWN)
    assert not E.is_expected_category(E.CATEGORY_AUTH)
    print("test_expected_category_drives_log_level OK")


def test_context_overflow_messages_report_recovery_outcome_and_next_step():
    retried, category = E.context_overflow_user_message("retried")
    assert category == E.CATEGORY_CONTEXT_OVERFLOW
    assert "已自动压缩并重试一次" in retried and "立刻压缩" in retried

    unsafe, _ = E.context_overflow_user_message("unsafe_after_output")
    assert "避免重复执行" in unsafe and "缩短最近工具输出" in unsafe

    failed, _ = E.context_overflow_user_message("compaction_failed")
    assert "自动压缩未能完成" in failed and "新开对话" in failed


def test_read_response_text_variants():
    assert E.read_response_text(None) is None
    assert E.read_response_text(_FakeResp(text="hello")) == "hello"
    assert E.read_response_text(_FakeResp(text=b"bytes")) == "bytes"       # bytes 解码
    assert E.read_response_text(_FakeResp()) == "from-read"                # 回退到 read()
    assert E.read_response_text(_FakeResp(readable=False)) is None         # 连 read 都没有
    assert E.read_response_text(_FakeResp(raises=True)) is None            # read 抛错吞掉
    print("test_read_response_text_variants OK")


def test_exception_chain_summary():
    assert E.exception_chain_summary(ValueError("plain")) is None
    try:
        try:
            raise RuntimeError("inner")
        except RuntimeError as inner:
            raise ValueError("outer") from inner
    except ValueError as outer:
        s = E.exception_chain_summary(outer)
        assert "RuntimeError" in s and "inner" in s
    print("test_exception_chain_summary OK")


def test_diagnostic_lines_cover_body_and_empty_response():
    e = ValueError("bad")
    e.body = {"err": 1}
    e.response = _FakeResp(status=503, readable=False)   # 有状态码、正文完全拿不到
    lines = "\n".join(E.diagnostic_lines(e))
    assert "错误类型: ValueError" in lines
    assert "供应商响应 body 原文" in lines
    assert "无正文或为空" in lines and "status=503" in lines
    print("test_diagnostic_lines_cover_body_and_empty_response OK")


def test_diagnostic_lines_minimal_exception():
    lines = E.diagnostic_lines(ValueError("x"))
    assert len(lines) == 3          # 类型 / 信息 / 属性；无 body、无 response、无链
    print("test_diagnostic_lines_minimal_exception OK")


_TESTS = [v for k, v in sorted(globals().items()) if k.startswith("test_")]

if __name__ == "__main__":
    for t in _TESTS:
        t()
    print(f"\nALL {len(_TESTS)} ERROR-REPORTING TESTS PASSED")
