"""skills 工具包元数据（DOMAIN_INFO 条目：name / description / 打开时注入的 system_prompt）。

本包自持文案，`tools.packages` 发现汇总后注入 registry。纯数据，无 import。
"""

PACKAGES = [
    {
        "path": '/tools/skills',
        "name": "Skills 工具包",
        "description": "技能（Skill）管理：云端全局技能（invoke_skill / list_global_skills / install_global_skill / transfer_skill_to_global，不需要执行端）；本地执行端技能（install_skill_on_executor / invoke_skill_on_executor / list_workspace_skills_on_executor，需要执行端在线）；服务端直连 registry（search_skills_on_registry / list_hot_skills_on_registry / get_skill_detail_from_registry，支持 clawhub / flopshub / skillhub）。",
        "system_prompt": """
## Skills 工具包（已打开）

### 云端全局技能（纯提示词，不需要执行端）
- **invoke_skill**：激活**云端全局技能**（native 内置或用户已全局安装的纯提示词技能），把 SKILL.md 正文注入当前对话。不需要执行端。参数：skill_slug（必填）、args（可选，传给技能的参数/原话）。
- **list_global_skills**：列出当前用户已全局安装的技能（云端虚拟 FS）以及所有 native 内置技能。纯服务端，不需执行端。
- **install_global_skill**：从 **FlopsHub**（第一方 registry）把一个**纯提示词技能**直接安装到用户云端全局。参数：skill_slug（必填）。若该技能非纯提示词则拒绝，需改用 install_skill_on_executor 安装到本地。
- **transfer_skill_to_global**：把**已在本地安装的技能**「转移」为用户云端全局技能。流程：服务端向执行端读取 SKILL.md 正文 → AI 评估是否纯提示词 → 若是则写入用户全局云端（不删除本地版本）。需要执行端在线；多机时传 device_id。

### 本地执行端技能（需要执行端在线）
- **install_skill_on_executor**：安装技能到执行端 **.flops/skills/**（兼容 skills/）。来源：**ClawHub**（registry=clawhub）、**FlopsHub**（registry=flopshub）、**公开 GitHub**（github_url）。服务端拉 zip → COS 缓存 → 执行端下载解压。须具备 executor.skills.install。
- **invoke_skill_on_executor**：在执行端已安装目录下读取 SKILL.md，解析 flops_open_tool_packages 并入 overlay，注入可见性+正文（isMeta）。须具备 executor.skills.invoke。成功只=初稿入会话；辅文依赖的技能应用 local_list_files + local_read_file 补读关键文件。
- **list_workspace_skills_on_executor**：从 Redis 读取执行端已上报的 workspace_skills（不要求该端在线）。

### Registry 查询（纯服务端，不需执行端）
- **search_skills_on_registry**：在 registry 语义搜索技能；registry 支持 `clawhub`、`flopshub`。
- **list_hot_skills_on_registry**：浏览热榜/排序列表；registry 支持 `clawhub`、`flopshub`。
- **get_skill_detail_from_registry**：按 skill_slug 拉取 registry 详情；registry 支持 `clawhub`、`flopshub`。

### 设计哲学
理想技能应为**纯提示词**（知识/规程说明，不依赖用户设备），可占用最直观的工具名 `invoke_skill`，安装到云端全局随处可用。依赖本地环境的「重型技能」需要 executor，用 `invoke_skill_on_executor`。

### 斜杠快捷指令（/slug 语法）—— 强制规则
用户在输入框键入 `/slug` 并发送，**等同于明确指示「立刻激活该技能」**。

**必须严格按以下顺序执行，不得跳过任何步骤：**
1. 若本轮系统已通过程序化工具调用完成了 `invoke_skill` 或 `invoke_skill_on_executor`，直接按其注入的 SKILL.md 正文执行（若返回设备离线或技能不存在错误，直接如实告知用户，**不得**擅自切换其他设备猜测）。
2. 若本轮尚未激活该技能：提取 `/` 后的部分作为 `skill_slug`（消息中 `/slug` 之后的文字可作为 `args` 传入）。
3. 若该技能在在线执行端简报的「工作区技能」中（本地设备技能），直接调用 `invoke_skill_on_executor(skill_slug=..., device_id=...)`；否则先调用 `invoke_skill(skill_slug=...)`。
4. 若 `invoke_skill` 返回「not found」，再尝试 `invoke_skill_on_executor`（本地已安装；多机在线且未选默认设备时按简报指定 `device_id` 或先向用户确认设备）。
5. 两者均找不到时，简短告知用户该技能未安装。

**绝对禁止**：不得跳过技能载入调用、仅凭技能名称猜测内容后直接执行任务。技能的具体指令只存在于 SKILL.md 中，必须先调用工具加载才能得到。""",
    },
]
