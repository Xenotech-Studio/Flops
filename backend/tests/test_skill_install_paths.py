"""技能安装落点与来源单测 —— 这是往用户磁盘写陌生文件的那道门。

内容来自 GitHub/ClawHub，路径部分来自模型参数。所以测试不是「格式对不对」，
而是**每一种把它变成任意写入 / 任意下载器的手法都被挡住**。
"""
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(_HERE, ".."))

from agent.tool_system.skill_install_paths import (  # noqa: E402
    coalesce_slug_argument as slug_arg,
    default_install_relative as default_rel,
    github_archive_zip_url as zip_url,
    install_relative_path_ok as ok,
    native_slug_install_conflict as conflict,
    normalize_skill_md_relative as md_rel,
    parse_github_install_url as parse,
)


# ── 围墙：装到哪 ─────────────────────────────────────────────────────────────

def test_canonical_and_legacy_dirs_allowed():
    assert ok(".flops/skills/foo") and ok(".flops/skills")
    assert ok("skills/foo")                          # 兼容路径
    print("test_canonical_and_legacy_dirs_allowed OK")


def test_traversal_is_refused():
    """有 `..` 就无法在不碰文件系统的前提下断言最终落点 —— 一律拒。"""
    for bad in [".flops/skills/../../etc", "skills/..", "../skills/x",
                ".flops/skills/a/../../../../root/.ssh"]:
        assert not ok(bad), bad
    print("test_traversal_is_refused OK")


def test_absolute_paths_are_refused_before_normalization():
    """带根的路径一律拒，且必须**在归一化之前**判（行为修正）。

    原实现先 `strip("/")` 再看首段，于是 `/skills/x` 被当成 `skills/x` 放行 ——
    而 POSIX 下 `os.path.join(root, "/skills/x")` 的结果是 `/skills/x`，
    落到文件系统根而不是 workspace。白名单在这里兜不住，因为首段确实叫 skills。
    """
    assert not ok("/skills/x"), "先 strip 再判首段 = 把绝对路径悄悄当相对路径"
    assert not ok("/.flops/skills/x") and not ok("//skills/x")
    for bad in ["/etc/cron.d/x", "/root/.ssh/authorized_keys", "/tmp/x"]:
        assert not ok(bad), bad
    assert not ok("C:/Windows/Temp") and not ok(r"C:\Windows\Temp")
    assert not ok("//server/share/x")                 # UNC
    print("test_absolute_paths_are_refused_before_normalization OK")


def test_lookalike_prefixes_do_not_pass():
    """按路径**段**判定，不是按字符串前缀 —— 否则 `skills_evil/` 就混进来了。"""
    for bad in ["skills_evil/x", ".flopsx/skills/y", "x/.flops/skills/y", "myskills/x"]:
        assert not ok(bad), bad
    print("test_lookalike_prefixes_do_not_pass OK")


def test_empty_path_is_refused():
    for bad in ["", "   ", "/", None]:
        assert not ok(bad), bad
    print("test_empty_path_is_refused OK")


def test_backslashes_normalized_before_judging():
    """执行端可能是 Windows —— 反斜杠不归一的话 `..\\..` 会整段绕过。"""
    assert ok(r".flops\skills\foo")
    assert not ok(r".flops\skills\..\..\etc")
    print("test_backslashes_normalized_before_judging OK")


def test_default_relative_stays_inside():
    assert ok(default_rel("foo")) and default_rel("foo") == ".flops/skills/foo"
    assert ok(default_rel("")) and ok(default_rel(None))
    print("test_default_relative_stays_inside OK")


# ── SKILL.md 路径归一 ────────────────────────────────────────────────────────

def test_md_relative_accepts_dir_file_or_nothing():
    """这个值一半来自模型 —— 目录、文件、空，三种都得能用。"""
    assert md_rel(".flops/skills/foo", "foo") == ".flops/skills/foo/SKILL.md"
    assert md_rel(".flops/skills/foo/", "foo") == ".flops/skills/foo/SKILL.md"
    assert md_rel(".flops/skills/foo/SKILL.md", "foo") == ".flops/skills/foo/SKILL.md"
    assert md_rel(".flops/skills/foo/skill.md", "foo") == ".flops/skills/foo/skill.md"
    assert md_rel("", "foo") == ".flops/skills/foo/SKILL.md"
    print("test_md_relative_accepts_dir_file_or_nothing OK")


def test_md_relative_of_nothing_is_nothing_not_a_root_path():
    """全空时返回空串（行为修正）。

    原实现在这里落到 `f"{r}/SKILL.md"` → `"/SKILL.md"`，一个**根目录绝对路径**。
    两者都是坏输入下的产物，但空串会被下游当"没给"处理，`/SKILL.md` 则可能被当真。
    """
    assert md_rel("", "") == "" and md_rel(None, None) == ""
    print("test_md_relative_of_nothing_is_nothing_not_a_root_path OK")


# ── 来源：从哪下 ─────────────────────────────────────────────────────────────

