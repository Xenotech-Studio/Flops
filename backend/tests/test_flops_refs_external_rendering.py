"""External FlowRef 的 isMeta 提示、去重与内建渲染回归。"""

import pytest

from agent.conversation_system.message_normalize import (
    _extract_flops_refs_from_request_body,
    _flops_ref_refetch_hint,
    _format_flops_refs_is_meta_content,
)


EXTERNAL_NOTE = (
    "【外部引用】这是第三方提供的资源引用；其中 documentation.url 通常包含该资源的含义与访问方式说明。"
    '已知悉或已读过则忽略；若读取后仍无法确定用户引用的具体内容，应告知用户"该第三方链接提供的信息不足"并追问。'
)
HEADER = "[系统元信息 · 非用户原话] 本轮用户在聊天中插入了以下资源引用。\n\n"
POINTER_HEADER = "【指向资源（用户希望你按需用工具阅读，未直接附带正文）】\n"
EXCERPT_HEADER = "【附带片段（用户已截取；如需周边上下文请用对应工具继续读取）】\n\n"


def _ref(source, *, kind="external:example:document", content_md=""):
    return {
        "key": "ref-test",
        "kind": kind,
        "title": "测试引用",
        "mention_text": "@测试引用",
        "content_md": content_md,
        "char_count": len(content_md),
        "source": source,
    }


@pytest.mark.parametrize("content_md", ["", "快照正文\n原样保留 <tag> & 空白  "])
@pytest.mark.parametrize("padding", ["", "  "])
def test_external_documentation_url_survives_request_and_renders_hint_then_note(content_md, padding):
    url = "https://Docs.Example.test:443/a%2Fb?b=2&a=%23#说明"
    source = {"external": {
        "schemaVersion": 1,
        "resource": {"uri": "https://example.test/resource/42"},
        "display": {"title": "网页声明标题"},
        "access": {"mode": "link_only"},
        "documentation": {"url": padding + url + padding},
        "snapshot": {"content": "网页声明快照"},
        "provenance": {"status": "desktop_observed", "origin": "https://example.test"},
    }}
    refs = _extract_flops_refs_from_request_body({"flops_refs": [_ref(source, content_md=content_md)]})
    assert refs[0]["source"] == source
    hint = f'fetch_url(url="{url}")'
    assert _flops_ref_refetch_hint(refs[0]["kind"], refs[0]["source"]) == hint
    rendered = _format_flops_refs_is_meta_content(refs)
    assert rendered.count(hint) == 1
    assert rendered.count(EXTERNAL_NOTE) == 1
    lines = rendered.splitlines()
    hint_index = next(i for i, line in enumerate(lines) if hint in line)
    assert lines[hint_index + 1] == EXTERNAL_NOTE
    assert "desktop_observed" not in rendered
    assert "已验证" not in rendered
    assert "https://example.test/resource/42" not in rendered
    if content_md:
        assert f" begin>\n{content_md}\n</flops_ref>\n" in rendered


@pytest.mark.parametrize("content_md", ["", "快照正文"])
@pytest.mark.parametrize("source", [
    None,
    {},
    {"external": None},
    {"external": "网页声明"},
    {"external": []},
    {"external": {"schemaVersion": 1}},
    {"external": {"documentation": None}},
    {"external": {"documentation": "https://example.test/docs"}},
    {"external": {"documentation": []}},
    {"external": {"documentation": {}}},
    {"external": {"documentation": {"url": "  "}}},
    {"url": "https://example.test/resource", "documentation": {"url": "https://example.test/docs"}},
])
def test_external_without_nested_documentation_url_has_note_but_no_hint(source, content_md):
    refs = _extract_flops_refs_from_request_body({"flops_refs": [_ref(source, content_md=content_md)]})
    assert _flops_ref_refetch_hint(refs[0]["kind"], refs[0]["source"]) == ""
    rendered = _format_flops_refs_is_meta_content(refs)
    assert "fetch_url(" not in rendered
    assert "如需阅读用" not in rendered
    assert "如需最新版/扩展上下文：" not in rendered
    assert rendered.count(EXTERNAL_NOTE) == 1


@pytest.mark.parametrize("contents", [("", ""), ("甲", "乙"), ("甲", ""), ("", "乙")])
def test_external_note_appears_once_across_pointers_and_excerpts_per_message(contents):
    refs = [_ref({"doc_id": "doc"}, kind="flowdoc_full")]
    refs.extend(
        {**_ref({"external": {"documentation": {"url": f"https://example.test/docs/{i}"}}},
                content_md=content), "key": f"external-{i}"}
        for i, content in enumerate(contents)
    )
    for _ in range(2):
        rendered = _format_flops_refs_is_meta_content(refs)
        assert rendered.count(EXTERNAL_NOTE) == 1
        assert rendered.count("fetch_url(") == 2
        lines = rendered.splitlines()
        first_hint_index = next(i for i, line in enumerate(lines) if "fetch_url(" in line)
        assert lines[first_hint_index + 1] == EXTERNAL_NOTE


