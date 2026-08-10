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

**工具（3 个，少而精）**
- `github_repo`（只读）：`list_repos` / `get_repo` / `get_file` / `list_dir` / `list_branches` / `search_code`。仓库参数一律 `owner/name`。
- `github_issue`：`list` / `get`（读）+ `create` / `comment` / `close` / `reopen`（写）。
- `github_pr`：`list` / `get`（读）+ `create` / `comment` / `merge`（写）。

**写操作红线（务必遵守）**
- 任何**写操作**（create / comment / close / reopen / merge）都需**用户明确确认**：
  1. 先用 `ask_user_question` 把将执行的动作讲清楚（哪个仓库、什么动作、目标是谁）；
  2. 用户明确同意后，再以相同参数**加上 `confirm=true`** 重新调用该写工具。
- 未带 `confirm=true` 时工具会拒绝并返回 needs_confirmation——这是设计如此，别绕过、别自作主张补 confirm=true。
- `merge`（合并 PR）后果不可逆，尤其要确认。

**未配置 token**：工具会提示"未配置 GitHub token"。此时告诉用户去设置页的"GitHub 集成"区配置，不要反复重试。

**读优先**：回答"这仓库有什么/这文件写了啥/有哪些未合 PR"用只读动作即可，别动写操作。""",
    },
]
