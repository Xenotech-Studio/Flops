# backend/ 的分层与包结构

## 五层，import 只准往下指

| 层 | 目录 | 放什么 | 能 import 谁 |
|---|---|---|---|
| 0 | `flops_agent/` | 内核（可独立安装的 agent 框架） | 标准库、第三方 |
| 1 | `common/` `infra/` | 纯函数与类型协议 / 进程级资源（SQLite 连接、Redis 句柄、文件日志） | 0 |
| 2 | `subsystems/*_system` | 与 agent 不直接相关的独立子系统 | 0、1 |
| 3 | `agent/*_system` | Flops 对内核的覆写与扩展 | 0、1、2 |
| 4 | `server.py` `admin/` | 装配、lifespan、跨领域端点 | 全部 |

同层之间可以互相 import。「这东西该放哪」只看依赖：它 import 了谁、被谁 import，答案唯一。
`common/` 里的文件一旦 import 了产品模块就该搬走；一个子系统一旦 import 了 `agent/*`，要么它其实是 agent 的一部分，
要么把那个依赖翻成注入（`subsystems/tts_system/audio_persist.py` 与 `subsystems/resource_node_system/api.py` 就是这样：server.py 在装配时把
conversation 存储与模型参数表的函数塞给它们）。

`scripts/check_layers.py` 守这条规则：低层 import 高层、或 import 已不存在的旧包名 → 报错；进 pre-commit 与 CI（`layers.yml`）。

## 目录

```
backend/
  flops_agent/            内核
  common/                 redis_types（同步 redis-py 的最小类型协议）
  infra/                  sqlite（连接 / 事务 / 建列）、redis_clients（两个句柄，startup 赋值）、bg_trigger_log、
                          flow_upload/（子模块 FlowUploadModule：COS 上传原语）
  subsystems/
    asr_system/           实时语音识别中转、跨设备语音输入（remote_mic）、开发用录音机
    tts_system/           实时语音合成中转、服务端驱动的音频调度与落库
    releasing_system/     桌面 / CLI / Android / 资源节点应用的发版与自动更新、客户端与执行端最低版本
    video_preview_system/ 视频附件 H.264 旁路镜像
    auth_system/          验证码通道（邮箱 / 手机）、鉴权依赖 current_user、transport 公钥、用户与 token 表、access token 读取
    presence_system/      设备在线目录（信标）
    push_system/          APNs 直连推送
    resource_node_system/ 资源节点（微信 / Ollama 等）接入 hub、LLM 代理、事件
    inbox_system/         侧栏 inbox SSE 的广播槽位（广播本体仍在 server.py）
    user_prefs_system/    用户级 UI 偏好（布局、我的小应用）
    wechat_terminal_system/ 微信助手终端脚本
    user_system/          子模块 FlowUserSystem：SRP-6a 用户池鉴权，5 个 server 共用（import 写 subsystems.user_system）
  agent/
    conversation_system/  Runner / Session / Database / Memory 对内核的实现，会话操作、压缩、run 状态与持久化，data/ 存储层
    llm_system/           提示词、wire 整形、模型目录与偏好、供应商 key、运行时参数、代理配置、模型端点
    memory_system/        记忆管家（steward）、dream、记忆工具准入，dream 端点
    identity_system/      逻辑 agent（SOUL / 字段模板）的存储与端点
    skill_system/         技能 registry（ClawHub / FlopsHub / native / 用户全局）
    usage_system/         LLM 用量计量与按日聚合，用量端点
    tool_system/          工具包（每个子目录一个包）+ 工具基础设施（注册表、分发、执行端路由、敏感确认）
  admin/                  Admin 后台 API
  server.py               装配 + 尚未拆出的端点
  session_store_redis.py  user_system 按顶层名绑定的会话存储实现（名字是子模块的契约）
  scripts/  tests/  secrets/  logs/
```

## 每个包同一副骨架

包目录一律 `<名字>_system`（`tool_system`、`skill_system` 用单数），看到后缀就知道它是一个按本骨架组织的包。

```
<pkg>/
  __init__.py   包的公开面：re-export 允许别的包用的名字
  api.py        本包的 HTTP / WS 端点（一个 APIRouter，server.py 只做 include）；没端点就没有这个文件
  data.py       本包的持久化（表结构、键名、读写）；大包用 data/ 子包
  README.md     一页：干什么、依赖谁、端点、存储键
  …             其余按功能命名，包内自由
```

`api.py` 是薄的：参数解析、鉴权、调本包函数、翻状态码；业务逻辑不写在端点里。
需要注入依赖才能注册的端点（auth 的验证码通道、releasing 的各发版路由、push）仍用 `register_*_routes(app, …)`，
与 `router` 并存。

两条**目标**规则目前只统计不拦截（`check_layers.py` 每次打印当前数字，`--strict` 才计入）：

- 跨包只走公开面：`from subsystems.tts_system import X` 合法，`from subsystems.tts_system.volc_client import X` 是深 import。
- 只有 `data.py` / `data/` 碰 `infra`。

它们要各包把公开面整理出来才能开硬，是下一步的事。

## 拆 server.py

`server.py` 里还有 78 个端点（conversations 26、cocoder 13、cobrowser 8、skill 6、tools 4 …）。按前缀归到各包的 `api.py`，
inbox SSE 随 conversations 一起出来成为 `subsystems/inbox` 的本体，目标是 server.py 只剩装配与 lifespan。
