# Grok X 信息研究专项

用户在设置「添加订阅」选择 Grok / xAI，填自己的 API Key。该配置用途固定为 `x_research`，只驱动 `agent_type=grok` 的专项会话，不进入 `all_models`、普通模型选择器或普通能力测试。已有供应商、API 字段和 agent 类型保持兼容。将来普通 xAI 聊天应新增用途绑定，不能直接放开这个专项凭据。

## 配置与接口

- `GET /api/models/config` 保留原字段，增加 `specialist_configs.x_research`：`purpose,provider,agent_type,configured,enabled,state,model,limits,limits_enforced`。`state` 为 `needs_key|disabled|enabled`，模型为 `<user>:xai/grok-4.7`。catalog 的 xai entry 带 `purposes:["x_research"],auth_type:"api_key",test_modes:["auth_only"]`。原 `provider_key_status.xai` 仅提供 configured/hint。
- `POST /api/models/provider_key`：`{provider:"xai",purpose:"x_research",api_key}`。空 key 移除并停用。新 key 通过现有凭据抽象路由至独立加密槽；不迁移其他供应商。
- `POST /api/models/provider_key/test`：`{provider:"xai",purpose:"x_research",mode:"auth_only",api_key?}`。仅 `GET https://api.x.ai/v1/api-key`，空 key 检查本人已存 key。不保存草稿，不推理。返回 `ok,message,tested:"auth_only",inference_tested:false,billable_inference:false,model_access`，不回传团队/用户身份或原始错误。
- `POST /api/models/specialist_config`：`{purpose:"x_research",enabled:boolean,model?}`，返回完整 config。只能使用本人绑定模型；启用要求密钥可解密。旧请求/记录的 limits 接收但忽略，不迁移密钥、不改变既有启用状态。公开 limits 字段已弃用，固定返回 `{max_turns:null,max_output_tokens:null,timeout_seconds:null}`，`limits_enforced:false`。null 表示不设 Flops 研究上限，不能用默认值替换；新客户端不发送 limits。

「仅保存」首次不启用；原来启用时按钮为「保存（保持启用）」，另有明确停用动作。保存失败保留表单；key 成功而专项配置失败时，明确告知部分成功并允许重试。没有普通模型条目仍渲染专项卡片。鉴权检查不保证余额或真实搜索能力。

Mac core 复用 `/core/models/provider_key`、`/core/models/provider_key/test`，透传 purpose/mode；新增 `/core/models/specialist_config` 到上述服务端接口，并完整保留 specialist_configs。Web/Mac 移除研究限额表单，保存只发送 purpose/enabled（可选 model）；若旧服务端尚未返回 `limits_enforced:false`，如实提示需要更新服务端，不发送 0/null 试图关闭旧限额。Mac 的真实源码由其本机会话对接；服务器 Desktop 副本未修改。

## 工具、执行与状态

`subagent_start(agent_type="grok",title,prompt,track,model?,message_id?,search_options?)`。
`subagent_continue(agent_type="grok",session_id,prompt,track,update_title?,model?,message_id?,search_options?)`。
`subagent_list_models(agent_type="grok")`、`subagent_find_sessions(agent_type="grok",keyword?,running?,limit?)`、`subagent_get_session(agent_type="grok",session_id,limit?)`、`subagent_stop(agent_type="grok",session_id)`。

track 必须为 notify/none；不接受身份、附件或 force。grok/flops 的 executor/device_id/cwd 真正可省，多填（包括错误设备、离线设备或错误类型）在执行端解析前忽略，不写云会话设备元数据；CLI 路由规则不变。同一研究单 writer；稳定 message_id 的相同内容只接受一次，内容变化拒绝。派发待确认与进程中断不自动重发；busy/unknown 时先查会话。

search_options：allowed_x_handles / excluded_x_handles 互斥，各最多20个、不带 @；from_date/to_date 为 UTC YYYY-MM-DD，起始包含、结束不包含；enable_image_understanding / enable_video_understanding 默认 false。续接省略字段继承原范围，清空账号可用 []；日期改变需显式提供新范围。线程背景不保证受全部过滤器约束。旧 research_limits/timeout_seconds 兼容忽略；共享工具的 timeout 字段仅供原执行端类型使用。

研究围绕目标充分回答后自然停止。Runner 不设 wait_for/研究 deadline；xAI 请求不发 max_turns/max_output_tokens/max_tool_calls，HTTP read timeout 为 None。共享 Responses 其他供应商仍使用原 600 秒读超时；连接/连接池 20 秒、请求写入 60 秒只用于传输失败检测，不计研究总时长。HTTP 断流缺终态、连接错误明确失败，绝不假成功或自动重投；保持连接但尚未返回终态时等待供应商或用户停止。writer 由收尾/恢复释放，不因旧时间上限过期。供应商自身的上下文、输出、请求及速率限制仍适用，不能承诺无限。

XResearchRunner 是产品层 Runner，直接经过 `_FlopsLLMStreamClient` → 已有 Responses seam/HTTP transport → xAI。没有普通 Flops agent 包装或再次委派。框架不持供应商 key，不承载用途策略；本次不修改框架。XResearchRun 的本地取消边界防止在 Runtime 持久化初始化期间取消 task，留下无法结束的 writer。

