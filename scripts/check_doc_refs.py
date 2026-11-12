#!/usr/bin/env python3
"""文档代码引用校验 / 修正。

引用写法：[`唯一片段`](相对路径#L行号)
- 链接文字是反引号包住的**唯一片段**（`def xxx(` / `class Xxx(` / 一行唯一代码或注释），
  它是真相：必须在目标文件里恰好出现一次；
- `#L行号` 是从片段推算出来的，让 VS Code / GitHub 点开就落到那行。行号漂了不用手改：
  `python3 scripts/check_doc_refs.py --fix` 按片段重算并回写。

其它规则：
- 链接文字本身像路径（`docs/x.md`、`x.py`、`dir/`）的是普通文件链接，只查文件存在；
- http(s) / mailto / 页内锚点跳过；
- docs/userdoc/ 中的 /docs/<slug> 站内链接按同目录 <slug>.md 校验；
- 指向 git 子模块内的路径一律跳过并汇总提示（父仓无法可靠校验）。

扫描范围：docs/**/*.md、backend/flops_agent/docs/**/*.md。pre-commit 与 CI 共用本脚本。
pre-push 使用 --revision <commit> 校验待推提交的只读导出，不检查或改写他人工作树/索引。
退出码：0 通过；1 有失败（逐条打印 md:行号 → 原因）。
"""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCAN_DIRS = [ROOT / "docs", ROOT / "backend" / "flops_agent" / "docs"]
USERDOC_DIR = ROOT / "docs" / "userdoc"
LINK_RE = re.compile(r"\[(`[^`]+`|[^\]]+)\]\(([^)\s]+)\)")
PATHLIKE_RE = re.compile(r"[\w./-]+")
BUILD_ROUTE_RE = re.compile(r"/docs/build/([a-zA-Z0-9_-]+(?:/[a-zA-Z0-9_-]+)*)/?")
BUILD_ZONE_HOME = ("/docs/build", "/docs/build/")
USE_ZONE_HOME = ("/docs", "/docs/")
# 站点静态资源（构建产物，如 /docs-index.json、/docs-source/xxx.md）：不按仓库文件校验
SITE_ASSET_RE = re.compile(r"^/[^\s]*\.(?:json|txt|xml|svg|png|ico|webmanifest|md)$")
DOCS_MANIFEST = ROOT / "FlopsWeb" / "scripts" / "docs-sources.json"


