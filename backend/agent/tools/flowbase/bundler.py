"""FlowBase app bundler — turn a multi-file source map into one self-contained HTML.

Creation-time an app can be authored as several files (``sources`` map: relative
path → text). The stored/served artifact is still a single HTML document
(``config.source``): the runtime iframe renders exactly one blob under
``default-src 'none'`` (no network, opaque origin), so anything the app references
must be inlined. This module is that inliner.

Pipeline (all in a throwaway temp dir; resolution is locked inside the app tree):
  1. validate the map — safe relative paths, the runtime's entry, size caps;
  2. materialize every file into the temp dir;
  3. scan ``index.html`` for *local* ``<script src>`` / ``<link rel=stylesheet href>``
     refs — external (``http(s)://`` / ``//`` / ``data:``) refs are left untouched
     (CSP blocks them anyway; the author shouldn't use them);
  4. bundle each local entry with esbuild (``--bundle``): ESM ``import``/``export``
     across the app's own files is resolved and tree-shaken into one blob;
  5. inline each bundle back into the HTML (``<script src>`` → ``<script>…</script>``,
     ``<link>`` → ``<style>…</style>``) and return the merged document.

For the default ``html`` runtime, bare imports have no npm/no network to resolve
against. ``react-v1`` adds a fixed, vendored allowlist for React 19.2 while keeping
all other bare imports closed. Circular imports are left to esbuild's browser-ESM
semantics. esbuild is a static Go binary invoked as a subprocess; no Node or network.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
from html import escape as html_escape
from html.parser import HTMLParser
from typing import Any, Callable, Dict, List, Optional, Tuple, TypeVar, cast

from typing_extensions import override

_T = TypeVar("_T")


class _BundleCancelled(BaseException):
    """Internal sentinel raised inside the bundler worker thread on asyncio cancellation."""


def _consume_cancelled_future(fut: asyncio.Future[Any]) -> None:
    if not fut.cancelled():
        fut.exception()


async def _run_cancellable_in_thread(
    fn: Callable[..., _T], *args: Any,
) -> _T:
    """Run a single-owner workspace lifecycle in one worker thread.

    All file writes, esbuild subprocess calls, output reads, and rmtree cleanup
    stay serialized on that owner thread so asyncio cancellation can never race
    with directory deletion or leave an orphaned subprocess/tempdir behind.
    """
    cancel_event = threading.Event()

    def _worker() -> Any:
        try:
            return fn(*args, cancel_event)
        except _BundleCancelled:
            return None

    fut = asyncio.get_running_loop().run_in_executor(None, _worker)
    try:
        return cast(_T, await asyncio.shield(fut))
    except asyncio.CancelledError:
        cancel_event.set()
        try:
            await asyncio.shield(fut)
        except BaseException:
            fut.add_done_callback(_consume_cancelled_future)
        raise


def _run_esbuild_subprocess_sync(
    argv: List[str], *, cwd: str, timeout: float,
    cancel_event: threading.Event,
) -> Tuple[int, bytes]:
    """Run esbuild in the worker thread with responsive cancellation & clean reaping."""
    if cancel_event.is_set():
        raise _BundleCancelled()
    proc = subprocess.Popen(
        argv, cwd=cwd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )
    deadline = time.monotonic() + timeout
    try:
        while True:
            if cancel_event.is_set():
                proc.kill()
                try:
                    proc.communicate(timeout=1.0)
                except subprocess.TimeoutExpired:
                    proc.wait()
                raise _BundleCancelled()
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                proc.kill()
                try:
                    _, err = proc.communicate(timeout=1.0)
                except subprocess.TimeoutExpired:
                    proc.wait()
                    err = b""
                raise subprocess.TimeoutExpired(argv, timeout, stderr=err or b"")
            try:
                _, err = proc.communicate(timeout=min(remaining, 0.05))
                return (proc.returncode if proc.returncode is not None else -1), (err or b"")
            except subprocess.TimeoutExpired:
                continue
    except BaseException:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
        raise


def _materialize_sources(
    tmp: str, src_map: Dict[str, str], cancel_event: threading.Event,
) -> None:
    for rel, content in src_map.items():
        if cancel_event.is_set():
            raise _BundleCancelled()
        dest = os.path.join(tmp, rel)
        os.makedirs(os.path.dirname(dest) or tmp, exist_ok=True)
        with open(dest, "w", encoding="utf-8") as f:
            f.write(content)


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
REACT_ENTRY = "main.jsx"
REACT_RUNTIME = "react-v1"
REACT_PUBLIC_IMPORTS = ("react", "react-dom", "react-dom/client", "react/jsx-runtime")
_SOURCES_TOTAL_MAX = 4_000_000  # characters across authoring files (not bytes)
_MAX_FILES = 64                 # a hand-authored app should never approach this
_ESBUILD_TIMEOUT = 20.0

# file extensions esbuild will bundle as JS entries (referenced by <script src>)
_JS_EXTS = (".js", ".mjs", ".jsx", ".ts", ".tsx")
_STATIC_IMPORT_RE = re.compile(
    r"^\s*(?:import\s+(?:[^;\n]*?\s+from\s+)?|export\s+[^;\n]*?\s+from\s+)[\"']([^\"']+)[\"']",
    re.MULTILINE,
)
_CALL_IMPORT_RE = re.compile(r"\b(?:import|require)\s*\(\s*[\"']([^\"']+)[\"']")


class BundleError(ValueError):
    """A source map could not be bundled (bad paths, esbuild error, size cap …).
    Subclasses ValueError so the flowbase tool dispatch surfaces a clean message
    to the LLM instead of a traceback — same contract as ApiError."""


class _AppHTMLParser(HTMLParser):
    """Check script/style containers using HTML raw-text semantics.

    CSS insertion offsets refer to the original HTML, never generated JS strings.
    """

    def __init__(self, source: str) -> None:
        super().__init__(convert_charrefs=False)
        self._line_offsets = [0] + [m.end() for m in re.finditer("\n", source)]
        self._open: Optional[Tuple[str, int, int]] = None
        self.head_insert: Optional[int] = None
        self.prefix_end = 0
        self.references: List[Tuple[str, str]] = []
        self.reference_offsets: set[int] = set()

    def _offset(self) -> int:
        line, col = self.getpos()
        return self._line_offsets[line - 1] + col

    @override
    def handle_decl(self, decl: str) -> None:
        if decl.lower().startswith("doctype"):
            self.prefix_end = self._offset() + len(decl) + 3

    @override
    def handle_starttag(self, tag: str, attrs: List[Tuple[str, Optional[str]]]) -> None:
        if tag in ("script", "style"):
            line, col = self.getpos()
            self._open = (tag, line, col + 1)
        end = self._offset() + len(self.get_starttag_text() or "")
        if tag == "head":
            self.head_insert = end
        elif tag == "html":
            self.prefix_end = end
        a = dict(attrs)
        if tag in ("script", "link"):
            self.reference_offsets.add(self._offset())
        if tag == "script" and a.get("src"):
            self.references.append(("script", a["src"] or ""))
        elif tag == "link" and (a.get("rel") or "").lower() == "stylesheet":
            self.references.append(("stylesheet", a.get("href") or ""))

    @override
    def handle_startendtag(self, tag: str, attrs: List[Tuple[str, Optional[str]]]) -> None:
        if tag in ("script", "style"):
            line, col = self.getpos()
            raise BundleError(f"HTML 结构不完整：第 {line} 行第 {col + 1} 列 <{tag}/> 不能自闭合，请补 </{tag}>")
        self.handle_starttag(tag, attrs)

    @override
    def handle_endtag(self, tag: str) -> None:
        if tag == "head":
            self.head_insert = self._offset()
        if tag not in ("script", "style"):
            return
        if self._open is None or self._open[0] != tag:
            line, col = self.getpos()
            raise BundleError(f"HTML 结构不完整：第 {line} 行第 {col + 1} 列 </{tag}> 没有对应的 <{tag}>")
        self._open = None

    @override
    def close(self) -> None:
        super().close()
        if self._open is not None:
            tag, line, col = self._open
            raise BundleError(f"HTML 结构不完整：第 {line} 行第 {col} 列 <{tag}> 未闭合，请补 </{tag}>")


def _parse_app_html(source: str) -> _AppHTMLParser:
    parser = _AppHTMLParser(source)
    parser.feed(source)
    parser.close()
    return parser


def check_html_structure(source: str) -> None:
    """Ignore tag-like text inside JS/CSS/comments when validating containers."""
    _parse_app_html(source)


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


def normalize_sources(sources: object, *, runtime: str = "html") -> Dict[str, str]:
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
    if runtime == REACT_RUNTIME:
        if REACT_ENTRY not in out:
            raise BundleError(f"react-v1 app 必须包含入口文件 {REACT_ENTRY!r}")
    elif runtime == "html":
        if ENTRY_HTML not in out:
            raise BundleError(f"多文件 app 必须包含入口文件 {ENTRY_HTML!r}")
    else:
        raise BundleError(f"不支持的 app runtime：{runtime!r}（可用：html、react-v1）")
    return out


def _assert_react_imports(src_map: Dict[str, str]) -> None:
    allowed = set(REACT_PUBLIC_IMPORTS)
    for path, source in src_map.items():
        if not path.lower().endswith(_JS_EXTS):
            continue
        specs = [m.group(1) for m in _STATIC_IMPORT_RE.finditer(source)]
        specs.extend(m.group(1) for m in _CALL_IMPORT_RE.finditer(source))
        for spec in specs:
            if spec.startswith(("./", "../")):
                continue
            if spec not in allowed:
                raise BundleError(
                    f"react-v1 不允许 bare import {spec!r}；可用导入："
                    + "、".join(REACT_PUBLIC_IMPORTS)
                )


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


def _assert_metafile_in_jail(
    meta_path: str, *, workdir: Optional[str] = None, allowed_root: Optional[str] = None,
) -> Dict[str, Any]:
    """Reject a *successful* build whose metafile lists any input outside the app
    tree. Fails closed if the metafile can't be read/parsed (can't prove safety)."""
    try:
        with open(meta_path, "r", encoding="utf-8") as f:
            meta: Any = json.loads(f.read() or "{}")
    except (OSError, ValueError):
        raise BundleError("打包校验失败：无法读取构建元数据")
    inputs: Any = meta.get("inputs") or {}
    for inp in inputs:
        if _path_escapes_jail(inp) and not (
            allowed_root is not None and workdir is not None
            and os.path.commonpath((os.path.realpath(os.path.join(workdir, inp)), os.path.realpath(allowed_root)))
                == os.path.realpath(allowed_root)
        ):
            raise BundleError(_JAIL_MSG)
    return cast(Dict[str, Any], meta)


def _run_esbuild_sync(
    entry_rel: str, workdir: str, fmt: str,
    runtime: str, vendor_root: Optional[str],
    cancel_event: threading.Event,
) -> Tuple[str, List[str]]:
    """Synchronous esbuild invocation + metafile/output validation + cleanup on the owner thread."""
    if cancel_event.is_set():
        raise _BundleCancelled()
    if not _ESBUILD_BIN:
        raise BundleError(
            "打包器不可用：未找到 esbuild 二进制（检查 vendor/esbuild 或 ESBUILD_BIN）"
        )
    # --metafile needs an on-disk output path (can't pair with stdout). Keep both
    # scratch files OUTSIDE the app tree so they never register as inputs.
    out_dir = tempfile.mkdtemp(prefix="flowbase_bundle_")
    extension = ".css" if entry_rel.lower().endswith(".css") else ".js"
    out_path = os.path.join(out_dir, "entry" + extension)
    meta_path = os.path.join(out_dir, "meta.json")
    argv = [
        _ESBUILD_BIN, entry_rel,
        "--bundle", f"--format={fmt}",
        "--charset=utf8",        # keep non-ASCII (中文 UI 文案) literal, not \u-escaped
        "--log-level=warning",
        f"--outfile={out_path}",
        f"--metafile={meta_path}",
    ]
    if runtime == REACT_RUNTIME:
        if vendor_root is None:
            raise BundleError("react-v1 vendor 不可用")
        packages = os.path.join(vendor_root, "packages")
        argv.extend([
            "--platform=browser", "--target=es2020", "--minify",
            "--jsx=automatic", "--jsx-import-source=react",
            '--define:process.env.NODE_ENV="production"',
            f"--alias:react={os.path.join(packages, 'react')}",
            f"--alias:react-dom={os.path.join(packages, 'react-dom')}",
            f"--alias:scheduler={os.path.join(packages, 'scheduler')}",
            "--loader:.svg=dataurl", "--loader:.png=dataurl",
            "--loader:.jpg=dataurl", "--loader:.jpeg=dataurl",
            "--loader:.gif=dataurl", "--loader:.webp=dataurl",
        ])
    try:
        try:
            returncode, err = _run_esbuild_subprocess_sync(
                argv, cwd=workdir, timeout=_ESBUILD_TIMEOUT, cancel_event=cancel_event,
            )
        except subprocess.TimeoutExpired:
            raise BundleError(f"打包超时（>{_ESBUILD_TIMEOUT:.0f}s）：{entry_rel}")
        except OSError as e:
            raise BundleError(f"无法启动打包器：{e}")
        if cancel_event.is_set():
            raise _BundleCancelled()
        if returncode != 0:
            detail = _clean_esbuild_err(err.decode("utf-8", "replace"), workdir)
            if "Could not resolve" in detail:
                detail += "\nreact-v1 可用 bare import：" + "、".join(REACT_PUBLIC_IMPORTS)
            raise BundleError(f"打包失败（{entry_rel}）：\n{detail}")
        # success — enforce the jail from esbuild's authoritative input list BEFORE
        # the bundle (which may already carry inlined foreign bytes) leaves here.
        meta = _assert_metafile_in_jail(meta_path, workdir=workdir, allowed_root=vendor_root)
        css: List[str] = []
        entry: Optional[str] = None
        outputs: Dict[str, Any] = meta.get("outputs") or {}
        for output in outputs:
            if cancel_event.is_set():
                raise _BundleCancelled()
            path = os.path.realpath(os.path.join(workdir, output))
            if os.path.dirname(path) != os.path.realpath(out_dir):
                raise BundleError("打包输出越出临时目录")
            if path != os.path.realpath(out_path) and not path.endswith(".css"):
                raise BundleError("打包产生了无法内联的额外文件；app 必须是自包含 HTML")
            with open(path, "r", encoding="utf-8") as f:
                content = f.read()
            if path == os.path.realpath(out_path):
                entry = content
            else:
                css.append(content)
        if entry is None:
            raise BundleError("打包失败：缺少入口产物")
        return entry, css
    finally:
        shutil.rmtree(out_dir, ignore_errors=True)


async def _run_esbuild(
    entry_rel: str, workdir: str, *, fmt: str,
    runtime: str = "html", vendor_root: Optional[str] = None,
) -> Tuple[str, List[str]]:
    """Return the entry output and accompanying CSS outputs, in output order.
    Runs with cwd=workdir + a relative entry so esbuild's messages/comments carry
    clean in-app paths (``index.js:3:1``) rather than temp-dir noise. See the import
    jail note above: ``--metafile`` (success) + ``_clean_esbuild_err`` (failure)
    keep esbuild's own ``import`` resolution from escaping the app tree."""
    return await _run_cancellable_in_thread(
        _run_esbuild_sync, entry_rel, workdir, fmt, runtime, vendor_root,
    )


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


