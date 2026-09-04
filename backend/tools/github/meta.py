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
- `github_repo`：`list_repos` / `get_repo` / `get_file` / `list_dir` / `list_branches` / `search_code`（读）+ `create_repo`（写，新建仓库）。除建仓外仓库参数一律 `owner/name`。建仓参数 `name`（必填）、`org`（建到组织下，如 Kiri-Innovation；不传则个人账号）、`private`（默认 true 私有）、`description`。
- `github_issue`：`list` / `get`（读）+ `create` / `comment` / `close` / `reopen`（写）。
- `github_pr`：`list` / `get`（读）+ `create` / `comment` / `merge`（写）。
- `github_ssh_key`：`list`（读）+ `add` / `delete`（写）。管理**账号级** SSH 公钥（影响该账号所有仓库的 SSH 访问）；`add` 传 `title`+`key`（公钥内容），`delete` 传 `id`。
- `github_release`：`list` / `get`（读）+ `create` / `edit` / `delete` / `upload_asset`（写）。`create` 传 `tag_name`（必填，可选 target_commitish/name/body/draft/prerelease）；`upload_asset` 从**公网 https 直链**（如 COS `*.myqcloud.com`）拉文件挂到 release，传 `id`+`source_url`+`filename`（可选 content_type）。

**发 Release 的典型流程**：`github_release create`（给 tag_name/name/body）→ 需要挂产物（如 conformance zip）时先把文件传到公网直链，再 `github_release upload_asset`（传该 release 的 id + source_url + filename）。

**推新项目到 GitHub 的典型流程**：`create_repo`（拿回 ssh_url / clone_url）→ 需要 SSH 推送且账号未配公钥时 `github_ssh_key add` → 在执行端用 git 推送。

**权限**：仓库/release 的读写已由现有 OAuth 授权（含 repo scope，即 contents write）覆盖，**无需用户重新授权**；只有个别账号级操作（如加公钥）走 `github_ssh_key`。

**写操作红线（务必遵守）**
- 任何**写操作**（create / comment / close / reopen / merge / create_repo / add / delete / edit / upload_asset）都需**用户明确确认**：
  1. 先用 `ask_user_question` 把将执行的动作讲清楚（哪个仓库/组织、什么动作、目标是谁）；
  2. 用户明确同意后，再以相同参数**加上 `confirm=true`** 重新调用该写工具。
- 未带 `confirm=true` 时工具会拒绝并返回 needs_confirmation——这是设计如此，别绕过、别自作主张补 confirm=true。
- `merge`（合并 PR）、`create_repo`（尤其组织下建仓）、`github_ssh_key delete` / `github_release delete`（**不可逆**）后果重大，尤其要确认。

**未配置 token**：工具会提示"未配置 GitHub token"。此时告诉用户去设置页的"GitHub 集成"区配置，不要反复重试。

**读优先**：回答"这仓库有什么/这文件写了啥/有哪些未合 PR"用只读动作即可，别动写操作。""",
    },
]
