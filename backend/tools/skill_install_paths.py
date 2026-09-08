"""技能安装的落点与来源解析 —— 「装到哪」与「从哪来」。

安装技能是本地执行端上**唯一由远端内容驱动写文件**的动作：内容来自 GitHub 或
ClawHub，路径部分来自模型给的参数。所以这里的每个判断都直接决定「一段陌生的 zip
能被解到用户磁盘的什么位置」，本模块把这些判断从流程里拎出来单独盯。

三道关
------

1. **落点**（:func:`install_relative_path_ok`）—— 必须落在 workspace 的
   ``.flops/skills/`` 内。这是围墙：越出去就是往用户任意路径写文件。
2. **来源**（:func:`parse_github_install_url`）—— 只认 github.com 的公开仓库。
   宽松一点点（放过 host、放过 ref 里的 ``..``）就变成任意 URL 下载器。
3. **命名**（:func:`native_slug_install_conflict`）—— 不许占用内置技能的名字，
   否则 ``/foo`` 会解析到用户装的那份而不是平台版，是一条静默的劫持路径。

三道关的共同点：**失败就是拒绝，没有「尽力而为」的中间态**。解析不出来返回 None /
False，调用方据此拒绝安装，绝不猜一个凑合的值继续走 —— 猜错的那次就是往
``~/.ssh`` 里解压。
"""
from __future__ import annotations

import re
from typing import Any, Callable, Dict, Optional, Tuple, cast
from urllib.parse import unquote, urlparse

SKILLS_DIR = ".flops/skills"
"""技能在 workspace 内的规范目录。"""

# GitHub 自身的命名规则：owner ≤39 字符、不以连字符起止；repo ≤100 字符。
# 收得比 GitHub 还紧一点没坏处 —— 认不出的仓库名拒绝安装即可，代价只是少支持一个边角。
_GH_OWNER_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,38}[A-Za-z0-9])?$")
_GH_REPO_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$")

# Windows 盘符（C:/…）与 UNC（//server/share）—— 与前导 `/` 同属「带根」。
_DRIVE_PREFIX_RE = re.compile(r"^[A-Za-z]:")


# ── 1. 落点 ──────────────────────────────────────────────────────────────────

def install_relative_path_ok(rel: str) -> bool:
    """安装目标是否落在 workspace 的 ``.flops/skills/``（或兼容路径 ``skills/``）内。

    这是**围墙**，不是格式校验。判据只有一条：拼到 workspace 根之后，结果还在墙内吗。

    - ``..`` 一律拒 —— 有它就无法在不接触文件系统的前提下断言最终落点；
    - **绝对路径在归一化之前就拒**。这条不能靠白名单兜：先 ``strip("/")`` 再判首段，
      等于把 ``/skills/x`` 悄悄当成了 ``skills/x`` 放行，而 POSIX 下
      ``os.path.join(root, "/skills/x")`` 的结果是 ``/skills/x`` —— 落到文件系统根，
      而不是 workspace 里。字段语义是「相对路径」，带根就是错的，不该替它猜。
      Windows 盘符与 UNC 同理。

    墙外仍有一类此处**看不见**的绕过：workspace 内的符号链接指向外部。那必须在真正
    落盘的执行端上判（只有它能 resolve），本函数不假装管得了。
    """
    raw = str(rel or "").replace("\\", "/").strip()
    if not raw:
        return False
    if raw.startswith("/") or _DRIVE_PREFIX_RE.match(raw):
        return False
    parts = raw.strip("/").split("/")
    if not parts or not parts[0]:
        return False
    if ".." in parts:
        return False
    if parts[0] == "skills":
        return True
    return len(parts) >= 2 and parts[0] == ".flops" and parts[1] == "skills"


def default_install_relative(slug: str) -> str:
    """没指定落点时的默认目录。slug 为空则退到 skills 根（调用方仍要过围墙校验）。"""
    s = str(slug or "").strip()
    return f"{SKILLS_DIR}/{s}" if s else SKILLS_DIR


def normalize_skill_md_relative(skill_md_relative: str, skill_slug: str) -> str:
    """把「技能目录」或「SKILL.md 路径」统一成指向 SKILL.md 的相对路径。

    上游可能给目录、给文件、给空 —— 三种都得能用，因为这个值一半来自模型。
    """
    r = str(skill_md_relative or "").strip().replace("\\", "/")
    slug = str(skill_slug or "").strip()
    if not r:
        return f"{SKILLS_DIR}/{slug}/SKILL.md" if slug else ""
    r = r.rstrip("/")
    return r if r.lower().endswith("skill.md") else f"{r}/SKILL.md"


# ── 2. 来源 ──────────────────────────────────────────────────────────────────