def _insert_css(html: str, css_outputs: List[str]) -> str:
    if not css_outputs:
        return html
    parser = _parse_app_html(html)
    css = _neutralize_close("\n".join(css_outputs), "style")
    style = f"<style>\n{css}</style>"
    if parser.head_insert is not None:
        position = parser.head_insert
    else:
        position = parser.prefix_end
        style = f"<head>{style}</head>"
    return html[:position] + style + html[position:]


def _bundle_react_sync(
    src_map: Dict[str, str], name: str, cancel_event: threading.Event,
) -> str:
    if cancel_event.is_set():
        raise _BundleCancelled()
    tmp = tempfile.mkdtemp(prefix="flowbase_react_app_")
    vendor_root = os.path.join(os.path.dirname(__file__), "vendor", REACT_RUNTIME)
    try:
        _materialize_sources(tmp, src_map, cancel_event)
        code, css_outputs = _run_esbuild_sync(
            REACT_ENTRY, tmp, "iife", REACT_RUNTIME, vendor_root, cancel_event,
        )
        code = _neutralize_close(code, "script")
        html = (
            "<!doctype html><html><head><meta charset=\"utf-8\">"
            f"<title>{html_escape(name)}</title></head>"
            f"<body><div id=\"root\"></div><script>{code}</script></body></html>"
        )
        html = _insert_css(html, css_outputs)
        _assert_no_local_refs(html, src_map)
        return html
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


