"""GitHub 工具实现（少而精）：

- ``github_repo``：仓库读 + 建仓（列仓库 / 读仓库信息 / 读文件 / 列目录 / 列分支 / 搜代码 + create_repo）
- ``github_issue``：issue 读 + 写（list/get + create/comment/close/reopen）
- ``github_pr``：PR 读 + 写（list/get + create/comment/merge）
- ``github_ssh_key``：账号级 SSH 公钥管理（list + add/delete）——账号级资产，比仓库操作更敏感
- ``github_release``：Release 读 + 写（list/get + create/edit/delete/upload_asset）
- ``github_api``：通用 REST 透传（补充非替代；GET/HEAD 直放，写方法 confirm 门禁，锁 api.github.com）

写动作（create/comment/close/reopen/merge/create_repo/add/delete/edit/upload_asset）**硬门禁**：须显式
``confirm=true`` 才执行；否则回 needs_confirmation，引导 agent 先经 ask_user_question 取得
用户同意（见 meta 系统说明）。

token 由服务端 ``_u_github_*`` 适配器按 ``ToolContext.user_id`` 取，逐 handler 传入；
handler 不接触 user_id，严格 per-user 由适配器保证。
"""
from __future__ import annotations

import json
import logging
import re
from typing import Any, Dict, List, Optional, Tuple, cast

from agent.tool_system.output_truncate import truncate_tool_output

from .client import download_and_upload_release_asset, github_request
from .redact import RedactedToken, install_redaction_filter

logger = logging.getLogger("agent.tool_system.github")
install_redaction_filter()

_WRITE_ACTIONS = {"create", "comment", "close", "reopen", "merge"}

# PR files diff：每个文件的 patch 最多保留前 N 行（初步 review 够用，防上下文爆炸）
_PR_FILE_PATCH_MAX_LINES = 60


# ── 小工具 ──────────────────────────────────────────────────────────────
def _split_repo(repo: object) -> Optional[Tuple[str, str]]:
    s = str(repo or "").strip().strip("/")
    if "/" not in s:
        return None
    owner, _, name = s.partition("/")
    owner, name = owner.strip(), name.strip()
    if not owner or not name or "/" in name:
        return None
    return owner, name


def _err(msg: str) -> Dict[str, Any]:
    return {"success": False, "error": msg}


def _ok(data: Dict[str, Any]) -> Dict[str, Any]:
    out = {"success": True}
    out.update(data)
    return truncate_tool_output(out)


def _needs_confirmation(tool: str, action: str, target: str) -> Dict[str, Any]:
    return {
        "success": False,
        "review_status": "needs_confirmation",
        "requires_user_confirmation": True,
        "error": f"写操作 {tool}.{action} 需用户确认后才能执行。",
        "agent_hint": (
            f"这是对 GitHub 的写操作（{action} → {target}）。请先用 ask_user_question 向用户"
            "清楚说明将执行的动作（仓库、动作、目标），取得用户明确同意后，再以相同参数"
            "加上 confirm=true 重新调用本工具；用户未同意则不要执行。"
        ),
    }