def _build_zone_sources() -> dict[str, Path]:
    """发布清单里属于 build 区的 slug → 正文真源（跨仓来源靠清单解析）。"""
    if not DOCS_MANIFEST.exists():
        return {}
    try:
        entries = json.loads(DOCS_MANIFEST.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    out: dict[str, Path] = {}
    for e in entries if isinstance(entries, list) else []:
        if not isinstance(e, dict) or e.get("section") != "build":
            continue
        slug, src = e.get("slug"), e.get("source")
        if slug and src:
            out[slug] = (ROOT / src).resolve()
    return out


def _submodule_paths() -> list[Path]:
    gm = ROOT / ".gitmodules"
    if not gm.exists():
        return []
    # 暂存区快照会把子模块软链到真实检出；与引用目标一样 resolve，保持路径坐标一致。
    return [(ROOT / m.group(1).strip()).resolve() for m in re.finditer(r"^\s*path\s*=\s*(.+)$", gm.read_text(), re.M)]


def _in_submodule(path: Path, subs: list[Path]) -> bool:
    path = path.resolve()
    for s in subs:
        try:
            path.relative_to(s)
        except ValueError:
            continue
        return True
    return False


def check_revision(revision: str) -> int:
    try:
        commit = subprocess.check_output(
            ["git", "-C", str(ROOT), "rev-parse", "--verify", "--end-of-options", f"{revision}^{{commit}}"],
            text=True,
        ).strip()
        with tempfile.TemporaryDirectory(prefix="flops-docrefs-") as directory:
            snapshot = Path(directory) / "tree"
            snapshot.mkdir()
            archive = Path(directory) / "snapshot.tar"
            with archive.open("wb") as output:
                subprocess.run(["git", "-C", str(ROOT), "archive", "--format=tar", commit], stdout=output, check=True)
            subprocess.run(["tar", "-xf", str(archive), "-C", str(snapshot)], check=True)
            checker = snapshot / "scripts" / "check_doc_refs.py"
            if not checker.is_file():
                print(f"✗ 待推提交 {commit} 缺少 scripts/check_doc_refs.py", file=sys.stderr)
                return 1
            print(f"→ 文档引用校验（待推提交 {commit}）", flush=True)
            return subprocess.run([sys.executable, str(checker)], cwd=snapshot, check=False).returncode
    except (OSError, subprocess.CalledProcessError) as error:
        print(f"✗ 无法校验待推提交 {revision}: {error}", file=sys.stderr)
        return 1


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--fix", action="store_true", help="按片段重算 #L 行号并回写 md")
    ap.add_argument("--revision", help="只读校验指定提交快照，忽略工作树和暂存区改动")
    args = ap.parse_args()
    if args.revision:
        if args.fix:
            ap.error("--revision 不能与 --fix 同用")
        return check_revision(args.revision)
    subs = _submodule_paths()
    build_sources = _build_zone_sources()
    failures: list[str] = []
    checked = fixed = skipped = 0
    for d in SCAN_DIRS:
        for md in sorted(d.rglob("*.md")):
            lines = md.read_text(encoding="utf-8").splitlines(keepends=True)
            changed = False
            for i, line in enumerate(lines):
                def repl(m: "re.Match[str]") -> str:
                    nonlocal checked, fixed, skipped
                    text, target = m.group(1), m.group(2)
                    if target.startswith(("http://", "https://", "#", "mailto:")):
                        return m.group(0)
                    rel, _, frag = target.partition("#")
                    route = re.fullmatch(r"/docs/([a-z0-9]+(?:-[a-z0-9]+)*)/?", rel)
                    build_route = BUILD_ROUTE_RE.fullmatch(rel)
                    where = f"{md.relative_to(ROOT)}:{i + 1}"
                    if md.is_relative_to(USERDOC_DIR) and rel in BUILD_ZONE_HOME:
                        return m.group(0)  # 构建区首页由前端渲染，没有对应 md
                    if md.is_relative_to(USERDOC_DIR) and rel in USE_ZONE_HOME:
                        return m.group(0)  # 使用区首页由前端渲染（列出区内页面），没有对应 md
                    if SITE_ASSET_RE.match(rel):
                        return m.group(0)  # 站点静态资源（构建产物），不在这里校验
                    if md.is_relative_to(USERDOC_DIR) and build_route:
                        path = build_sources.get(build_route.group(1))
                        if path is None:
                            failures.append(f"{where} → 构建区没有这个 slug: {rel}")
                            return m.group(0)
                    elif md.is_relative_to(USERDOC_DIR) and route:
                        path = USERDOC_DIR / f"{route.group(1)}.md"
                    else:
                        path = (md.parent / rel).resolve()
                    if _in_submodule(path, subs):
                        skipped += 1
                        return m.group(0)
                    if not path.exists():
                        failures.append(f"{where} → 文件不存在: {rel}")
                        return m.group(0)
                    if not (text.startswith("`") and text.endswith("`")):
                        return m.group(0)
                    anchor = text[1:-1]
                    if PATHLIKE_RE.fullmatch(anchor) and Path(anchor.rstrip("/")).name == Path(rel.rstrip("/")).name:
                        return m.group(0)  # 链接文字就是路径：文件链接
                    if path.is_dir():
                        failures.append(f"{where} → 片段引用指向目录: {rel}")
                        return m.group(0)
                    src = path.read_text(encoding="utf-8", errors="replace")
                    n = src.count(anchor)
                    checked += 1
                    if n != 1:
                        failures.append(f"{where} → 片段在 {rel} 中出现 {n} 次（须恰好 1 次）: {anchor!r}")
                        return m.group(0)
                    real = src[: src.index(anchor)].count("\n") + 1
                    lm = re.fullmatch(r"L(\d+)", frag)
                    if lm and int(lm.group(1)) == real:
                        return m.group(0)
                    if args.fix:
                        fixed += 1
                        return f"[{text}]({rel}#L{real})"
                    failures.append(f"{where} → 行号漂了：{rel}#{frag or '(无)'} 应为 #L{real}（跑 --fix 自动改）")
                    return m.group(0)
                new = LINK_RE.sub(repl, line)
                if new != line:
                    lines[i] = new
                    changed = True
            if changed:
                md.write_text("".join(lines), encoding="utf-8")
    for f in failures:
        print("✗", f)
    if skipped:
        print(f"跳过 {skipped} 处子模块内引用（无法从父仓校验）")
    tail = f"，--fix 回写 {fixed} 处行号" if args.fix else ""
    print(f"{'✗' if failures else '✓'} 文档引用校验：{checked} 处片段引用，{len(failures)} 处失败{tail}")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
