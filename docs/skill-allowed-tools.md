# claude code 里 skill 的「tools」是什么

在 claude code 源码里，技能（skill）并没有单独一种叫「skill tools」的运行时对象。大家口头说的 **skill 的 tools**，指的就是技能 markdown **frontmatter 里的 `allowed-tools` 字段**；解析后挂在命令对象上叫 `allowedTools`（字符串数组）。

## 它是什么

- **一串工具名字**，和会话里已经暴露给模型的那些 tool 的名字对齐（内置的如 `Read`、`Grep`、`Bash`，或已连接的 mcp 工具如 `mcp__服务名__工具名`）。
- **不是**在技能文件里「定义新工具」或随 skill 安装可执行体；**只是权限配置**：把这些名字合并进 `toolPermissionContext.alwaysAllowRules.command`，让后续调用这些工具时走自动允许（少弹授权），见 `tools/SkillTool/SkillTool.ts` 的 `contextModifier`，以及 fork 路径里 `utils/forkedAgent.ts` 的 `createGetAppStateWithAllowedTools`。

## 它不是什么

- **不是** skill 私有的、可独立分发的 tool 实现；名单上的工具必须先已由 claude code（内置 / mcp / 插件等）注册进当前会话。
- **不写或留空**时，按 `parseSlashCommandToolsFromFrontmatter`（`utils/markdownConfigLoader.ts`）对 skill 的约定，相当于 **不额外放行任何工具**（`[]`），和 agent 配置里「未写 tools」的语义不一样。

## 源码锚点

- 字段解析与挂到 skill 上：`skills/loadSkillsDir.ts` → `parseSkillFrontmatterFields` → `allowed-tools` → `allowedTools`
- 列表解析：`utils/markdownConfigLoader.ts` → `parseSlashCommandToolsFromFrontmatter`
- mcp 工具名写进 `allowedTools` 的示例：`skills/bundled/claudeInChrome.ts`