def _from_resp(resp: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """github_request 失败 → 转成工具错误结果；成功返回 None。"""
    if not resp.get("ok"):
        return _err(resp.get("error") or "GitHub 请求失败")
    return None


# ── github_repo（只读）──────────────────────────────────────────────────
async def github_repo_handler(token: RedactedToken, args: Dict[str, Any]) -> Dict[str, Any]:
    action = str(args.get("action") or "").strip()
    if action == "list_repos":
        resp = await github_request(
            token, "GET", "/user/repos",
            params={"per_page": min(int(args.get("per_page") or 30), 100),
                    "sort": "updated", "affiliation": "owner,collaborator,organization_member"},
        )
        if (e := _from_resp(resp)):
            return e
        repo_list: List[Any] = resp.get("data") or []
        repos: List[Dict[str, Any]] = []
        for r in repo_list:
            if not isinstance(r, dict):
                continue
            r = cast(Dict[str, Any], r)
            repos.append({"full_name": r.get("full_name"), "private": r.get("private"),
                          "default_branch": r.get("default_branch"), "description": r.get("description")})
        return _ok({"repos": repos, "count": len(repos)})

    if action in ("get_repo", "get_file", "list_dir", "list_branches"):
        rp = _split_repo(args.get("repo"))
        if not rp:
            return _err("repo 需为 'owner/name' 形式")
        owner, name = rp
        if action == "get_repo":
            resp = await github_request(token, "GET", f"/repos/{owner}/{name}")
            if (e := _from_resp(resp)):
                return e
            d: Dict[str, Any] = resp.get("data") or {}
            return _ok({"repo": {k: d.get(k) for k in
                        ("full_name", "description", "default_branch", "private",
                         "open_issues_count", "stargazers_count", "language", "html_url")}})
        if action == "list_branches":
            resp = await github_request(token, "GET", f"/repos/{owner}/{name}/branches",
                                        params={"per_page": 100})
            if (e := _from_resp(resp)):
                return e
            branch_list: List[Any] = resp.get("data") or []
            branches = [cast(Dict[str, Any], b).get("name") for b in branch_list if isinstance(b, dict)]
            return _ok({"branches": branches, "count": len(branches)})
        # get_file / list_dir 共用 contents API
        path = str(args.get("path") or "").strip().lstrip("/")
        params: Dict[str, str] = {}
        if args.get("ref"):
            params["ref"] = str(args.get("ref")).strip()
        resp = await github_request(token, "GET", f"/repos/{owner}/{name}/contents/{path}", params=params)
        if (e := _from_resp(resp)):
            return e
        raw_d: Any = resp.get("data")
        if action == "list_dir":
            if not isinstance(raw_d, list):
                return _err("该路径不是目录（改用 get_file）")
            dir_list = cast(List[Any], raw_d)
            entries = [{"name": cast(Dict[str, Any], x).get("name"),
                        "type": cast(Dict[str, Any], x).get("type"),
                        "path": cast(Dict[str, Any], x).get("path")}
                       for x in dir_list if isinstance(x, dict)]
            return _ok({"path": path or "/", "entries": entries, "count": len(entries)})
        # get_file
        if isinstance(raw_d, list):
            return _err("该路径是目录（改用 list_dir）")
        if not isinstance(raw_d, dict):
            return _err("读取文件失败")
        d = cast(Dict[str, Any], raw_d)
        import base64 as _b64
        content = ""
        raw_content = d.get("content")
        if d.get("encoding") == "base64" and raw_content:
            try:
                content = _b64.b64decode(raw_content).decode("utf-8", errors="replace")
            except Exception:
                content = "(二进制文件，无法以文本展示)"
        return _ok({"path": d.get("path"), "size": d.get("size"), "sha": d.get("sha"),
                    "content": content})

    if action == "search_code":
        q = str(args.get("query") or "").strip()
        if not q:
            return _err("search_code 需要 query")
        resp = await github_request(token, "GET", "/search/code",
                                    params={"q": q, "per_page": min(int(args.get("per_page") or 20), 50)})
        if (e := _from_resp(resp)):
            return e
        d: Dict[str, Any] = resp.get("data") or {}
        item_list: List[Any] = d.get("items") or []
        hits: List[Dict[str, Any]] = []
        for it in item_list:
            if not isinstance(it, dict):
                continue
            it = cast(Dict[str, Any], it)
            repo_info: Dict[str, Any] = it.get("repository") or {}
            hits.append({"repo": repo_info.get("full_name"),
                        "path": it.get("path"), "html_url": it.get("html_url")})
        return _ok({"total_count": d.get("total_count"), "results": hits})

    # ── 写动作：建仓（confirm 硬门禁）──
    if action == "create_repo":
        repo_name = str(args.get("name") or "").strip()
        org = str(args.get("org") or "").strip()
        private = bool(args.get("private", True))  # 默认私有，避免误建公开仓
        if args.get("confirm") is not True:
            tgt = f"{org + '/' if org else '个人账号 / '}{repo_name or '(未命名)'}（{'私有' if private else '公开'}）"
            return _needs_confirmation("github_repo", "create_repo", tgt)
        if not repo_name:
            return _err("create_repo 需要 name")
        body = {"name": repo_name, "private": private, "description": str(args.get("description") or "")}
        path = f"/orgs/{org}/repos" if org else "/user/repos"
        resp = await github_request(token, "POST", path, json_body=body)
        if (e := _from_resp(resp)):
            return e
        d: Dict[str, Any] = resp.get("data") or {}
        return _ok({
            "created": True,
            "full_name": d.get("full_name"),
            "private": d.get("private"),
            "html_url": d.get("html_url"),
            "ssh_url": d.get("ssh_url"),
            "clone_url": d.get("clone_url"),
            "default_branch": d.get("default_branch"),
        })

    # ── 写动作：删分支（confirm 硬门禁；拒删默认分支）──
    if action == "delete_branch":
        rp = _split_repo(args.get("repo"))
        if not rp:
            return _err("repo 需为 'owner/name' 形式")
        owner, name = rp
        branch = str(args.get("branch") or "").strip().lstrip("/")
        if not branch:
            return _err("delete_branch 需要 branch")
        if args.get("confirm") is not True:
            return _needs_confirmation("github_repo", "delete_branch", f"{owner}/{name} 分支 {branch}")
        # 先查默认分支，拒绝删除（不可逆的破坏面更大）
        info = await github_request(token, "GET", f"/repos/{owner}/{name}")
        if (e := _from_resp(info)):
            return e
        info_data: Dict[str, Any] = info.get("data") or {}
        default_branch = info_data.get("default_branch")
        if branch == default_branch:
            return _err(f"拒绝删除默认分支 {branch}（这是仓库默认分支，删除会破坏仓库）")
        resp = await github_request(token, "DELETE", f"/repos/{owner}/{name}/git/refs/heads/{branch}")
        if (e := _from_resp(resp)):
            return e
        return _ok({"deleted_branch": branch, "repo": f"{owner}/{name}"})

    return _err(f"github_repo 未知 action: {action}")


# ── github_issue（读 + 写）──────────────────────────────────────────────
async def github_issue_handler(token: RedactedToken, args: Dict[str, Any]) -> Dict[str, Any]:
    action = str(args.get("action") or "").strip()
    rp = _split_repo(args.get("repo"))
    if not rp:
        return _err("repo 需为 'owner/name' 形式")
    owner, name = rp

    if action == "list":
        resp = await github_request(token, "GET", f"/repos/{owner}/{name}/issues",
                                    params={"state": str(args.get("state") or "open"),
                                            "per_page": min(int(args.get("per_page") or 30), 100)})
        if (e := _from_resp(resp)):
            return e
        issue_list: List[Any] = resp.get("data") or []
        issues: List[Dict[str, Any]] = []
        for i in issue_list:
            if not isinstance(i, dict):
                continue
            i = cast(Dict[str, Any], i)
            issues.append({"number": i.get("number"), "title": i.get("title"), "state": i.get("state"),
                           "is_pull_request": bool(i.get("pull_request"))})
        return _ok({"issues": issues, "count": len(issues)})

    if action == "get":
        num = args.get("number")
        if num is None:
            return _err("get 需要 number")
        resp = await github_request(token, "GET", f"/repos/{owner}/{name}/issues/{int(num)}")
        if (e := _from_resp(resp)):
            return e
        d: Dict[str, Any] = resp.get("data") or {}
        return _ok({"issue": {k: d.get(k) for k in ("number", "title", "state", "body", "html_url")}})

    # ── 写动作：confirm 硬门禁 ──
    if action in _WRITE_ACTIONS:
        if args.get("confirm") is not True:
            tgt = f"{owner}/{name}#{args.get('number') or '(new)'}"
            return _needs_confirmation("github_issue", action, tgt)
        if action == "create":
            title = str(args.get("title") or "").strip()
            if not title:
                return _err("create 需要 title")
            resp = await github_request(token, "POST", f"/repos/{owner}/{name}/issues",
                                        json_body={"title": title, "body": str(args.get("body") or "")})
            if (e := _from_resp(resp)):
                return e
            d: Dict[str, Any] = resp.get("data") or {}
            return _ok({"created": True, "number": d.get("number"), "html_url": d.get("html_url")})
        num = args.get("number")
        if num is None:
            return _err(f"{action} 需要 number")
        num = int(num)
        if action == "comment":
            body = str(args.get("comment") or args.get("body") or "").strip()
            if not body:
                return _err("comment 需要 comment 内容")
            resp = await github_request(token, "POST", f"/repos/{owner}/{name}/issues/{num}/comments",
                                        json_body={"body": body})
            if (e := _from_resp(resp)):
                return e
            comment_data: Dict[str, Any] = resp.get("data") or {}
            return _ok({"commented": True, "html_url": comment_data.get("html_url")})
        if action in ("close", "reopen"):
            state = "closed" if action == "close" else "open"
            resp = await github_request(token, "PATCH", f"/repos/{owner}/{name}/issues/{num}",
                                        json_body={"state": state})
            if (e := _from_resp(resp)):
                return e
            return _ok({"number": num, "state": state})

    return _err(f"github_issue 未知 action: {action}")


# ── github_pr（读 + 写）─────────────────────────────────────────────────
async def github_pr_handler(token: RedactedToken, args: Dict[str, Any]) -> Dict[str, Any]:
    action = str(args.get("action") or "").strip()
    rp = _split_repo(args.get("repo"))
    if not rp:
        return _err("repo 需为 'owner/name' 形式")
    owner, name = rp

    if action == "list":
        resp = await github_request(token, "GET", f"/repos/{owner}/{name}/pulls",
                                    params={"state": str(args.get("state") or "open"),
                                            "per_page": min(int(args.get("per_page") or 30), 100)})
        if (e := _from_resp(resp)):
            return e
        pr_list: List[Any] = resp.get("data") or []
        prs: List[Dict[str, Any]] = []
        for p in pr_list:
            if not isinstance(p, dict):
                continue
            p = cast(Dict[str, Any], p)
            head_info: Dict[str, Any] = p.get("head") or {}
            base_info: Dict[str, Any] = p.get("base") or {}
            prs.append({"number": p.get("number"), "title": p.get("title"), "state": p.get("state"),
                       "head": head_info.get("ref"), "base": base_info.get("ref")})
        return _ok({"pulls": prs, "count": len(prs)})

    if action == "get":
        num = args.get("number")
        if num is None:
            return _err("get 需要 number")
        resp = await github_request(token, "GET", f"/repos/{owner}/{name}/pulls/{int(num)}")
        if (e := _from_resp(resp)):
            return e
        d: Dict[str, Any] = resp.get("data") or {}
        d_head: Dict[str, Any] = d.get("head") or {}
        d_base: Dict[str, Any] = d.get("base") or {}
        return _ok({"pull": {"number": d.get("number"), "title": d.get("title"), "state": d.get("state"),
                             "body": d.get("body"), "head": d_head.get("ref"),
                             "base": d_base.get("ref"), "merged": d.get("merged"),
                             "mergeable": d.get("mergeable"), "mergeable_state": d.get("mergeable_state"),
                             "draft": d.get("draft"), "html_url": d.get("html_url")}})

    if action == "files":
        num = args.get("number")
        if num is None:
            return _err("files 需要 number")
        resp = await github_request(token, "GET", f"/repos/{owner}/{name}/pulls/{int(num)}/files",
                                    params={"per_page": min(int(args.get("per_page") or 100), 100)})
        if (e := _from_resp(resp)):
            return e
        files: List[Dict[str, Any]] = []
        file_list: List[Any] = resp.get("data") or []
        for f in file_list:
            if not isinstance(f, dict):
                continue
            f = cast(Dict[str, Any], f)
            patch = f.get("patch") or ""
            if patch:
                lines = patch.split("\n")
                if len(lines) > _PR_FILE_PATCH_MAX_LINES:
                    patch = "\n".join(lines[:_PR_FILE_PATCH_MAX_LINES]) + f"\n… (patch 截断，共 {len(lines)} 行)"
            files.append({"filename": f.get("filename"), "status": f.get("status"),
                          "additions": f.get("additions"), "deletions": f.get("deletions"),
                          "patch": patch})
        return _ok({"files": files, "count": len(files)})

    if action == "checks":
        num = args.get("number")
        if num is None:
            return _err("checks 需要 number")
        pr = await github_request(token, "GET", f"/repos/{owner}/{name}/pulls/{int(num)}")
        if (e := _from_resp(pr)):
            return e
        pr_data: Dict[str, Any] = pr.get("data") or {}
        pr_head: Dict[str, Any] = pr_data.get("head") or {}
        sha = pr_head.get("sha")
        if not sha:
            return _err("无法解析 PR head SHA")
        resp = await github_request(token, "GET", f"/repos/{owner}/{name}/commits/{sha}/check-runs",
                                    params={"per_page": 100})
        if (e := _from_resp(resp)):
            return e
        d: Dict[str, Any] = resp.get("data") or {}
        check_run_list: List[Any] = d.get("check_runs") or []
        runs: List[Dict[str, Any]] = []
        for r in check_run_list:
            if not isinstance(r, dict):
                continue
            r = cast(Dict[str, Any], r)
            runs.append({"name": r.get("name"), "status": r.get("status"), "conclusion": r.get("conclusion"),
                        "details_url": r.get("details_url")})
        # 另查该 SHA 的 workflow runs：拿 run_id + waiting/action_required 状态，
        # 供「checks 看到 waiting → approve_workflow_run 用该 run_id」一跳完成（best-effort）。
        wf = await github_request(token, "GET", f"/repos/{owner}/{name}/actions/runs",
                                  params={"head_sha": sha, "per_page": 50})
        workflow_runs: List[Dict[str, Any]] = []
        if wf.get("ok"):
            wf_data: Dict[str, Any] = wf.get("data") or {}
            workflow_run_list: List[Any] = wf_data.get("workflow_runs") or []
            for r in workflow_run_list:
                if not isinstance(r, dict):
                    continue
                r = cast(Dict[str, Any], r)
                workflow_runs.append({"run_id": r.get("id"), "name": r.get("name"),
                                      "status": r.get("status"), "conclusion": r.get("conclusion"),
                                      "event": r.get("event"), "html_url": r.get("html_url")})
        return _ok({"sha": sha, "total_count": d.get("total_count"),
                    "check_runs": runs, "workflow_runs": workflow_runs})

    # ── 写动作：放行首贡献者的待批 workflow（confirm 硬门禁）──
    if action == "approve_workflow_run":
        run_id = args.get("run_id")
        if run_id is None:
            return _err("approve_workflow_run 需要 run_id（可先用 action=checks 拿到 waiting 的 workflow run id）")
        if args.get("confirm") is not True:
            return _needs_confirmation("github_pr", "approve_workflow_run", f"{owner}/{name} workflow run {run_id}")
        resp = await github_request(token, "POST", f"/repos/{owner}/{name}/actions/runs/{int(run_id)}/approve")
        if (e := _from_resp(resp)):
            return e
        return _ok({"approved": True, "run_id": int(run_id)})

    if action in _WRITE_ACTIONS:
        if args.get("confirm") is not True:
            tgt = f"{owner}/{name}#{args.get('number') or '(new)'}"
            return _needs_confirmation("github_pr", action, tgt)
        if action == "create":
            title = str(args.get("title") or "").strip()
            head = str(args.get("head") or "").strip()
            base = str(args.get("base") or "").strip()
            if not (title and head and base):
                return _err("create 需要 title / head / base")
            resp = await github_request(token, "POST", f"/repos/{owner}/{name}/pulls",
                                        json_body={"title": title, "head": head, "base": base,
                                                   "body": str(args.get("body") or "")})
            if (e := _from_resp(resp)):
                return e
            d: Dict[str, Any] = resp.get("data") or {}
            return _ok({"created": True, "number": d.get("number"), "html_url": d.get("html_url")})
        num = args.get("number")
        if num is None:
            return _err(f"{action} 需要 number")
        num = int(num)
        if action == "comment":
            body = str(args.get("comment") or args.get("body") or "").strip()
            if not body:
                return _err("comment 需要 comment 内容")
            # PR 评论走 issues comments 端点（PR 即 issue）
            resp = await github_request(token, "POST", f"/repos/{owner}/{name}/issues/{num}/comments",
                                        json_body={"body": body})
            if (e := _from_resp(resp)):
                return e
            comment_data: Dict[str, Any] = resp.get("data") or {}
            return _ok({"commented": True, "html_url": comment_data.get("html_url")})
        if action == "merge":
            method = str(args.get("merge_method") or "merge").strip()
            if method not in ("merge", "squash", "rebase"):
                method = "merge"
            resp = await github_request(token, "PUT", f"/repos/{owner}/{name}/pulls/{num}/merge",
                                        json_body={"merge_method": method})
            if (e := _from_resp(resp)):
                return e
            d: Dict[str, Any] = resp.get("data") or {}
            return _ok({"merged": bool(d.get("merged")), "message": d.get("message"), "sha": d.get("sha")})
        if action in ("close", "reopen"):
            state = "closed" if action == "close" else "open"
            resp = await github_request(token, "PATCH", f"/repos/{owner}/{name}/pulls/{num}",
                                        json_body={"state": state})
            if (e := _from_resp(resp)):
                return e
            d: Dict[str, Any] = resp.get("data") or {}
            return _ok({"number": num, "state": d.get("state") or state, "html_url": d.get("html_url")})

    return _err(f"github_pr 未知 action: {action}")


# ── github_ssh_key（账号级 SSH 公钥；list 读 + add/delete 写）──────────────
async def github_ssh_key_handler(token: RedactedToken, args: Dict[str, Any]) -> Dict[str, Any]:
    action = str(args.get("action") or "").strip()

    if action == "list":
        resp = await github_request(token, "GET", "/user/keys", params={"per_page": 100})
        if (e := _from_resp(resp)):
            return e
        key_list: List[Any] = resp.get("data") or []
        keys: List[Dict[str, Any]] = []
        for k in key_list:
            if not isinstance(k, dict):
                continue
            k = cast(Dict[str, Any], k)
            keys.append({"id": k.get("id"), "title": k.get("title"), "key": k.get("key")})
        return _ok({"keys": keys, "count": len(keys)})

    # ── 写动作：confirm 硬门禁（delete 尤其不可逆）──
    if action in ("add", "delete"):
        if args.get("confirm") is not True:
            tgt = (
                f"添加公钥「{args.get('title') or '(无标题)'}」"
                if action == "add"
                else f"删除公钥 id={args.get('id')}（不可逆）"
            )
            return _needs_confirmation("github_ssh_key", action, tgt)
        if action == "add":
            title = str(args.get("title") or "").strip()
            key = str(args.get("key") or "").strip()
            if not (title and key):
                return _err("add 需要 title 和 key（SSH 公钥内容，形如 'ssh-ed25519 AAAA...'）")
            resp = await github_request(token, "POST", "/user/keys", json_body={"title": title, "key": key})
            if (e := _from_resp(resp)):
                return e
            d: Dict[str, Any] = resp.get("data") or {}
            return _ok({"added": True, "id": d.get("id"), "title": d.get("title")})
        # delete
        kid = args.get("id")
        if kid is None:
            return _err("delete 需要 id（可先用 action=list 查 id）")
        resp = await github_request(token, "DELETE", f"/user/keys/{int(kid)}")
        if (e := _from_resp(resp)):
            return e
        return _ok({"deleted": True, "id": int(kid)})

    return _err(f"github_ssh_key 未知 action: {action}")


# ── github_release（Release 读 + 写）────────────────────────────────────
_RELEASE_WRITE = {"create", "edit", "delete", "upload_asset"}


async def github_release_handler(token: RedactedToken, args: Dict[str, Any]) -> Dict[str, Any]:
    action = str(args.get("action") or "").strip()
    rp = _split_repo(args.get("repo"))
    if not rp:
        return _err("repo 需为 'owner/name' 形式")
    owner, name = rp

    if action == "list":
        resp = await github_request(token, "GET", f"/repos/{owner}/{name}/releases",
                                    params={"per_page": min(int(args.get("per_page") or 30), 100)})
        if (e := _from_resp(resp)):
            return e
        release_list: List[Any] = resp.get("data") or []
        rels: List[Dict[str, Any]] = []
        for x in release_list:
            if not isinstance(x, dict):
                continue
            x = cast(Dict[str, Any], x)
            rels.append({"id": x.get("id"), "tag_name": x.get("tag_name"), "name": x.get("name"),
                        "draft": x.get("draft"), "prerelease": x.get("prerelease"), "html_url": x.get("html_url")})
        return _ok({"releases": rels, "count": len(rels)})

    if action == "get":
        rid = args.get("id")
        if rid is None:
            return _err("get 需要 id")
        resp = await github_request(token, "GET", f"/repos/{owner}/{name}/releases/{int(rid)}")
        if (e := _from_resp(resp)):
            return e
        d: Dict[str, Any] = resp.get("data") or {}
        asset_list: List[Any] = d.get("assets") or []
        assets: List[Dict[str, Any]] = []
        for a in asset_list:
            if not isinstance(a, dict):
                continue
            a = cast(Dict[str, Any], a)
            assets.append({"id": a.get("id"), "name": a.get("name"), "size": a.get("size"),
                           "download_count": a.get("download_count"),
                           "browser_download_url": a.get("browser_download_url")})
        return _ok({
            "release": {k: d.get(k) for k in
                        ("id", "tag_name", "name", "body", "draft", "prerelease",
                         "target_commitish", "html_url")},
            "assets": assets,
        })

    # ── 写动作：confirm 硬门禁 ──
    if action in _RELEASE_WRITE:
        if args.get("confirm") is not True:
            ref = args.get("tag_name") or (f"id {args.get('id')}" if args.get("id") is not None else "(new)")
            extra = f" 上传附件 {args.get('filename')}" if action == "upload_asset" else ""
            return _needs_confirmation("github_release", action, f"{owner}/{name} release {ref}{extra}")

        if action == "create":
            tag = str(args.get("tag_name") or "").strip()
            if not tag:
                return _err("create 需要 tag_name")
            body_json: Dict[str, Any] = {"tag_name": tag}
            for k in ("target_commitish", "name", "body"):
                v = args.get(k)
                if v is not None and str(v).strip() != "":
                    body_json[k] = v
            for k in ("draft", "prerelease"):
                if k in args and args[k] is not None:
                    body_json[k] = bool(args[k])
            resp = await github_request(token, "POST", f"/repos/{owner}/{name}/releases", json_body=body_json)
            if (e := _from_resp(resp)):
                return e
            d: Dict[str, Any] = resp.get("data") or {}
            return _ok({"created": True, "id": d.get("id"), "tag_name": d.get("tag_name"),
                        "draft": d.get("draft"), "prerelease": d.get("prerelease"),
                        "html_url": d.get("html_url"), "upload_url": d.get("upload_url")})

        # edit / delete / upload_asset 均需 release id
        rid = args.get("id")
        if rid is None:
            return _err(f"{action} 需要 id（可先用 action=list 查 id）")
        rid = int(rid)

        if action == "edit":
            patch: Dict[str, Any] = {}
            for k in ("name", "body"):
                if k in args and args[k] is not None:
                    patch[k] = args[k]
            for k in ("draft", "prerelease"):
                if k in args and args[k] is not None:
                    patch[k] = bool(args[k])
            if not patch:
                return _err("edit 需要至少一个可改字段（name / body / draft / prerelease）")
            resp = await github_request(token, "PATCH", f"/repos/{owner}/{name}/releases/{rid}", json_body=patch)
            if (e := _from_resp(resp)):
                return e
            d: Dict[str, Any] = resp.get("data") or {}
            return _ok({"edited": True, "id": d.get("id"), "tag_name": d.get("tag_name"),
                        "html_url": d.get("html_url")})

        if action == "delete":
            resp = await github_request(token, "DELETE", f"/repos/{owner}/{name}/releases/{rid}")
            if (e := _from_resp(resp)):
                return e
            return _ok({"deleted": True, "id": rid})

        if action == "upload_asset":
            src = str(args.get("source_url") or "").strip()
            fname = str(args.get("filename") or "").strip()
            if not (src and fname):
                return _err("upload_asset 需要 source_url（公网 https 直链）和 filename")
            rel = await github_request(token, "GET", f"/repos/{owner}/{name}/releases/{rid}")
            if (e := _from_resp(rel)):
                return e
            rel_data: Dict[str, Any] = rel.get("data") or {}
            upload_url: Optional[str] = rel_data.get("upload_url")
            if not upload_url:
                return _err("无法获取该 release 的 upload_url")
            up = await download_and_upload_release_asset(
                token, upload_url, source_url=src, filename=fname, content_type=args.get("content_type")
            )
            if not up.get("ok"):
                return _err(up.get("error") or "上传失败")
            d: Dict[str, Any] = up.get("data") or {}
            return _ok({"uploaded": True, "asset_id": d.get("id"), "name": d.get("name"),
                        "size": d.get("size"), "browser_download_url": d.get("browser_download_url")})

    return _err(f"github_release 未知 action: {action}")


# ── LiteLLM 工具 schema ─────────────────────────────────────────────────
TOOL_GITHUB_REPO = {
    "type": "function",
    "function": {
        "name": "github_repo",
        "description": (
            "GitHub 仓库工具：list_repos/get_repo/get_file/list_dir/list_branches/search_code 为只读；"
            "create_repo（新建仓库）/delete_branch（删分支）为写操作，**必须先经用户确认**（先用 "
            "ask_user_question 说明动作取得同意，再带 confirm=true 调用）。除建仓外的仓库参数用 'owner/name' 形式。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "action": {"type": "string",
                           "enum": ["list_repos", "get_repo", "get_file", "list_dir",
                                    "list_branches", "search_code", "create_repo", "delete_branch"]},
                "repo": {"type": "string", "description": "'owner/name'（get_repo/get_file/list_dir/list_branches/delete_branch 必填）"},
                "path": {"type": "string", "description": "文件或目录路径（get_file/list_dir 用）"},
                "ref": {"type": "string", "description": "分支名或 commit SHA（可选，默认默认分支）"},
                "query": {"type": "string", "description": "search_code 的查询串（可含 repo: 限定符）"},
                "per_page": {"type": "integer", "description": "分页大小（可选）"},
                "name": {"type": "string", "description": "create_repo：新仓库名（不含 owner）"},
                "org": {"type": "string", "description": "create_repo：建到该组织下（如 Kiri-Innovation）；不传则建到个人账号"},
                "private": {"type": "boolean", "description": "create_repo：是否私有，默认 true（私有）"},
                "description": {"type": "string", "description": "create_repo：仓库描述（可选）"},
                "branch": {"type": "string", "description": "delete_branch：要删的分支名（拒绝删除默认分支）；合并后清理用"},
                "confirm": {"type": "boolean",
                            "description": "写操作（create_repo / delete_branch）确认位。用户明确同意后才传 true；缺省视为未确认。"},
            },
            "required": ["action"],
        },
    },
}

