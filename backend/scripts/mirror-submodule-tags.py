#!/usr/bin/env python3
"""Map submodule release tags to Flops master commits.

Main-repo tag layout:
  desktop/x.y.z          — FlopsDesktop app semver tags
  desktop/cli-x.y.z      — FlopsDesktop cli-* tags
  desktop/core-x.y.z     — FlopsDesktop core-* tags
  mobile/x.y.z           — FlopsMobile semver tags
"""
from __future__ import annotations

import argparse
import re
import subprocess
import sys
from pathlib import Path
from subprocess import CalledProcessError
from typing import cast

SEMVER = re.compile(r"^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$")


def run(
    args: list[str],
    cwd: str | None = None,
    *,
    check: bool = True,
    text: bool = True,
) -> subprocess.CompletedProcess[str]:
    # text 参数在本文件所有调用点都恒为 True(默认值)，运行时始终返回 str 流；
    # 但其静态类型是 bool 而非 Literal[True]，subprocess.run 的重载无法据此
    # 精确匹配到 CompletedProcess[str] 重载，故显式 cast 收窄。
    result = subprocess.run(
        args,
        cwd=cwd,
        check=check,
        capture_output=True,
        text=text,
    )
    return cast("subprocess.CompletedProcess[str]", result)


def git_first_line(args: list[str], cwd: str | None = None) -> str:
    r = run(args, cwd=cwd)
    return (r.stdout or "").strip().splitlines()[0] if (r.stdout or "").strip() else ""


def ls_tree_submodule(main_repo: str, commit: str, path: str) -> str | None:
    r = run(
        ["git", "ls-tree", commit, path],
        cwd=main_repo,
        check=False,
        text=True,
    )
    if r.returncode != 0 or not (r.stdout or "").strip():
        return None
    parts = r.stdout.strip().split()
    if len(parts) >= 3 and parts[1] == "commit":
        return parts[2]
    return None


def build_earliest_main_for_sub_sha(main_repo: str, path: str, branch: str) -> dict[str, str]:
    r = run(["git", "rev-list", "--reverse", branch], cwd=main_repo)
    lines = [ln.strip() for ln in (r.stdout or "").splitlines() if ln.strip()]
    out: dict[str, str] = {}
    for h in lines:
        s = ls_tree_submodule(main_repo, h, path)
        if s and s not in out:
            out[s] = h
    return out


def sub_tip_sha(sub_repo: str, branch: str = "main") -> str:
    for ref in (f"refs/remotes/origin/{branch}", branch, f"origin/{branch}", "HEAD"):
        try:
            sha = git_first_line(["git", "rev-parse", ref], cwd=sub_repo)
            if sha:
                return sha
        except (CalledProcessError, IndexError):
            continue
    raise SystemExit(f"Cannot resolve tip in {sub_repo}")


def is_ancestor(sub_repo: str, ancestor: str, desc: str) -> bool:
    r = run(
        ["git", "merge-base", "--is-ancestor", ancestor, desc],
        cwd=sub_repo,
        check=False,
    )
    return r.returncode == 0


def next_on_first_parent(sub_repo: str, start: str, tip: str) -> str | None:
    r = run(
        [
            "git",
            "rev-list",
            "--first-parent",
            "--reverse",
            f"{start}..{tip}",
        ],
        cwd=sub_repo,
        check=False,
    )
    lines = [ln.strip() for ln in (r.stdout or "").splitlines() if ln.strip()]
    return lines[0] if lines else None


def resolve_main_commit(
    tag_sha: str,
    earliest: dict[str, str],
    sub_repo: str,
    tip: str,
) -> tuple[str | None, str]:
    if tag_sha in earliest:
        return earliest[tag_sha], "exact"
    walk = next_on_first_parent(sub_repo, tag_sha, tip)
    steps = 0
    while walk and steps < 500:
        steps += 1
        if walk in earliest:
            return earliest[walk], f"via-sub-next(+{steps})"
        walk = next_on_first_parent(sub_repo, walk, tip)
    return None, "unresolved"


def list_semver_tags(sub_repo: str) -> list[str]:
    r = run(["git", "tag", "-l"], cwd=sub_repo)
    tags: list[str] = []
    for ln in (r.stdout or "").splitlines():
        t = ln.strip()
        if t and SEMVER.match(t):
            tags.append(t)
    return sorted(tags, key=lambda v: tuple(int(x) for x in v.split(".")))


PREFIX_SEMVER = re.compile(
    r"^(core|cli)-(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$"
)


def list_core_cli_tags(sub_repo: str) -> list[str]:
    tags: list[str] = []
    for pat in ("core-*", "cli-*"):
        r = run(["git", "tag", "-l", pat], cwd=sub_repo)
        for ln in (r.stdout or "").splitlines():
            t = ln.strip()
            if t and PREFIX_SEMVER.match(t):
                tags.append(t)

    def key(tag: str) -> tuple[str, int, int, int]:
        kind, ver = tag.split("-", 1)
        a, b, c = (int(x) for x in ver.split("."))
        return (kind, a, b, c)

    return sorted(set(tags), key=key)


