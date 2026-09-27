"""FlowBase app bundler — turn a multi-file source map into one self-contained HTML.

Creation-time an app can be authored as several files (``sources`` map: relative
path → text). The stored/served artifact is still a single HTML document
(``config.source``): the runtime iframe renders exactly one blob under
``default-src 'none'`` (no network, opaque origin), so anything the app references
must be inlined. This module is that inliner.

Pipeline (all in a throwaway temp dir; resolution is locked inside the app tree):
  1. validate the map — safe relative paths, an ``index.html`` entry, size caps;
  2. materialize every file into the temp dir;
  3. scan ``index.html`` for *local* ``<script src>`` / ``<link rel=stylesheet href>``
     refs — external (``http(s)://`` / ``//`` / ``data:``) refs are left untouched
     (CSP blocks them anyway; the author shouldn't use them);
  4. bundle each local entry with esbuild (``--bundle``): ESM ``import``/``export``
     across the app's own files is resolved and tree-shaken into one blob;
  5. inline each bundle back into the HTML (``<script src>`` → ``<script>…</script>``,
     ``<link>`` → ``<style>…</style>``) and return the merged document.

esbuild is the resolver *and* the validator: a bare import (``import x from 'react'``)
has no npm/no network to resolve against, so esbuild fails with a ``Could not
resolve`` error which we surface verbatim (temp path stripped). Circular imports are
left to esbuild's browser-ESM semantics — not pre-rejected. esbuild is a static Go
binary invoked as a subprocess; no Node, no network.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import subprocess
import tempfile
from typing import Any, Dict, List, Optional, Tuple, cast


async def run_subprocess(
    argv: List[str], *, cwd: Optional[str] = None,
    stdin: Optional[bytes] = None, timeout: float,
) -> Tuple[int, bytes]:
    # Not asyncio.create_subprocess_*: uvloop's fork can deadlock pre-exec and freeze the event loop.
    def _run() -> Tuple[int, bytes]:
        cp = subprocess.run(
            argv, cwd=cwd, input=stdin,
            stdin=None if stdin is not None else subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
            timeout=timeout, check=False,
        )
        return cp.returncode, cp.stderr
    return await asyncio.to_thread(_run)

# ── esbuild binary resolution ────────────────────────────────────────────────
# Prefer an explicit override, then the copy vendored next to this module
# (committed static Go binary, version-pinned), then anything on PATH.

def _resolve_esbuild() -> Optional[str]:
    for env in ("FLOWBASE_ESBUILD_BIN", "ESBUILD_BIN"):
        p = os.getenv(env)
        if p and os.path.isfile(p) and os.access(p, os.X_OK):
            return p
    vendored = os.path.join(os.path.dirname(__file__), "vendor", "esbuild")
    if os.path.isfile(vendored) and os.access(vendored, os.X_OK):
        return vendored
    return shutil.which("esbuild")


_ESBUILD_BIN = _resolve_esbuild()

# ── limits ───────────────────────────────────────────────────────────────────
ENTRY_HTML = "index.html"
_SOURCES_TOTAL_MAX = 1_000_000  # raw sources map sanity cap (~1MB across all files)
_MAX_FILES = 64                 # a hand-authored app should never approach this
_ESBUILD_TIMEOUT = 20.0

# file extensions esbuild will bundle as JS entries (referenced by <script src>)
_JS_EXTS = (".js", ".mjs", ".jsx", ".ts", ".tsx")


class BundleError(ValueError):
    """A source map could not be bundled (bad paths, esbuild error, size cap …).
    Subclasses ValueError so the flowbase tool dispatch surfaces a clean message
    to the LLM instead of a traceback — same contract as ApiError."""


# ── source-map validation ─────────────────────────────────────────────────────

def _safe_relpath(path: object) -> str:
    """Normalize + guard one source path. Returns the canonical posix relpath.
    Rejects absolute paths, ``..`` escapes, empty / weird segments — bundling must
    never touch anything outside the throwaway app tree."""
    if not isinstance(path, str) or not path.strip():
        raise BundleError("sources 的文件路径必须是非空字符串")
    p = path.strip().replace("\\", "/")
    if p.startswith("/"):
        raise BundleError(f"文件路径必须是相对路径（不能以 / 开头）：{path!r}")
    parts: List[str] = []
    for seg in p.split("/"):
        if seg in ("", "."):
            continue
        if seg == "..":
            raise BundleError(f"文件路径不能包含 ..（禁止越出 app 目录）：{path!r}")
        parts.append(seg)
    if not parts:
        raise BundleError(f"非法文件路径：{path!r}")
    return "/".join(parts)


def normalize_sources(sources: object) -> Dict[str, str]:
    """Validate + canonicalize an Agent-supplied ``sources`` map. Returns a new
    ``{relpath: text}`` dict. Raises BundleError on anything malformed so the write
    is rejected before it can persist a half-broken app."""
    if not isinstance(sources, dict) or not sources:
        raise BundleError("sources 必须是非空对象（文件路径 → 文件内容）")
    sources = cast(Dict[Any, Any], sources)
    if len(sources) > _MAX_FILES:
        raise BundleError(f"文件数过多（{len(sources)} > {_MAX_FILES}）")
    out: Dict[str, str] = {}
    total = 0
    for raw_path, content in sources.items():
        rel = _safe_relpath(raw_path)
        if not isinstance(content, str):
            raise BundleError(f"文件内容必须是字符串：{raw_path!r}")
        if rel in out:
            raise BundleError(f"重复的文件路径（归一化后冲突）：{raw_path!r}")
        out[rel] = content
        total += len(content)
    if total > _SOURCES_TOTAL_MAX:
        raise BundleError(
            f"sources 总量过大（{total} > {_SOURCES_TOTAL_MAX} 字符）——请精简源码"
        )
    if ENTRY_HTML not in out:
        raise BundleError(f"多文件 app 必须包含入口文件 {ENTRY_HTML!r}")
    return out


# ── html ref scanning + inlining ──────────────────────────────────────────────
# Pragmatic tag matching over the raw HTML string. The app HTML follows our
# documented convention (a normal <script src>/<link> per ref), so we don't need a
# full HTML serializer — we splice replacements back by span.

# an HTML attribute value: double-quoted, single-quoted, or unquoted.
_VAL = r"""(?:"([^"]*)"|'([^']*)'|([^\s"'=<>`]+))"""
_SCRIPT_SRC_RE = re.compile(
    rf"<script\b([^>]*?)\bsrc\s*=\s*{_VAL}([^>]*?)>\s*</script\s*>",
    re.IGNORECASE | re.DOTALL,
)
_LINK_RE = re.compile(r"<link\b(?P<attrs>[^>]*?)/?>", re.IGNORECASE | re.DOTALL)
# name (+ optional value across the three quote styles); value spread over groups 2-4.
_ATTR_RE = re.compile(rf"""([a-zA-Z_:][\w:-]*)(?:\s*=\s*{_VAL})?""", re.DOTALL)