TOOL_GITHUB_SSH_KEY = {
    "type": "function",
    "function": {
        "name": "github_ssh_key",
        "description": (
            "管理你 GitHub 账号级 SSH 公钥：list 为只读；add/delete 为写操作，**必须先经用户确认**"
            "（先用 ask_user_question 说明动作取得同意，再带 confirm=true 调用）。"
            "这是账号级资产（影响该账号所有仓库的 SSH 访问）；delete 不可逆，尤其要确认。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["list", "add", "delete"]},
                "title": {"type": "string", "description": "add：公钥标题（便于识别，如设备名）"},
                "key": {"type": "string", "description": "add：SSH 公钥内容（形如 'ssh-ed25519 AAAA...'，公钥非私钥）"},
                "id": {"type": "integer", "description": "delete：公钥 id（可先 action=list 查）"},
                "confirm": {"type": "boolean",
                            "description": "写操作（add/delete）确认位。用户明确同意后才传 true；缺省视为未确认。"},
            },
            "required": ["action"],
        },
    },
}

TOOL_GITHUB_ISSUE = {
    "type": "function",
    "function": {
        "name": "github_issue",
        "description": (
            "GitHub issue 工具：list/get 为只读；create/comment/close/reopen 为写操作，"
            "**必须先经用户确认**（先用 ask_user_question 说明动作取得同意，再带 confirm=true 调用）。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "action": {"type": "string",
                           "enum": ["list", "get", "create", "comment", "close", "reopen"]},
                "repo": {"type": "string", "description": "'owner/name'（必填）"},
                "number": {"type": "integer", "description": "issue 编号（get/comment/close/reopen 用）"},
                "title": {"type": "string", "description": "create 用"},
                "body": {"type": "string", "description": "issue 正文（create 用）"},
                "comment": {"type": "string", "description": "评论内容（comment 用）"},
                "state": {"type": "string", "enum": ["open", "closed", "all"], "description": "list 过滤（可选）"},
                "per_page": {"type": "integer"},
                "confirm": {"type": "boolean",
                            "description": "写操作确认位。用户明确同意后才传 true；缺省视为未确认。"},
            },
            "required": ["action", "repo"],
        },
    },
}