async def _bundle_react(src_map: Dict[str, str], *, name: str) -> str:
    _assert_react_imports(src_map)
    return await _run_cancellable_in_thread(_bundle_react_sync, src_map, name)


def _bundle_html_sync(
    src_map: Dict[str, str],
    html: str,
    parsed_html: _AppHTMLParser,
    cancel_event: threading.Event,
) -> str:
    if cancel_event.is_set():
        raise _BundleCancelled()
    tmp = tempfile.mkdtemp(prefix="flowbase_app_")
    try:
        # materialize every file (create parent dirs for nested paths)
        _materialize_sources(tmp, src_map, cancel_event)

        # collect replacements as (start, end, new_text); apply right-to-left so
        # earlier spans keep their offsets.
        repls: List[Tuple[int, int, str]] = []
        imported_css: List[str] = []

        # <script src="./local.js"> → inline bundle
        for m in _SCRIPT_SRC_RE.finditer(html):
            if m.start() not in parsed_html.reference_offsets:
                continue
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
            code, css_outputs = _run_esbuild_sync(key, tmp, fmt, "html", None, cancel_event)
            imported_css.extend(css_outputs)
            code = _neutralize_close(code, "script")
            type_attr = ' type="module"' if is_module else ""
            repls.append((m.start(), m.end(), f"<script{type_attr}>\n{code}</script>"))

        # <link rel="stylesheet" href="./local.css"> → inline <style>
        for m in _LINK_RE.finditer(html):
            if m.start() not in parsed_html.reference_offsets:
                continue
            attrs = _parse_attrs(m.group("attrs") or "")
            if attrs.get("rel", "").strip().lower() != "stylesheet":
                continue
            href = attrs.get("href", "")
            key = _resolve_ref(href, src_map)
            if key is None:
                continue  # external stylesheet — leave as-is
            if key not in src_map:
                raise BundleError(f"{ENTRY_HTML} 引用了不存在的样式文件：{href!r}")
            css, css_outputs = _run_esbuild_sync(key, tmp, "esm", "html", None, cancel_event)
            imported_css.extend(css_outputs)
            css = _neutralize_close(css, "style")
            repls.append((m.start(), m.end(), f"<style>\n{css}</style>"))

        for start, end, new in sorted(repls, key=lambda r: r[0], reverse=True):
            html = html[:start] + new + html[end:]

        html = _insert_css(html, imported_css)

        _assert_no_local_refs(html, src_map)
        return html
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


