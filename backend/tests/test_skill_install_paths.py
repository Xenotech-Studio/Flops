"""技能安装落点与来源单测 —— 这是往用户磁盘写陌生文件的那道门。

内容来自 GitHub/ClawHub，路径部分来自模型参数。所以测试不是「格式对不对」，
而是**每一种把它变成任意写入 / 任意下载器的手法都被挡住**。
"""
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(_HERE, ".."))

from agent.tools.skill_install_paths import (  # noqa: E402
    coalesce_slug_argument as slug_arg,
    default_install_relative as default_rel,
    github_archive_zip_url as zip_url,
    install_relative_path_ok as ok,
    native_slug_install_conflict as conflict,
    normalize_skill_md_relative as md_rel,
    parse_github_install_url as parse,
)


# ── 围墙：装到哪 ─────────────────────────────────────────────────────────────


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


def test_backslashes_normalized_before_judging():
    """执行端可能是 Windows —— 反斜杠不归一的话 `..\\..` 会整段绕过。"""
    assert ok(r".flops\skills\foo")
    assert not ok(r".flops\skills\..\..\etc")
    print("test_backslashes_normalized_before_judging OK")


# ── SKILL.md 路径归一 ────────────────────────────────────────────────────────


# ── 来源：从哪下 ─────────────────────────────────────────────────────────────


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


# ── 命名冲突 ─────────────────────────────────────────────────────────────────

NATIVE = {"search", "memory"}.__contains__


def test_folder_name_is_checked_not_just_slug():
    """落盘的文件夹名才是最终生效的名字 —— 只查 slug 就能这样绕过。"""
    r = conflict(slug="mine", extract_rel=".flops/skills/search", is_native_slug=NATIVE)
    assert r and r["slug"] == "search", "改路径就能静默劫持内置技能"
    print("test_folder_name_is_checked_not_just_slug OK")


# ── 参数容错 ─────────────────────────────────────────────────────────────────


_TESTS = [v for k, v in sorted(globals().items()) if k.startswith("test_")]

if __name__ == "__main__":
    for t in _TESTS:
        t()
    print(f"\nALL {len(_TESTS)} SKILL-INSTALL-PATH TESTS PASSED")