TOOL_GITHUB_PR = {
    "type": "function",
    "function": {
        "name": "github_pr",
        "description": (
            "GitHub Pull Request 工具：list/get/files/checks 为只读；"
            "create/comment/merge/close/reopen/approve_workflow_run 为写操作，"
            "**必须先经用户确认**（先用 ask_user_question 说明动作取得同意，再带 confirm=true 调用）。"
            "files 看改动 diff（初步 review 外部 PR）；checks 看 CI 状态、失败链接与 workflow run id；"
            "approve_workflow_run 放行首贡献者待批的 workflow；merge 尤其危险，务必确认。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "action": {"type": "string",
                           "enum": ["list", "get", "files", "checks",
                                    "create", "comment", "merge", "close", "reopen",
                                    "approve_workflow_run"]},
                "repo": {"type": "string", "description": "'owner/name'（必填）"},
                "number": {"type": "integer", "description": "PR 编号（get/files/checks/comment/merge/close/reopen 用）"},
                "run_id": {"type": "integer", "description": "approve_workflow_run：workflow run id（用 action=checks 的 workflow_runs 取）"},
                "title": {"type": "string", "description": "create 用"},
                "body": {"type": "string", "description": "PR 正文（create 用）"},
                "head": {"type": "string", "description": "create：来源分支"},
                "base": {"type": "string", "description": "create：目标分支"},
                "comment": {"type": "string", "description": "评论内容（comment 用；如礼貌关闭外部 PR 的说明）"},
                "merge_method": {"type": "string", "enum": ["merge", "squash", "rebase"],
                                 "description": "merge 方式（可选，默认 merge）"},
                "state": {"type": "string", "enum": ["open", "closed", "all"]},
                "per_page": {"type": "integer"},
                "confirm": {"type": "boolean",
                            "description": "写操作（create/comment/merge/close/reopen）确认位。用户明确同意后才传 true；缺省视为未确认。"},
            },
            "required": ["action", "repo"],
        },
    },
}


