# skill_system —— 技能 registry

按 registry 标识路由的技能来源（`registry.py`）：ClawHub（`clawhub/`：客户端、热榜与详情缓存、抓取）、FlopsHub 第一方
（`flopshub.py`）、随仓 native 技能（`native.py`，`native_skills/`）、用户全局技能虚拟文件系统（`user_global.py`）、
纯提示词技能评估（`purity_eval.py`）。技能安装 / 转全局的工具在 agent.tool_system。

依赖：内核、infra、agent.llm_system。无端点（Admin 缓存端点在 admin）。