def _script_src(m: "re.Match[str]") -> str:
    return m.group(2) if m.group(2) is not None else (m.group(3) if m.group(3) is not None else (m.group(4) or ""))


def _parse_attrs(attrs: str) -> Dict[str, str]:
    """Flatten a tag's attribute string into ``{name_lower: value}`` (value across
    any quote style; valueless attrs map to '')."""
    out: Dict[str, str] = {}
    for mt in _ATTR_RE.finditer(attrs):
        val = mt.group(2) if mt.group(2) is not None else (mt.group(3) if mt.group(3) is not None else mt.group(4))
        out[mt.group(1).lower()] = val if val is not None else ""
    return out


def _is_external_ref(ref: str) -> bool:
    r = ref.strip().lower()
    return r.startswith(("http://", "https://", "//", "data:", "blob:"))


def _resolve_ref(ref: str, sources: Dict[str, str]) -> Optional[str]:
    """Map an HTML ref (``./index.js``) to a key in ``sources``. Returns the
    resolved key, or None for an external ref that should be left alone."""
    if _is_external_ref(ref):
        return None
    return _safe_relpath(ref)


def _neutralize_close(code: str, tag: str) -> str:
    """Make bundled code safe to embed in a raw ``<tag>``…``</tag>`` block: a
    literal ``</script`` inside a JS string would otherwise close the tag early."""
    return re.sub(rf"</\s*{tag}", rf"<\\/{tag}", code, flags=re.IGNORECASE)


# ── import jail ───────────────────────────────────────────────────────────────
# The source-map keys and the HTML <script src>/<link href> refs are jailed by
# ``_safe_relpath``. But esbuild resolves the ``import``/``@import`` statements
# *inside* the files itself, with cwd = the app tree — so ``import "../../etc/passwd"``
# would escape and esbuild would read/inline (success) or quote-in-error (failure)
# an arbitrary host file. We shut both doors: on success the ``--metafile`` lists
# every resolved input and we reject any that climbs out; on failure the escaping
# path can surface in stderr (with a snippet of the foreign file), so the error
# scrubber collapses it to a generic message instead of echoing the leak.
_JAIL_MSG = (
    "import 越出 app 目录：只能相对 import app 内的文件，禁止引用 app 外或系统文件"
)