TOOL_GITHUB_RELEASE = {
    "type": "function",
    "function": {
        "name": "github_release",
        "description": (
            "GitHub Release 工具：list/get 为只读；create/edit/delete/upload_asset 为写操作，"
            "**必须先经用户确认**（先用 ask_user_question 说明动作取得同意，再带 confirm=true 调用）。"
            "delete 不可逆；upload_asset 从公网 https 直链（如 COS *.myqcloud.com）拉文件挂到 release。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "action": {"type": "string",
                           "enum": ["list", "get", "create", "edit", "delete", "upload_asset"]},
                "repo": {"type": "string", "description": "'owner/name'（必填）"},
                "id": {"type": "integer", "description": "release id（get/edit/delete/upload_asset 用；list 可查）"},
                "tag_name": {"type": "string", "description": "create：发布的 tag（必填）"},
                "target_commitish": {"type": "string", "description": "create：tag 指向的分支或 commit（可选，默认默认分支）"},
                "name": {"type": "string", "description": "release 标题（create/edit）"},
                "body": {"type": "string", "description": "release 说明正文（create/edit）"},
                "draft": {"type": "boolean", "description": "是否草稿（create/edit）"},
                "prerelease": {"type": "boolean", "description": "是否预发布（create/edit）"},
                "source_url": {"type": "string", "description": "upload_asset：公网可访问的 https 直链（如 COS）"},
                "filename": {"type": "string", "description": "upload_asset：挂到 release 上的文件名"},
                "content_type": {"type": "string", "description": "upload_asset：MIME 类型（可选，默认按源响应或 octet-stream）"},
                "per_page": {"type": "integer"},
                "confirm": {"type": "boolean",
                            "description": "写操作确认位。用户明确同意后才传 true；缺省视为未确认。"},
            },
            "required": ["action", "repo"],
        },
    },
}


