# tools —— 工具包与工具基础设施

每个子目录一个工具包（`flowdoc` `flowtask` `flowbase` `flowdrive` `feishu_sync` `github` `general` `search_engine`
`web_reading` `browser_service` `skills` `subagent` `on_executor` `on_resource_node`），各自 `meta.py` 声明包路径与文案；
`packages.py` 发现汇总，`__init__.py` 的 `init_tool_registry()` 登记进框架 `ToolRegistry` 并打能力标签。
`/tools/on_executor` 分组包与 basic 的九个基础工具（跑命令 / 列目录 / 检索 / 读写改文件 / 后台任务）是框架自带的
（`flops_agent.tools.on_executor`），这里只追加产品自己的执行端工具与 cocoder / cobrowser 子包；文案仍在
`on_executor/meta.py`。哪个工具归执行端 / 资源节点由登记时的 `route` 标注决定，分流在框架 dispatch，
`tool_routing.py` 不再维护名单。

基础设施：分发管线（`chat_dispatch.py`）、可见工具与开包计划（`chat_toolset.py`）、导航工具（`navigation.py`）、
静态工具定义（`tool_defs.py`）、执行端目录 / 路由 / 共享授权 / 记忆 / 对账 / 工作区（`executor_*.py`；共享见 `executor_sharing.py` 模块头）、本地命令构造
（`local_exec_command.py`）、敏感命令二次确认（`sensitive/`）、技能安装落点与转全局、agent 终端按键编码、
Cobrowser / Cocoder 状态、输出截断。

依赖：框架、infra、agent.llm_system / conversation / identity / memory / usage / skills、subsystems.resource_node_system / push。
端点：`flowdoc/api.py`（FlowDoc 代理与 FlowBase WS）、`flowtask/api.py`（FlowTask 代理）、`github/api.py`（OAuth）。
