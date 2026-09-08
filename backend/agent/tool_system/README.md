# tool_system —— 工具包与工具基础设施

每个子目录一个工具包（`flowdoc` `flowtask` `flowbase` `flowdrive` `feishu_sync` `github` `general` `search_engine`
`web_reading` `browser_service` `skills` `subagent` `on_executor` `on_resource_node`），各自 `meta.py` 声明包路径与文案；
`packages.py` 发现汇总，`__init__.py` 的 `init_tool_registry()` 登记进内核 `ToolRegistry` 并打能力标签。

基础设施：分发管线（`chat_dispatch.py`）、可见工具与开包计划（`chat_toolset.py`）、导航工具（`navigation.py`）、
静态工具定义（`tool_defs.py`）、执行端目录 / 路由 / 记忆 / 对账 / 工作区（`executor_*.py`）、本地命令构造
（`local_exec_command.py`）、敏感命令二次确认（`sensitive/`）、技能安装落点与转全局、agent 终端按键编码、
Cobrowser / Cocoder 状态、输出截断。

依赖：内核、infra、agent.llm_system / conversation / identity / memory / usage / skills、subsystems.resource_node_system / push。
端点：`flowdoc/api.py`（FlowDoc 代理与 FlowBase WS）、`flowtask/api.py`（FlowTask 代理）、`github/api.py`（OAuth）。