# ── github_api（通用透传：补充精选工具，兜底长尾端点）─────────────────────
_API_METHODS = {"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE"}
_API_READ_METHODS = {"GET", "HEAD"}

# 极小硬黑名单（即便 confirm 也拒）：删整仓 / 删组织成员 / /user 破坏性操作。
# 这些破坏面过大或属账号级，不该走一行通用透传；要做请用对应精选工具或另行评估。
_API_BLOCKLIST = [
    (r"^/repos/[^/]+/[^/]+/?$", {"DELETE"}, "删除整个仓库"),
    (r"^/orgs/[^/]+/(members|memberships)/[^/]+/?$", {"DELETE"}, "移除组织成员"),
    (r"^/user(/|$)", {"DELETE"}, "/user 账号级破坏性操作"),
]


def _api_blocked(method: str, path: str) -> Optional[str]:
    for pat, methods, reason in _API_BLOCKLIST:
        if method in methods and re.match(pat, path):
            return reason
    return None


async def github_api_handler(token: RedactedToken, args: Dict[str, Any]) -> Dict[str, Any]:
    """通用 GitHub REST 透传。GET/HEAD 直放；写方法走 confirm 门禁；锁 api.github.com。"""
    method = str(args.get("method") or "GET").strip().upper()
    if method not in _API_METHODS:
        return _err(f"method 必须是 {sorted(_API_METHODS)} 之一")

    path = str(args.get("path") or "").strip()
    # 锁定 host：只接受以 / 开头的 api.github.com 相对路径，拒绝 scheme/host 与路径穿越
    if not path.startswith("/") or path.startswith("//"):
        return _err("path 必须是以 / 开头的 api.github.com 相对路径（不接受完整 URL / //）")
    if "://" in path or ".." in path:
        return _err("path 不得包含 scheme（http(s)://）或 .. 路径穿越")
    if any(ord(c) < 0x20 for c in path):
        return _err("path 含非法控制字符")

    query = args.get("query") if isinstance(args.get("query"), dict) else None
    body = args.get("body") if isinstance(args.get("body"), dict) else None

    # 硬黑名单（早于 confirm、早于任何网络调用）
    blocked = _api_blocked(method, path.split("?", 1)[0])
    if blocked:
        return _err(f"拒绝该操作（{blocked}）：破坏面过大，请用对应精选工具或另行评估，不走通用透传。")

    # 写方法：confirm 门禁（早于任何网络调用），确认文案回显 method + path + body 摘要
    if method not in _API_READ_METHODS:
        if args.get("confirm") is not True:
            body_summary = ""
            if body is not None:
                try:
                    body_summary = " body=" + json.dumps(body, ensure_ascii=False)[:200]
                except (TypeError, ValueError):
                    body_summary = " body=(不可序列化)"
            return _needs_confirmation("github_api", method, f"{method} {path}{body_summary}")

    resp = await github_request(token, method, path, params=query, json_body=body)
    if (e := _from_resp(resp)):
        return e
    return _ok({"status": resp.get("status"), "data": resp.get("data")})