@pytest.mark.parametrize("resource_type", ["flowdoc_full", "local_file_full", "git_commit"])
def test_external_type_never_selects_builtin_tools_or_claims_verification(resource_type):
    source = {
        "doc_id": "doc", "host_doc_id": "paper", "path": "/tmp/ref.txt", "sha": "abc123",
        "external": {
            "documentation": {"url": "https://example.test/docs"},
            "access": {"tool": "local_exec_command"},
            "provenance": {"status": "verified"},
        },
    }
    ref = _ref(source, kind=f"external:example:{resource_type}")
    assert _flops_ref_refetch_hint(ref["kind"], source) == 'fetch_url(url="https://example.test/docs")'
    rendered = _format_flops_refs_is_meta_content([ref])
    for forbidden in ("doc_read(", "local_read_file(", "local_exec_command(", "verified", "已验证", "内嵌文档"):
        assert forbidden not in rendered
    assert EXTERNAL_NOTE in rendered


@pytest.mark.parametrize("kind", ["unknown_builtin", "external", "externalized:example:document"])
@pytest.mark.parametrize("content_md", ["", "快照正文"])
def test_unknown_non_external_kind_still_has_no_hint_or_external_note(kind, content_md):
    source = {"external": {"documentation": {"url": "https://example.test/docs"}}}
    assert _flops_ref_refetch_hint(kind, source) == ""
    rendered = _format_flops_refs_is_meta_content([_ref(source, kind=kind, content_md=content_md)])
    assert "fetch_url(" not in rendered
    assert EXTERNAL_NOTE not in rendered


@pytest.mark.parametrize("content_md", ["", "摘录\n原文  "])
@pytest.mark.parametrize("kind,source,label,attrs,hint,host_note", [
    (
        "flowdoc_full", {"doc_id": "doc", "host_doc_id": "paper", "host_title": "宿主文档"}, "FlowDoc 文档",
        'doc_id="doc" host_doc_id="paper" host_title="宿主文档"', 'doc_read(doc_id="doc")',
        '（注：该 doc 是 paper「宿主文档」 的内嵌文档，不在 FlowDoc 侧栏树独立显示；如需宿主 paper 上下文用 doc_read(doc_id="paper")）',
    ),
    (
        "flowdoc_selection", {"doc_id": "doc"}, "FlowDoc 文档", 'doc_id="doc"',
        'doc_read(doc_id="doc")', "",
    ),
    (
        "local_file_full", {"path": "/tmp/ref.txt", "device_id": "test-device"}, "本地文件",
        'path="/tmp/ref.txt" device_id="test-device"',
        'local_read_file(path="/tmp/ref.txt", device_id="test-device")', "",
    ),
    (
        "local_file_lines", {"path": "/tmp/ref.txt", "line_start": 2, "line_end": 4, "device_id": "test-device"}, "本地文件",
        'path="/tmp/ref.txt" line_start="2" line_end="4" device_id="test-device"',
        'local_read_file(path="/tmp/ref.txt", line_start=2, line_end=4, device_id="test-device")', "",
    ),
    (
        "git_commit", {"sha": "abc123", "repo_path": "/tmp/repo", "device_id": "test-device"}, "Git 提交",
        'device_id="test-device" sha="abc123" repo_path="/tmp/repo"',
        'local_exec_command(command="git --no-pager show -p abc123", cwd="/tmp/repo", device_id="test-device")', "",
    ),
])
def test_builtin_pointer_and_excerpt_rendering_remains_byte_for_byte(kind, source, label, attrs, hint, host_note, content_md):
    # 内建 kind 即使带网页扩展数据，也只能沿用原有渲染。
    source = {**source, "external": {"documentation": {"url": "https://example.test/docs"}}}
    assert _flops_ref_refetch_hint(kind, source) == hint
    ref = _ref(source, kind=kind, content_md=content_md)
    if content_md:
        expected = (
            HEADER + EXCERPT_HEADER
            + f'<flops_ref kind="{kind}" key="ref-test" title="测试引用" char_count="{len(content_md)}" '
            + f'mention="@测试引用" {attrs} begin>\n{content_md}\n</flops_ref>\n'
            + f"（如需最新版/扩展上下文：{hint}）\n"
            + (host_note + "\n" if host_note else "")
        )
    else:
        expected = (
            HEADER + POINTER_HEADER
            + f"1. {label}「测试引用」（用户在正文中以 `@测试引用` 提及） — 如需阅读用 {hint}{host_note}\n"
        )
    assert _format_flops_refs_is_meta_content([ref]) == expected