只提供 x_search，tool_choice=auto；服务端 `custom_tool_call` 与 `x_search_call` 只展示，不执行本地工具。处理 reasoning summary、URL citation annotations、terminal usage；未知本地 function_call 拒绝。没有已确认的搜索事件/计数时，输出明确说明未执行可确认的检索。prompt 在 `backend/agent/tools/subagent/x_research_prompt.py`，覆盖多关键词/语义、原始来源/线程、反证、范围外背景、事实/推论/缺口、帖子指令注入抵抗。

会话复用已有会话存储、registry、RunPool、notify 与父会话凭据。`get_session`/云端 `subagent_view` 增加 purpose、execution_status、research_usage、search_performed；get_session 另有 research_sources。grok 使用云端查看路由，不能用 executor_subagent_view；不提供普通聊天入口。

Web 的调用卡与完成通知卡显示云朵和「云端 Agent」，不显示设备/cwd。Grok「查看对话」打开现有弹窗，POST `/api/conversations/{parent}/subagent_view`，body 为 `{target,agent_type:"grok",limit_rounds:1,before_round_index?,k_conv_wire?}`。agent_type 可省以兼容旧客户端；提供时必须与目标类型一致。k_conv_wire 使用现有父会话授权机制。已授权运行态从原有加密 run buffer 投影可见正文、summary、来源；不返回原生 opaque 状态。研究正文不套用普通视图 20k 展示截断。打开期间每两秒只读刷新，终态/关闭/锁定停止；可手动刷新和加载更早记录。Flops 继续保留「打开原对话」。

usage 是每次请求最后收到的真实数据：cost_in_usd_ticks / cost_usd、cost_status、x_search_calls、x_posts_fetched、x_users_fetched、input_tokens、output_tokens；未知为 null/unknown。1 USD=10^10 ticks，厂商总额已经含工具和 token，不叠加估算。视图展示本轮费用，不称会话累计费用。本地停止/超时不能保证 xAI 停止收费。

## 存储和权限边界

xAI key 使用服务传输主密钥经独立 HKDF 标签派生 AES-GCM 密钥，AAD 绑定用户与供应商；在产品网络边界临时解密。错误和日志不输出 key/团队身份/响应原文。没有新增长期登录 token。

原生 Responses output 完整保留并原样续传，`store:false`，不使用 previous_response_id。opaque reasoning 不展示、不写明文：加密对话用 K_conv 二次加密；普通对话用独立派生服务密钥。加密会话缺钥拒绝，不能降为服务密钥。检索条件也加密并绑定对应输入。原生记录校验/解密失败不静默丢历史后再推理。

已授权的查看接口只解密可展示的来源投影；不解开原生推理。加密子会话完成通知不带明文标题或摘要。专用 SSE 在持久 buffer 前加密，外层已有加密帧不会重复加密。普通聊天选择、发送和统一 client 都有用途防绕过检查。

## 验证与后续真实验收

`backend/tests/test_x_research.py` 用 root conftest 的临时 SQLite/Redis、真实 Runtime 和本地 HTTP fixture，不连接 xAI。fixture 为下列官方结构的合成样本，不是抓取到的真实帖子或真实计费记录。覆盖 auth-only/ACL、加密 key/缺钥、用途绕过、跨用户、两种 hosted item、summary/citations/usage、完整原生续接、writer/幂等、通知、取消/断流/恢复不重发。虚拟单调时钟推进超过旧研究时限，6 次工具调用、6001 输出 tokens 正常完成；真实请求扩展验证 read=None、无输出/轮数上限。Web `scripts/x-research.test.mjs` 渲染真实 React 组件；发布后的浏览器验收拦截 API 为合成用户和配置。

浏览器流程保存在 `FlopsWeb/scripts/x-research.browser.mjs`，覆盖 1280×900 与 390×844、无普通模型的专项卡片、保存失败保留弹窗、仅保存与启用。运行时需要 Playwright 和 Chrome；可通过 `FLOPS_BROWSER_TEST_PLAYWRIGHT`、`FLOPS_BROWSER_EXECUTABLE` 指定已有安装，`FLOPS_WEB_TEST_URL` 指定已部署页面，`FLOPS_BROWSER_TEST_OUTPUT` 指定截图与结果目录。测试使用独立浏览器上下文，所有 API 请求均拦截为合成数据，不使用用户凭据。

真实 BYOK 验收使用用户专用 key：先检查密钥；明确启用后由主 agent 发起目标清楚的小范围研究，确认实际 search_performed、可打开的 X 引用、终态 ticks；用 continue 检查原生上下文续接。费用以该团队实际账单为准。实现/策略修改的模拟测试不能声称已真实搜索 X，不能未经本轮任务授权额外发起付费研究。

## 官方依据（2026-11-14 复核）

- [REST API 与 Bearer 鉴权](https://docs.x.ai/developers/rest-api-reference/inference)
- [Responses API 参数](https://docs.x.ai/developers/rest-api-reference/inference/responses)
- [X Search 参数和计费](https://docs.x.ai/developers/tools/x-search)
- [原生状态与工具类型](https://docs.x.ai/developers/tools/advanced-usage)
- [搜索调用和实际 item 计数](https://docs.x.ai/developers/tools/tool-usage-details)
- [真实费用 ticks](https://docs.x.ai/developers/cost-tracking)
- [store:false 与历史续接](https://docs.x.ai/developers/model-capabilities/text/generate-text)

本接入使用 BYOK API key，没有接入 X 数据 API、Grok 网页 OAuth、Grok Build 身份或订阅额度登录。