TOOL_GITHUB_API = {
    "type": "function",
    "function": {
        "name": "github_api",
        "description": (
            "GitHub REST 通用透传（**补充、非替代**：能用 github_repo/issue/pr/release/ssh_key "
            "等精选工具就优先用它们——有 typed 参数、定制输出与工作流提示；本工具仅用于精选工具"
            "未覆盖的长尾端点）。锁定 api.github.com。GET/HEAD 只读直接执行；POST/PUT/PATCH/DELETE "
            "为写操作，**必须先经用户确认**（先 ask_user_question 说明，再带 confirm=true）。"
            "少数破坏面过大的操作（删整仓 / 删组织成员 / /user 破坏性）即使确认也会被拒。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "method": {"type": "string", "enum": ["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE"],
                           "description": "HTTP 方法，默认 GET"},
                "path": {"type": "string",
                         "description": "api.github.com 相对路径，以 / 开头（如 /repos/OWNER/REPO/labels）；不要传完整 URL"},
                "query": {"type": "object", "description": "查询参数对象（可选，映射为 querystring）"},
                "body": {"type": "object", "description": "请求体 JSON 对象（写方法用，可选）"},
                "confirm": {"type": "boolean",
                            "description": "写方法（POST/PUT/PATCH/DELETE）确认位。用户明确同意后才传 true；缺省视为未确认。"},
            },
            "required": ["method", "path"],
        },
    },
}


__all__ = [
    "github_repo_handler",
    "github_issue_handler",
    "github_pr_handler",
    "github_ssh_key_handler",
    "github_release_handler",
    "github_api_handler",
    "TOOL_GITHUB_REPO",
    "TOOL_GITHUB_ISSUE",
    "TOOL_GITHUB_PR",
    "TOOL_GITHUB_SSH_KEY",
    "TOOL_GITHUB_RELEASE",
    "TOOL_GITHUB_API",
]