def test_plain_repo_url():
    assert parse("https://github.com/o/r") == ("o", "r", None)
    assert parse("https://www.github.com/o/r/") == ("o", "r", None)
    assert parse("https://github.com/o/r.git") == ("o", "r", None)
    print("test_plain_repo_url OK")


def test_tree_ref_may_contain_slashes():
    assert parse("https://github.com/o/r/tree/main") == ("o", "r", "main")
    assert parse("https://github.com/o/r/tree/release/v2") == ("o", "r", "release/v2")
    print("test_tree_ref_may_contain_slashes OK")


def test_only_github_host_accepted():
    """host 必须精确匹配 —— 下面每一个都长得很像 github.com。"""
    for bad in ["https://github.com.evil.tld/o/r",
                "https://evil.tld/github.com/o/r",
                "https://gitlab.com/o/r",
                "https://raw.githubusercontent.com/o/r",
                "https://notgithub.com/o/r"]:
        assert parse(bad) is None, bad
    print("test_only_github_host_accepted OK")


def test_userinfo_in_url_is_refused():
    """`https://github.com@evil.tld/o/r` 的真实 host 是 evil.tld —— 肉眼极易看反。"""
    assert parse("https://github.com@evil.tld/o/r") is None
    assert parse("https://user:pw@github.com/o/r") is None
    print("test_userinfo_in_url_is_refused OK")


def test_non_http_schemes_refused():
    """`file://` 能读服务端本地文件，绝不是「下载技能」。"""
    for bad in ["file:///etc/passwd", "ftp://github.com/o/r",
                "javascript:alert(1)", "//github.com/o/r", "github.com/o/r"]:
        assert parse(bad) is None, bad
    print("test_non_http_schemes_refused OK")


def test_traversal_in_ref_refused():
    """ref 会拼进下载 URL，也会影响解压后的目录名。"""
    assert parse("https://github.com/o/r/tree/../../x") is None
    assert parse("https://github.com/o/r/tree/a/../../b") is None
    print("test_traversal_in_ref_refused OK")


def test_non_repo_paths_are_not_guessed():
    """/issues、/blob 等不是仓库根 —— 不猜，直接拒。"""
    for bad in ["https://github.com/o", "https://github.com/",
                "https://github.com/o/r/issues/1", "https://github.com/o/r/blob/main/x.md"]:
        assert parse(bad) is None, bad
    print("test_non_repo_paths_are_not_guessed OK")


def test_malformed_urls_do_not_raise():
    for bad in ["", None, "   ", "https://github.com:notaport/o/r", "http://[::1/o/r"]:
        assert parse(bad) is None, bad
    print("test_malformed_urls_do_not_raise OK")


def test_archive_url_escapes_the_ref():
    """ref 可含斜杠 —— 不整体转义就变成了另一个路径。"""
    assert zip_url("o", "r", "release/v2").endswith("/archive/release%2Fv2.zip")
    print("test_archive_url_escapes_the_ref OK")


# ── 命名冲突 ─────────────────────────────────────────────────────────────────

NATIVE = {"search", "memory"}.__contains__


def test_native_slug_cannot_be_taken():
    r = conflict(slug="search", extract_rel=".flops/skills/search", is_native_slug=NATIVE)
    assert r and r["error_code"] == "native_slug_conflict" and r["slug"] == "search"
    print("test_native_slug_cannot_be_taken OK")


def test_folder_name_is_checked_not_just_slug():
    """落盘的文件夹名才是最终生效的名字 —— 只查 slug 就能这样绕过。"""
    r = conflict(slug="mine", extract_rel=".flops/skills/search", is_native_slug=NATIVE)
    assert r and r["slug"] == "search", "改路径就能静默劫持内置技能"
    print("test_folder_name_is_checked_not_just_slug OK")


def test_ordinary_names_pass():
    assert conflict(slug="mine", extract_rel=".flops/skills/mine", is_native_slug=NATIVE) is None
    assert conflict(slug="", extract_rel="", is_native_slug=NATIVE) is None
    print("test_ordinary_names_pass OK")


# ── 参数容错 ─────────────────────────────────────────────────────────────────

def test_slug_argument_aliases_in_priority_order():
    assert slug_arg({"skill_name": "a", "skill_slug": "b"}) == "b"
    assert slug_arg({"skill": "a"}) == "a"
    print("test_slug_argument_aliases_in_priority_order OK")


def test_slug_argument_rejects_containers():
    """`skills: [...]` 多半是批量列表 —— 拿来当名字会装出一个叫 ['a','b'] 的东西。"""
    assert slug_arg({"skill": ["a", "b"], "slug": "real"}) == "real"
    assert slug_arg({"skill": {"x": 1}}) is None
    assert slug_arg({"skill_slug": "   ", "skill": "fallback"}) == "fallback"
    assert slug_arg(None) is None and slug_arg({}) is None
    print("test_slug_argument_rejects_containers OK")


_TESTS = [v for k, v in sorted(globals().items()) if k.startswith("test_")]

if __name__ == "__main__":
    for t in _TESTS:
        t()
    print(f"\nALL {len(_TESTS)} SKILL-INSTALL-PATH TESTS PASSED")