def _path_escapes_jail(p: object) -> bool:
    """True if a bundle input path (esbuild reports inputs relative to cwd = the app
    root) points outside the app tree — an absolute path or a ``..`` climbing above
    the root."""
    if not isinstance(p, str) or not p:
        return False
    q = p.replace("\\", "/")
    if q.startswith("/") or (len(q) > 1 and q[1] == ":"):  # posix-abs or win drive
        return True
    norm = os.path.normpath(q).replace("\\", "/")
    return norm == ".." or norm.startswith("../")


def _assert_metafile_in_jail(meta_path: str) -> None:
    """Reject a *successful* build whose metafile lists any input outside the app
    tree. Fails closed if the metafile can't be read/parsed (can't prove safety)."""
    try:
        with open(meta_path, "r", encoding="utf-8") as f:
            meta: Any = json.loads(f.read() or "{}")
    except (OSError, ValueError):
        raise BundleError("打包校验失败：无法读取构建元数据")
    inputs: Any = meta.get("inputs") or {}
    for inp in inputs:
        if _path_escapes_jail(inp):
            raise BundleError(_JAIL_MSG)


async def _run_esbuild(entry_rel: str, workdir: str, *, fmt: str) -> str:
    """Bundle ``entry_rel`` (relative to ``workdir``) and return the bundle text.
    Runs with cwd=workdir + a relative entry so esbuild's messages/comments carry
    clean in-app paths (``index.js:3:1``) rather than temp-dir noise. See the import
    jail note above: ``--metafile`` (success) + ``_clean_esbuild_err`` (failure)
    keep esbuild's own ``import`` resolution from escaping the app tree."""
    if not _ESBUILD_BIN:
        raise BundleError(
            "打包器不可用：未找到 esbuild 二进制（检查 vendor/esbuild 或 ESBUILD_BIN）"
        )
    # --metafile needs an on-disk output path (can't pair with stdout). Keep both
    # scratch files OUTSIDE the app tree so they never register as inputs.
    out_fd, out_path = tempfile.mkstemp(prefix="flowbase_bundle_", suffix=".out")
    meta_fd, meta_path = tempfile.mkstemp(prefix="flowbase_meta_", suffix=".json")
    os.close(out_fd)
    os.close(meta_fd)
    argv = [
        _ESBUILD_BIN, entry_rel,
        "--bundle", f"--format={fmt}",
        "--charset=utf8",        # keep non-ASCII (中文 UI 文案) literal, not \u-escaped
        "--log-level=warning",
        f"--outfile={out_path}",
        f"--metafile={meta_path}",
    ]
    try:
        try:
            returncode, err = await run_subprocess(
                argv, cwd=workdir, timeout=_ESBUILD_TIMEOUT,
            )
        except subprocess.TimeoutExpired:
            raise BundleError(f"打包超时（>{_ESBUILD_TIMEOUT:.0f}s）：{entry_rel}")
        except OSError as e:
            raise BundleError(f"无法启动打包器：{e}")
        if returncode != 0:
            detail = _clean_esbuild_err(err.decode("utf-8", "replace"), workdir)
            raise BundleError(f"打包失败（{entry_rel}）：\n{detail}")
        # success — enforce the jail from esbuild's authoritative input list BEFORE
        # the bundle (which may already carry inlined foreign bytes) leaves here.
        _assert_metafile_in_jail(meta_path)
        with open(out_path, "r", encoding="utf-8", errors="replace") as f:
            return f.read()
    finally:
        for p in (out_path, meta_path):
            try:
                os.remove(p)
            except OSError:
                pass


# esbuild prints an error location as an indented ``<path>:line:col:`` line (the
# next line quotes that file's source). We match that line to spot an escaping path.
_ESBUILD_LOC_RE = re.compile(r"^[ \t]{2,}(\S[^:]*):\d+:\d+:[ \t]*$", re.MULTILINE)


def _err_references_escape(text: str) -> bool:
    """Does an esbuild error point at a file outside the app tree? If so the message
    is carrying foreign bytes (the quoted source line) and must not be surfaced."""
    for m in _ESBUILD_LOC_RE.finditer(text):
        if _path_escapes_jail(m.group(1)):
            return True
    return False


def _clean_esbuild_err(text: str, workdir: str) -> str:
    """Strip the temp workdir prefix from esbuild's error text so the Agent sees
    in-app relative paths, and cap length. If the error points at a file outside the
    app tree (a ``../../etc/passwd`` import esbuild failed to parse), it can quote
    that file's contents — so replace the whole message with a generic jail message
    rather than echo the leak."""
    text = text.replace(workdir.rstrip("/") + "/", "").replace(workdir, "")
    if _err_references_escape(text):
        return _JAIL_MSG
    text = text.strip()
    return text[:1200] if len(text) > 1200 else text