async def bundle_app(sources: object, *, runtime: str = "html", name: str = "") -> str:
    """Bundle a validated/raw ``sources`` map into one self-contained HTML string
    (the derived ``config.source``). Raises BundleError on any failure so the
    caller can reject the write and pass the message straight to the Agent.

    Accepts either an already-``normalize_sources``'d dict or a raw one (it
    re-normalizes idempotently)."""
    src_map = normalize_sources(sources, runtime=runtime)
    if runtime == REACT_RUNTIME:
        return await _bundle_react(src_map, name=name)
    html = src_map[ENTRY_HTML]
    # Check user HTML before building or injecting generated styles.
    parsed_html = _parse_app_html(html)
    return await _run_cancellable_in_thread(_bundle_html_sync, src_map, html, parsed_html)


def _assert_no_local_refs(html: str, src_map: Dict[str, str]) -> None:
    """Safety net: after inlining, no *local* <script src>/<link stylesheet href>
    may remain — an opaque-origin srcdoc iframe can't fetch relative URLs, so a
    surviving local ref means a silently-broken app. Reject with a clear error
    instead of shipping it."""
    # Only actual tags count; bundle strings containing HTML are raw text.
    for kind, ref in _parse_app_html(html).references:
        if _resolve_ref(ref, src_map) is not None:
            raise BundleError(
                f"index.html 里有未能内联的本地 {kind} 引用：{ref!r}——"
                "请确认标签格式正确且文件在 sources 里"
            )


def bundler_available() -> bool:
    """Whether an esbuild binary was resolved (multi-file apps need it)."""
    return _ESBUILD_BIN is not None


def safe_relpath(path: str) -> str:
    """Public wrapper: canonicalize + guard one in-app relative path (used by the
    file-granular edit ops to resolve/validate a ``path`` before touching the map)."""
    return _safe_relpath(path)