def parse_github_install_url(raw: str) -> Optional[Tuple[str, str, Optional[str]]]:
    """解析公开 GitHub 仓库 URL → ``(owner, repo, ref)``；认不出返回 ``None``。

    接受 ``https://github.com/o/r`` 与 ``.../tree/<ref>``（ref 可含斜杠，如
    ``release/v2``）。每一条拒绝都对应一种把它变成任意下载器的手法：

    - 非 http(s)：``file://`` 能读服务端本地文件；
    - host 必须精确是 github.com：``github.com.evil.tld``、``evil.tld/github.com``
      都长得像；只额外认 ``www.`` 前缀；
    - URL 里带 userinfo 一律拒：``https://github.com@evil.tld/`` 的真实 host 是
      evil.tld，肉眼极易看反；
    - ref 里含 ``..``：ref 会拼进 archive URL，也会影响解压后的目录名。
    """
    s = str(raw or "").strip()
    if not s:
        return None
    try:
        u = urlparse(s)
    except ValueError:
        return None
    if u.scheme not in ("http", "https"):
        return None
    if u.username or u.password:
        return None
    try:
        if u.port not in (None, 80, 443):
            return None
    except ValueError:                      # 端口不是数字 → urlparse 在此处才抛
        return None
    host = (u.hostname or "").lower()
    if host == "www.github.com":
        host = "github.com"
    if host != "github.com":
        return None

    parts = [p for p in unquote(u.path or "").split("/") if p]
    if len(parts) < 2:
        return None
    owner, repo = parts[0], parts[1]
    if repo.endswith(".git"):
        repo = repo[:-4]
    if not _GH_OWNER_RE.match(owner) or not _GH_REPO_RE.match(repo):
        return None
    if ".." in owner or ".." in repo:
        return None

    if len(parts) == 2:
        return owner, repo, None
    if parts[2] == "tree" and len(parts) >= 4:
        ref = "/".join(parts[3:])
        if not ref or ".." in ref.split("/"):
            return None
        return owner, repo, ref
    return None                             # /issues、/blob 等非仓库根路径不猜


# ── 3. 命名 ──────────────────────────────────────────────────────────────────

def native_slug_install_conflict(
    *, slug: str, extract_rel: str, is_native_slug: Callable[[str], bool]
) -> Optional[Dict[str, Any]]:
    """安装名是否撞上内置技能；撞了返回可直接回给 agent 的错误结构，否则 ``None``。

    **落盘的文件夹名才是最终生效的名字**，所以 slug 与解压目录的 basename 两个都要
    查 —— 只查 slug 的话，``skill_slug=mine`` 配 ``路径=.flops/skills/search`` 就绕过去了，
    此后 ``/search`` 会解析到用户装的那份。这是一条静默的劫持路径：没有报错，
    只是内置技能被换掉了。
    """
    def _conflict(name: str) -> Optional[Dict[str, Any]]:
        s = str(name or "").strip()
        if not s or not is_native_slug(s):
            return None
        return {
            "success": False,
            "error": (
                f"Cannot install skill named '{s}' on executor: it collides with a native "
                f"built-in skill. Native slugs are reserved so that '/{s}' (and invoke_skill) "
                "always resolve to the platform version. Choose a different skill_slug, or "
                "override skills_relative_path so the install folder basename differs."
            ),
            "error_code": "native_slug_conflict",
            "slug": s,
        }

    if (resp := _conflict(slug)) is not None:
        return resp
    folder = str(extract_rel or "").replace("\\", "/").strip("/").split("/")[-1]
    if folder and folder != str(slug or "").strip():
        return _conflict(folder)
    return None


# ── 参数容错 ─────────────────────────────────────────────────────────────────

_SLUG_ARG_KEYS = ("skill_slug", "slug", "package_slug", "skill_name", "skill")


def coalesce_slug_argument(arguments: Any) -> Any:
    """从模型给的参数里取技能名 —— 它常把字段名记成 ``skill_name`` / ``skill``。

    只认标量：list/dict 出现在这些键上多半是别的语义（如 ``skills: [...]`` 批量列表），
    拿来当技能名会安装一个名字叫 ``['a','b']`` 的东西。
    """
    if not isinstance(arguments, dict):
        return None
    arguments = cast(Dict[str, Any], arguments)
    for key in _SLUG_ARG_KEYS:
        v = arguments.get(key)
        if v is None or isinstance(v, (list, dict)):
            continue
        if isinstance(v, str) and not v.strip():
            continue
        return v
    return None


def github_archive_zip_url(owner: str, repo: str, ref: str) -> str:
    """archive zip 下载地址。ref 整体转义 —— 它可能含斜杠（``release/v2``）。"""
    from urllib.parse import quote

    return f"https://github.com/{owner}/{repo}/archive/{quote(ref, safe='')}.zip"


__all__ = [
    "SKILLS_DIR",
    "install_relative_path_ok",
    "default_install_relative",
    "normalize_skill_md_relative",
    "parse_github_install_url",
    "github_archive_zip_url",
    "native_slug_install_conflict",
    "coalesce_slug_argument",
]