async def bundle_app(sources: object) -> str:
    """Bundle a validated/raw ``sources`` map into one self-contained HTML string
    (the derived ``config.source``). Raises BundleError on any failure so the
    caller can reject the write and pass the message straight to the Agent.

    Accepts either an already-``normalize_sources``'d dict or a raw one (it
    re-normalizes idempotently)."""
    src_map = normalize_sources(sources)
    html = src_map[ENTRY_HTML]

    tmp = tempfile.mkdtemp(prefix="flowbase_app_")
    try:
        # materialize every file (create parent dirs for nested paths)
        for rel, content in src_map.items():
            dest = os.path.join(tmp, rel)
            os.makedirs(os.path.dirname(dest) or tmp, exist_ok=True)
            with open(dest, "w", encoding="utf-8") as f:
                f.write(content)

        # collect replacements as (start, end, new_text); apply right-to-left so
        # earlier spans keep their offsets.
        repls: List[Tuple[int, int, str]] = []

        # <script src="./local.js"> → inline bundle
        for m in _SCRIPT_SRC_RE.finditer(html):
            ref = _script_src(m)
            key = _resolve_ref(ref, src_map)
            if key is None:
                continue  # external ref — leave as-is (CSP will block anyway)
            if key not in src_map:
                raise BundleError(f"{ENTRY_HTML} 引用了不存在的脚本文件：{ref!r}")
            if not key.lower().endswith(_JS_EXTS):
                raise BundleError(f"<script src> 只能引用 JS 文件：{ref!r}")
            attrs = _parse_attrs((m.group(1) or "") + " " + (m.group(5) or ""))
            is_module = attrs.get("type", "").strip().lower() == "module"
            fmt = "esm" if is_module else "iife"
            code = await _run_esbuild(key, tmp, fmt=fmt)
            code = _neutralize_close(code, "script")
            type_attr = ' type="module"' if is_module else ""
            repls.append((m.start(), m.end(), f"<script{type_attr}>\n{code}</script>"))

        # <link rel="stylesheet" href="./local.css"> → inline <style>
        for m in _LINK_RE.finditer(html):
            attrs = _parse_attrs(m.group("attrs") or "")
            if attrs.get("rel", "").strip().lower() != "stylesheet":
                continue
            href = attrs.get("href", "")
            key = _resolve_ref(href, src_map)
            if key is None:
                continue  # external stylesheet — leave as-is
            if key not in src_map:
                raise BundleError(f"{ENTRY_HTML} 引用了不存在的样式文件：{href!r}")
            css = await _run_esbuild(key, tmp, fmt="esm")
            css = _neutralize_close(css, "style")
            repls.append((m.start(), m.end(), f"<style>\n{css}</style>"))

        for start, end, new in sorted(repls, key=lambda r: r[0], reverse=True):
            html = html[:start] + new + html[end:]

        _assert_no_local_refs(html, src_map)
        return html
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _assert_no_local_refs(html: str, src_map: Dict[str, str]) -> None:
    """Safety net: after inlining, no *local* <script src>/<link stylesheet href>
    may remain — an opaque-origin srcdoc iframe can't fetch relative URLs, so a
    surviving local ref means a silently-broken app. Reject with a clear error
    instead of shipping it."""
    for m in _SCRIPT_SRC_RE.finditer(html):
        if _resolve_ref(_script_src(m), src_map) is not None:
            raise BundleError(
                f"index.html 里有未能内联的本地脚本引用：{_script_src(m)!r}——请确认它是标准的 "
                f"<script src=\"./x.js\"></script> 且文件在 sources 里"
            )
    for m in _LINK_RE.finditer(html):
        a = _parse_attrs(m.group("attrs") or "")
        if a.get("rel", "").strip().lower() == "stylesheet" and _resolve_ref(a.get("href", ""), src_map) is not None:
            raise BundleError(
                f"index.html 里有未能内联的本地样式引用：{a.get('href')!r}——请确认它是标准的 "
                f"<link rel=\"stylesheet\" href=\"./x.css\">"
            )


def bundler_available() -> bool:
    """Whether an esbuild binary was resolved (multi-file apps need it)."""
    return _ESBUILD_BIN is not None


def safe_relpath(path: str) -> str:
    """Public wrapper: canonicalize + guard one in-app relative path (used by the
    file-granular edit ops to resolve/validate a ``path`` before touching the map)."""
    return _safe_relpath(path)
