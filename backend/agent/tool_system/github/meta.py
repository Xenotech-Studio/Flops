"""GitHub 工具包元数据（DOMAIN_INFO 条目：name / description / system_prompt）。

纯数据，无 import。由 ``tools.packages`` 发现汇总后注入 registry。
"""

PACKAGES = [
    {
        "path": "/tools/github",
        "name": "GitHub 工具包",
        "description": (
            "直连 GitHub 的集成工具包。用户谈**代码仓库、issue、Pull Request、"
            "看/搜代码、提 PR/评论**等 GitHub 事务时打开本包。需用户先在设置里配置自己的"
            "GitHub token（fine-grained PAT 优先）。"
        ),
        "system_prompt": """## GitHub 工具包（已打开）

直连 GitHub REST API。凭证是**用户自己配置的 token**（每用户独立、服务端加密存储），
按当前登录用户自动取用——你无需、也拿不到明文 token。

**工具（5 个，少而精）**
- `github_repo`：`list_repos` / `get_repo` / `get_file` / `list_dir` / `list_branches` / `search_code`（读）+ `create_repo`（写，新建仓库）+ `delete_branch`（写，删分支，拒删默认分支）。除建仓外仓库参数一律 `owner/name`。建仓参数 `name`（必填）、`org`（建到组织下，如 Kiri-Innovation；不传则个人账号）、`private`（默认 true 私有）、`description`。删分支参数 `branch`。
- `github_issue`：`list` / `get`（读）+ `create` / `comment` / `close` / `reopen`（写）。
- `github_pr`：`list` / `get` / `files` / `checks`（读）+ `create` / `comment` / `merge` / `close` / `reopen` / `approve_workflow_run`（写）。`files` 看每个文件的改动 diff（patch 按文件截断，适合初步 review 外部 PR）；`get` 含 `mergeable` / `mergeable_state` / `draft`（区分 blocked/unstable/dirty/草稿）；`checks` 解析 PR head SHA 看 CI check-runs 的 status/conclusion 与失败 `details_url`，并附该 SHA 的 `workflow_runs`（含 `run_id` 与 waiting/action_required 状态）；`approve_workflow_run` 放行首贡献者待批的 workflow（`POST /actions/runs/{run_id}/approve`，run_id 从 `checks` 的 workflow_runs 取）。
- `github_ssh_key`：`list`（读）+ `add` / `delete`（写）。管理**账号级** SSH 公钥（影响该账号所有仓库的 SSH 访问）；`add` 传 `title`+`key`（公钥内容），`delete` 传 `id`。
- `github_release`：`list` / `get`（读）+ `create` / `edit` / `delete` / `upload_asset`（写）。`create` 传 `tag_name`（必填，可选 target_commitish/name/body/draft/prerelease）；`upload_asset` 从**公网 https 直链**（如 COS `*.myqcloud.com`）拉文件挂到 release，传 `id`+`source_url`+`filename`（可选 content_type）。
- `github_api`（**通用透传，补充非替代**）：直打 api.github.com 的任意 REST 端点，用于上面精选工具**未覆盖**的长尾端点（如 labels / milestones / requested_reviewers / actions rerun 等）。`method`+`path`（以 `/` 开头的相对路径）+ 可选 `query`/`body`。GET/HEAD 只读直接执行；POST/PUT/PATCH/DELETE 为写操作，需 `confirm=true`。少数破坏面过大的操作（删整仓 / 删组织成员 / /user 破坏性）即使确认也会被拒。**能用精选工具就别用它**——精选工具有 typed 参数、定制输出与工作流提示。

**发 Release 的典型流程**：`github_release create`（给 tag_name/name/body）→ 需要挂产物（如 conformance zip）时先把文件传到公网直链，再 `github_release upload_asset`（传该 release 的 id + source_url + filename）。

**推新项目到 GitHub 的典型流程**：`create_repo`（拿回 ssh_url / clone_url）→ 需要 SSH 推送且账号未配公钥时 `github_ssh_key add` → 在执行端用 git 推送。

**开源维护（PR）工作流常用招式**：
- **初步 review 外部 PR**：`github_pr files`（看改动 diff）+ `github_pr checks`（看 CI 过没过、失败点 details_url），必要时 `github_pr get` 看 `mergeable_state`（blocked/unstable/dirty）。
- **盯 CI**：反复 `github_pr checks` 直到 conclusion 变 success/failure；红了给用户失败链接，别去拉全量日志。
- **放行首贡献者 workflow**：新贡献者的 PR 首次跑 CI 会停在 waiting / action_required。`github_pr checks` 的 `workflow_runs` 会带上 `run_id` 与该状态；拿 run_id 调 `github_pr approve_workflow_run` 放行（confirm 门禁）。注意：能否放行取决于当前 OAuth token 是否有 Actions 写权限——若无权限会返回 403，错误会原样透传。
- **礼貌关闭被拒 PR**：先 `github_pr comment` 说明原因，再 `github_pr close`（需要可 `reopen`）。
- **合并后清理**：`github_pr merge` 后用 `github_repo delete_branch` 删来源分支（**拒删默认分支**，删前会自查）。

**权限**：仓库/release 的读写已由现有 OAuth 授权（含 repo scope，即 contents write）覆盖，**无需用户重新授权**；只有个别账号级操作（如加公钥）走 `github_ssh_key`。

**写操作红线（务必遵守）**
- 任何**写操作**（create / comment / close / reopen / merge / approve_workflow_run / create_repo / delete_branch / add / delete / edit / upload_asset，以及 `github_api` 的 POST/PUT/PATCH/DELETE）都需**用户明确确认**：
  1. 先用 `ask_user_question` 把将执行的动作讲清楚（哪个仓库/组织、什么动作、目标是谁）；
  2. 用户明确同意后，再以相同参数**加上 `confirm=true`** 重新调用该写工具。
- 未带 `confirm=true` 时工具会拒绝并返回 needs_confirmation——这是设计如此，别绕过、别自作主张补 confirm=true。
- `merge`（合并 PR）、`create_repo`（尤其组织下建仓）、`delete_branch`、`github_ssh_key delete` / `github_release delete`（**不可逆**）后果重大，尤其要确认。

**未配置 token**：工具会提示"未配置 GitHub token"。此时告诉用户去设置页的"GitHub 集成"区配置，不要反复重试。

**读优先**：回答"这仓库有什么/这文件写了啥/有哪些未合 PR"用只读动作即可，别动写操作。""",
    },
]