def default_main_repo() -> str:
    here = Path(__file__).resolve()
    for root in (here.parent.parent, here.parent, Path("/home/ubuntu/flowseries/Flops")):
        if (root / "FlopsDesktop").is_dir():
            return str(root)
    return str(Path.cwd())


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--main", default=default_main_repo())
    ap.add_argument("--desktop-sub", default=None, help="Default: <main>/FlopsDesktop")
    ap.add_argument("--mobile-sub", default=None, help="Default: <main>/FlopsMobile")
    ap.add_argument("--branch", default="master", help="Main repo branch with submodules")
    ap.add_argument("--sub-branch", default="main", help="Submodule branch for first-parent walk")
    ap.add_argument("--apply", action="store_true", help="Create annotated tags and print push command")
    args = ap.parse_args()
    root = Path(args.main)
    if args.desktop_sub is None:
        args.desktop_sub = str(root / "FlopsDesktop")
    if args.mobile_sub is None:
        args.mobile_sub = str(root / "FlopsMobile")

    for sub_path, _label in (
        (args.desktop_sub, "FlopsDesktop"),
        (args.mobile_sub, "FlopsMobile"),
    ):
        try:
            # run() 已用 capture_output=True 吞掉 stderr，无需也不支持 stderr 参数；
            # 此前误传 stderr=DEVNULL 导致 TypeError 被下面的 bare except 静默吞掉，
            # git fetch 从未真正执行过 —— 现在这里的 fetch 会真的跑起来。
            run(["git", "fetch", "origin", args.sub_branch], cwd=sub_path, check=False)
        except Exception:
            pass

    desk_earliest = build_earliest_main_for_sub_sha(args.main, "FlopsDesktop", args.branch)
    mob_earliest = build_earliest_main_for_sub_sha(args.main, "FlopsMobile", args.branch)

    desk_tip = sub_tip_sha(args.desktop_sub, args.sub_branch)
    mob_tip = sub_tip_sha(args.mobile_sub, args.sub_branch)

    plans: list[tuple[str, str, str, str]] = []

    for ver in list_semver_tags(args.desktop_sub):
        tag_sha = git_first_line(["git", "rev-parse", ver + "^{}"], cwd=args.desktop_sub)
        if not is_ancestor(args.desktop_sub, tag_sha, desk_tip):
            print(f"# skip desktop {ver}: not ancestor of origin/{args.sub_branch}", file=sys.stderr)
            continue
        m, how = resolve_main_commit(tag_sha, desk_earliest, args.desktop_sub, desk_tip)
        plans.append((f"desktop/{ver}", tag_sha, m or "", how))

    for tname in list_core_cli_tags(args.desktop_sub):
        tag_sha = git_first_line(["git", "rev-parse", tname + "^{}"], cwd=args.desktop_sub)
        if not is_ancestor(args.desktop_sub, tag_sha, desk_tip):
            print(f"# skip {tname}: not ancestor of origin/{args.sub_branch}", file=sys.stderr)
            continue
        m, how = resolve_main_commit(tag_sha, desk_earliest, args.desktop_sub, desk_tip)
        plans.append((f"desktop/{tname}", tag_sha, m or "", how))

    for ver in list_semver_tags(args.mobile_sub):
        tag_sha = git_first_line(["git", "rev-parse", ver + "^{}"], cwd=args.mobile_sub)
        if not is_ancestor(args.mobile_sub, tag_sha, mob_tip):
            print(f"# skip mobile {ver}: not ancestor of origin/{args.sub_branch}", file=sys.stderr)
            continue
        m, how = resolve_main_commit(tag_sha, mob_earliest, args.mobile_sub, mob_tip)
        plans.append((f"mobile/{ver}", tag_sha, m or "", how))

    push_names: list[str] = []
    for name, sub_sha, main_sha, how in plans:
        if not main_sha:
            print(f"MISSING\t{name}\t sub={sub_sha[:8]}\t{how}")
            continue
        msg = f"Mirror {name} (submodule commit {sub_sha[:8]}…, {how})"
        print(f"OK\t{name}\t-> master {main_sha[:8]}\t{how}")
        if args.apply:
            run(
                ["git", "tag", "-f", "-a", name, main_sha, "-m", msg],
                cwd=args.main,
            )
            push_names.append(name)

    if args.apply and push_names:
        cmd = ["git", "-C", args.main, "push", "origin", "--force"] + sorted(push_names)
        print("\nRun:", " ".join(cmd), file=sys.stderr)


if __name__ == "__main__":
    main()
