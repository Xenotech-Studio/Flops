# 配置文件示例
# 复制此文件为 config.py 并填入真实的配置值

# OpenRouter API Key
LITELLM_OPENROUTER_API_KEY = "sk-xxx"

# --------------------
# Boss recovery 密钥（FlowUserSystem SRP + envelope）
# --------------------
# 私钥绝对路径（仅本地解密 envelope 时用；服务端运行不需要）。
# 真实值放在本地 config.py，**绝不进仓库**，避免泄露服务器目录结构。
# 公钥 (steven.pub) 可入仓库（公开无害），各 server 默认从 backend/secrets/steven.pub 读。
# BOSS_RECOVERY_PRIVATE_KEY_PATH = "/path/to/your/local/steven.key"

# --------------------
# Transport keypair（用户数据加密 Phase 0）
# --------------------
# 产品在启动时从此配置读取 PEM；框架本身不知道文件路径、环境变量或默认位置。
# 现有部署可继续使用原有私钥文件，确保已发出的 RSA-OAEP-SHA256 wire 与 GitHub 凭证仍可解。
# 生产 config.py 必须填真实私钥路径；空占位只供样例与 CI 类型检查，不能用于启动服务。
FLOPS_TRANSPORT_PRIVATE_KEY_PATH: str = ""
# 生成：openssl genrsa -out /path/to/your/transport.priv 4096 && chmod 600 ...
# 跟 boss steven.key 不同：transport.priv 是辅助 key，加载到生产进程；steven.key 永不加载。

# MiniMax API Key（可选，用于可选模型列表中的 MiniMax M2 / M2.1 / M2.5 等）
# MINIMAX_API_KEY = "sk-xxx"

# Qwen 直连 DashScope API Key（可选，用于可选模型列表中的 Qwen Plus/Turbo/Max 直连）
# DASHSCOPE_API_KEY = "sk-xxx"

# BoundlessAI API Key（可选，用于可选模型列表中的 BoundlessAI 模型，见 docs/devdoc/boundlessai-api.md）
# BOUNDLESSAI_API_KEY = "sk-xxx"

# AI Prime Tech API Key
# AIPRIMETECH_API_KEY = "sk-xxx"

# 百炼订阅 Token Plan 团队版 API Key（sk-sp-* 席位密钥，按 Credits 计费）
# 专属 OpenAI 兼容口 https://token-plan.cn-beijing.maas.aliyuncs.com/compatible-mode/v1
# 仅文本生成类模型；可用 BAILIANPLAN_API_BASE 环境变量覆盖 base url。
# 注意：套餐条款限定 AI 编程/Agent 工具交互式使用，后端程序化调用属违规、可能被封 key（自担风险）。
# BAILIANPLAN_API_KEY = "sk-sp-xxx"

# 智谱 BigModel（open.bigmodel.cn）API Key（可选）
# GLM 系列走 BYOK：用户在「模型与供应商」里自配自己的 key 即可，本项仅作官方套餐 / 旧 bare id 的
# 后台兜底。OpenAI 兼容口 https://open.bigmodel.cn/api/paas/v4（plain Bearer，无需 JWT 交换），
# 可用 ZHIPU_API_BASE 环境变量覆盖 base url。
# ZHIPU_API_KEY = "xxx.yyy"

# FlowTaskServer 的 base URL（可选，默认 https://task.xenotech.studio）
# FLOWTASK_SERVER_URL = "https://task.xenotech.studio"

# 生成文章测试用迷你模型（可选；留空 = 用 ARTICLE_GEN_TEST_MODEL 环境变量，再退到内置默认模型）
ARTICLE_GEN_TEST_MODEL = ""

# --------------------
# FlowDoc（文档树 / 文档块工具、快照与 WS 代理）
# --------------------
# FlowDoc 后端地址，用于 get_doc_tree、create_doc_from_md 及代理转发
FLOWDOC_API_BASE_URL = "https://doc.xenotech.studio"
# 可选：FlowDoc 认证头（如 "Bearer <token>"），未设时可由会话 flowdoc_auth_header 提供
# FLOWDOC_AUTH_HEADER = "Bearer xxx"

# FlowDrive（flowdriveserver）API 根路径；Flops 仅代理 /api/drive/* 元数据，包体直传由客户端直连此域
# 留空 → 依次回落到环境变量 FLOWDRIVE_API_BASE、再到本机直连 http://127.0.0.1:9995/api；
# 异机部署填 "https://drive.xenotech.studio/api"
FLOWDRIVE_API_BASE = ""

# 管理员用户 ID 列表（用于后台与发布相关接口权限校验）
# 真实部署请在本地的 `config.py`（gitignore）里配置
# 这里仅给出最小示例
ADMIN_USER_IDS = ("steven",)

# 跑着这个后端的那台机器上的 Flops 执行端 device_id（形如 "dev_xxxxxxxx…"）。
# 用途：管理后台「能力测试」页的「查看源码」按钮——在 Flops 内建浏览器里点它，会请求在 Cocoder 中打开
# **本机**仓库里的模型配置文件（backend/agent/llm_system/model_config.py），这个 id 告诉客户端
# "那个文件在哪台执行端上"。留空 / 不配 = 不传设备，客户端按浏览器标签页所在设备解析（通常不是服务器）。
# 取值：服务器上 `~/.flops-desktop/config.json` 的 device_id。
SERVER_EXECUTOR_DEVICE_ID = ""

# --------------------
# 执行端技能安装（ClawHub 等）：install_skill_on_executor（须打开 /tools/skills）
# --------------------
# 服务端将 zip 上传 COS 后把公网 URL 交给执行端下载；COS 凭证与 user_system.cos_upload.file_to_url 相同（见上方 TENCENT_SECRET_*）。
# 可选：拉取 ClawHub 私有技能等时使用的 token（与 clawhub CLI 一致，Bearer）。
# 留空 = 只拉公开技能。
CLAWHUB_TOKEN = ""

# --------------------
# 执行器（Core）与 WebSocket 兼容
# --------------------
# 本机执行器连服务器 WebSocket 时会在首包 auth 中上报 core_version；低于此 semver 的版本会被拒绝。
# 不设或设为 "0.0.0" 时放行所有已上报/未上报的旧端（未上报按 0.0.0 处理）。
MIN_SUPPORTED_CORE_VERSION = "0.0.0"

# --------------------
# 网络代理（搜索、读页等网络工具默认走代理；腾讯云联网搜索 tencent-api 始终直连）
# --------------------
# 默认 http://127.0.0.1:7890（如本机 Clash）。设为 None 或 "" 则关闭代理、直连。
# PROXY_URL = "http://127.0.0.1:7890"

# --------------------
# 腾讯云 API 密钥（与 COS 上传、联网搜索 search_mode=tencent-api、SES 邮件验证码共用）
# --------------------
# 不配置时，COS 与联网搜索会使用 user_system/cos_upload 中的默认密钥。若需单独配置可在此填写。
# TENCENT_SECRET_ID = "your-secret-id"
# TENCENT_SECRET_KEY = "your-secret-key"

# --------------------
# 腾讯云 SES（邮件推送）— 自助注册的邮箱验证码通道
# --------------------
# 上面 TENCENT_SECRET_* 复用即可（主账号密钥默认有全产品权限；若用子账号需挂 QcloudSESFullAccess）。
# 步骤：开通"邮件推送" → 验证域名（加 DKIM/SPF DNS 记录）→ 控制台建发信地址 → 建模板并提交审核。
# 模板审过拿到 TEMPLATE_ID（纯数字）后回填这里；FROM_EMAIL 是已验证域下的发信地址。
# 任一缺失 → 自动回退到 DummyNotifier，验证码会打到 server 日志，不实际发送，便于本地联调。
# FLOPS_SES_REGION = "ap-guangzhou"          # 仅支持 ap-guangzhou / ap-hongkong
# FLOPS_SES_FROM_EMAIL = "noreply@your-domain.com"
# FLOPS_SES_TEMPLATE_ID = 0                   # 审过的模板 ID
# FLOPS_SES_SUBJECT = "Flops 验证码"

# --------------------
# 腾讯云 SMS（短信）— 手机号绑定的验证码通道
# --------------------
# 密钥复用上方 TENCENT_SECRET_*（与 COS / 联网搜索 / SES / Captcha 同一对）：
#   · 主账号密钥 → 无需额外授权，开箱可用
#   · 子账号密钥 → 需在「访问管理 CAM → 用户 → 该用户 → 权限」挂 QcloudSMSFullAccess
# 服务端需装 SDK：pip install tencentcloud-sdk-python-sms
#
# 取值位置（腾讯云短信控制台）：
#   SDK_APP_ID   ← 应用管理 → 应用列表 → SDKAppID 列（纯数字；旁边的 App Key 用不到）
#   SIGN_NAME    ← 国内短信 → 签名管理 → **签名内容**列（不是签名 ID！不含【】）
#   TEMPLATE_ID  ← 国内短信 → 正文模板管理 → ID 列（纯数字，状态须为「已生效」）
#   REGION       ← 无需查，短信不按地域隔离，固定 ap-guangzhou 即可
#
# ⚠️ 模板变量个数必须与代码一致：我们只传验证码，所以模板正文里只能有一个 {1}。
# 任一项缺失 → 自动回退 DummySmsNotifier，验证码只打到 server 日志、不真发（本地联调用）。
# FLOPS_SMS_REGION = "ap-guangzhou"        # ap-guangzhou / ap-beijing / ap-nanjing
# FLOPS_SMS_SDK_APP_ID = "1401174472"
# FLOPS_SMS_SIGN_NAME = "深圳异度次元科技"   # 填签名内容原文
# FLOPS_SMS_TEMPLATE_ID = "2699102"

# --------------------
# 腾讯云 CAPTCHA — 注册/补绑邮箱前的人机验证
# --------------------
# 控制台「我的验证」开通后拿 CaptchaAppId（纯数字）+ AppSecretKey。
# 前端用 turing.captcha.qcloud.com/TJCaptcha.js 弹窗拿 ticket/randstr，
# 后端用 DescribeCaptchaResult 验证票据。共用上方 TENCENT_SECRET_* 做 HTTP 签名。
# 任一缺失 → 邮箱通道自动跳过 captcha 校验，仅靠 send_email_code 的频次限速兜底；
# 但**短信通道会直接拒发**（每条短信要钱，不做静默放行），即 sms_enabled=false。
FLOPS_CAPTCHA_APP_ID = 0                   # 0 = 未配置；控制台拿到的纯数字 ID
# FLOPS_CAPTCHA_APP_SECRET = "your-app-secret"

# --------------------
# SerpAPI Key（search_mode=serpapi 时使用，支持 Google/Bing/DuckDuckGo 等）
# --------------------
# SERPAPI_API_KEY = "your-serpapi-key"

# --------------------
# Debug：记录每次发给 LLM 的原始请求
# --------------------
# 说明：
# - 开启后会在仓库根目录生成 logs/llm_logs_raw/ 文件夹
# - 每次调用 LLM 会写一个独立 JSON 文件（包含 messages/tools 等），仅建议 debug 阶段使用
# - 主对话流式：除 *_stream.json（请求）外，另有 *_stream_usage.json，含 context_cache
#   （dashscope_explicit_attempted / cached_tokens / cache_creation_input_tokens / effect）
FLOPS_DEBUG_LLM_LOGS = False

# 单次日志中允许写入的最大字符数（仅对超长字符串截断，避免文件过大）
FLOPS_DEBUG_LLM_LOG_MAX_CHARS = 2_000_000

# --------------------
# 对话上下文压缩（与 Redis 逐条历史共存；仅影响发给 LLM 的上下文投影）
# --------------------
# 开启后，在对话足够长时会用辅助模型（与标题生成同源的 title 链路）生成摘要并写入会话；
# UI 仍显示完整 messages，模型侧为「system 摘要 + 尾部逐条」。
# 合计字数 = 主 system（与首条 system 同口径）+ tools JSON（与 build_available_tools_for_chat 同口径）
# + 当前摘要注入（若有）+ 未压缩消息尾；
# 按「进主模型 L1 口径」（tool 为软裁剪后长度）。区间 [MIN, 软上限] 用于切分；另有硬上限：
# - 合计 > 软上限：异步触发压缩（同会话已有任务则跳过）
# - 合计 > 安全预算（硬上限的 89.5%）：当前请求会等待压缩排空后再调主模型
# - MIN_TAIL_TOKENS / MIN_TAIL_MESSAGES：新摘要规划保留的原文目标；运行时按预算向前补选，不足不撤掉摘要
# - repair / 归档重选：仅修复缺失或覆盖范围越界的摘要；token 大小由投影选窗与压缩规划处理
FLOPS_CONTEXT_COMPRESS_ENABLED = True
# 总合计下限；0 表示主要依赖 MIN_TAIL_*（不设此项时代码默认 8000）
FLOPS_CONTEXT_COMPRESS_VERBATIM_MIN_CHARS = 0
FLOPS_CONTEXT_COMPRESS_VERBATIM_MAX_CHARS = 200_000
FLOPS_CONTEXT_COMPRESS_VERBATIM_HARD_MAX_CHARS = 250_000
FLOPS_CONTEXT_COMPRESS_VERBATIM_MIN_TAIL_CHARS = 40_000
FLOPS_CONTEXT_COMPRESS_VERBATIM_MIN_TAIL_MESSAGES = 20
# 压缩策略判定忽略每请求固定系统开销（主 system + tools schema）；阈值只衡量摘要+verbatim尾。
# 关掉会让固定开销 + min-tail 逼近 soft 时 repair 选不出 active 摘要→永久全量→卡死。仅影响判定。
FLOPS_CONTEXT_COMPRESS_IGNORE_SYSTEM_OVERHEAD = True
# 压缩判定计量单位 = token（取代字符）。CJK 感知 chars→token 估算 + 图片 flat 常数 + 安全系数，
# 不在热路径跑真 tokenizer（同 claudecode/openclaw）。token 阈值由原字符阈值÷blended ratio≈3.1 折算保持节奏。
FLOPS_CONTEXT_COMPRESS_VERBATIM_MAX_TOKENS = 64_000
FLOPS_CONTEXT_COMPRESS_VERBATIM_HARD_MAX_TOKENS = 80_000
FLOPS_CONTEXT_COMPRESS_VERBATIM_MIN_TAIL_TOKENS = 20_000
FLOPS_CONTEXT_COMPRESS_VERBATIM_MIN_TOKENS = 0
FLOPS_TOK_CJK_CHARS_PER_TOKEN = 1.5
FLOPS_TOK_LATIN_CHARS_PER_TOKEN = 4.0
FLOPS_TOK_IMAGE_TOKENS = 1500
FLOPS_TOK_SAFETY_MARGIN = 1.25
FLOPS_TOK_GLOBAL_CALIBRATION = 1.0   # 手调纠偏；按对话真实 usage 自动校准为后续增量

# POST /api/file_to_url：单文件最大字节数；并发上传同时进入 COS 线程池的最大协程数（见 server.py）
# 下面两个值与 server.py 里的内置兜底完全一致，改这里才会真正生效
FILE_TO_URL_MAX_BYTES = 2 * 1024 * 1024 * 1024
FILE_TO_URL_MAX_CONCURRENT = 8

# --------------------
# 思考 / Reasoning：让模型在出正文前先做一段链式推理；后端把过程实时流给前端展示
# --------------------
# 全局默认档位（litellm 统一 reasoning_effort，按供应商自动翻译为各自的 thinking 配置）：
# - "low" / "medium" / "high"：开启对应档位
# - "none"：关闭
# 不支持思考的模型（如 GPT-4o-mini）会被供应商忽略此参数，无副作用。
# FLOPS_THINKING_DEFAULT_EFFORT = "medium"

# 按模型 id 单独覆盖；键为 AVAILABLE_LITELLM_MODEL_MAP 的值（如 "openrouter/anthropic/claude-opus-4.5"）
# FLOPS_THINKING_PER_MODEL = {
#     "openrouter/openai/gpt-4o-mini": "none",
#     "openrouter/anthropic/claude-opus-4.5": "high",
# }

# 工具结果软裁剪（L1）：仅改写发给主模型与压缩摘要模型的 tool 文本；Redis/UI 仍为全文
# FLOPS_TOOL_SOFT_TRIM_ENABLED = True
# FLOPS_TOOL_SOFT_TRIM_MAX_CHARS = 4000   # 超过此长度才裁剪；总输出约在此量级内
# FLOPS_TOOL_SOFT_TRIM_HEAD_CHARS = 1500  # 保留开头字符数
# FLOPS_TOOL_SOFT_TRIM_TAIL_CHARS = 1500  # 保留结尾字符数

# 读时投影分级（进 LLM 那一刻才生效；存储不动）。counter 与 builder 共用同一张 tier 表对齐。
# tool 结果按距尾部的 tool 条数分档：full（最近 N 条，大预算）/ std（标准 4000）/ stub（够老→一行占位）。
# 图片只保留投影里最近 K 张为活图，更早的换文本占位。关闭分级把 GRADING 设 False（退回统一 4000）。
# FLOPS_CONTEXT_PROJ_RECENCY_GRADING = True
# FLOPS_CONTEXT_PROJ_RECENT_TOOL_FULL_COUNT = 3       # 最近 N 条 tool 结果走大预算档
# FLOPS_CONTEXT_PROJ_RECENT_TOOL_MAX_CHARS = 16000    # full 档软裁预算（须 ≥ 标准 4000）
# FLOPS_CONTEXT_PROJ_TOOL_STUB_AFTER_COUNT = 24       # 尾部第 N 条之后的 tool 结果降为占位；0 关闭 stub
# FLOPS_CONTEXT_PROJ_TOOL_STUB_MIN_CHARS = 400        # 原文短于此值不占位、原样保留
# FLOPS_CONTEXT_PROJ_RECENT_IMAGE_KEEP = 2            # 保留为活图的最近图片张数；负值=不处理

# --------------------
# 火山引擎 豆包流式语音识别 2.0 — 实时听写中转（WS /api/ws/asr）
# --------------------
# 推荐（新版豆包语音控制台 https://console.volcengine.com/speech/new）：
# 在对应项目下开通「豆包流式语音识别模型 2.0」并创建 API Key，填到 VOLC_ASR_API_KEY（走 X-Api-Key 头）。
# 配置了 VOLC_ASR_API_KEY 时，日常运行只使用新鉴权，不会发送旧双凭据请求头。
# VOLC_ASR_API_KEY = "你的新版 API Key"
# 紧急回滚用旧版双凭据（旧版控制台 https://console.volcengine.com/speech/app）：
# 仅在 VOLC_ASR_API_KEY 未设置时回退生效；切换新 Key 后建议保留原值作为应急回滚。
# VOLC_ASR_APP_KEY = "你的APP ID"
# VOLC_ASR_ACCESS_KEY = "你的Access Token"
# 资源 ID（默认 2.0 小时版；1.0 为 volc.bigasr.sauc.duration，并发版 .concurrent）
# VOLC_ASR_RESOURCE_ID = "volc.seedasr.sauc.duration"
# 端点（默认双向流式优化版，支持二遍识别 enable_nonstream，准确率更高；
#       换 .../bigmodel 为逐包回包的低延迟版）
# VOLC_ASR_WS_URL = "wss://openspeech.bytedance.com/api/v3/sauc/bigmodel_async"
# 热词（可选，列表或逗号分隔字符串；双向流式上限 100 tokens）
# VOLC_ASR_HOTWORDS = ["Flops", "FlowDoc", "FlowTask"]

# --------------------
# 火山引擎 豆包 语音合成大模型 2.0 — 双向流式 TTS 中转（WS /api/ws/tts）
# --------------------
# 优先使用 VOLC_TTS_API_KEY（新版 X-Api-Key）；若未单独设置 VOLC_TTS_*，则自动复用上面的 VOLC_ASR_API_KEY。
# 需确保 API Key 所在项目下已开通「豆包语音合成模型 2.0（seed-tts-2.0）」及音色 A/B：
#   音色 A：zh_female_cancan_uranus_bigtts（默认） / 音色 B：zh_male_m191_uranus_bigtts
# 若仅 ASR 先切新版、TTS 需暂留旧账号，可显式设置 VOLC_TTS_APP_KEY / VOLC_TTS_ACCESS_KEY 而不设 VOLC_TTS_API_KEY。
# VOLC_TTS_API_KEY = "你的新版 API Key（与 ASR 同项目时可留空自动复用）"
# VOLC_TTS_APP_KEY = "你的旧版 APP ID（紧急回滚 / 分阶段迁移用）"
# VOLC_TTS_ACCESS_KEY = "你的旧版 Access Token（紧急回滚 / 分阶段迁移用）"
# 资源 ID（业务入口由 voices.py 强制对齐豆包 2.0：seed-tts-2.0）
# VOLC_TTS_RESOURCE_ID = "seed-tts-2.0"
# 端点
# VOLC_TTS_WS_URL = "wss://openspeech.bytedance.com/api/v3/tts/bidirection"
# 输出音频（前端按 ready 消息里的 sample_rate/format 播放）
# VOLC_TTS_FORMAT = "pcm"            # pcm(raw s16le,流式播放最省事) / mp3 / ogg_opus
# VOLC_TTS_SAMPLE_RATE = 24000
# VOLC_TTS_SPEECH_RATE = 0          # 语速 [-50,100]
# VOLC_TTS_LOUDNESS_RATE = 0        # 音量 [-50,100]

# --------------------
# APNs（Apple Push Notification service）— iOS 后台/锁屏推送
# --------------------
# 私钥（.p8，从 Apple Developer 「Keys」生成的 APNs Auth Key），与 firebase JSON 同放 backend/secrets/。
# Key ID = 文件名 AuthKey_<KEYID>.p8；Team ID 在 Apple Developer 账号右上角；Bundle ID 与 iOS 工程一致。
# 前三项留空 = 未配置：构造 APNs 配置时因密钥文件不存在而报错、推送功能跳过，其余功能不受影响。
# 真实值示例：APNS_AUTH_KEY_PATH = os.path.join("backend", "secrets", "AuthKey_XXXXXXXXXX.p8")
APNS_AUTH_KEY_PATH = ""
APNS_KEY_ID = ""
APNS_TEAM_ID = ""
APNS_BUNDLE_ID = "com.xenotech.FlopsMobile"
# 仅作显示参考；实际下发按每条 device token 自带的 env 路由（sandbox / production）
APNS_USE_SANDBOX = True


# --------------------
# GitHub OAuth（授权流，可选；与手动 PAT 输入并存）
# 在 GitHub → Settings → Developer settings → OAuth Apps（或 GitHub App）注册后获取。
# Authorization callback URL 必须与 GITHUB_OAUTH_REDIRECT_URI 完全一致。
# 留空 = 未配置：OAuth start 端点返回 503，前端自动回退到手动 PAT。
# --------------------
# GITHUB_OAUTH_CLIENT_ID = "Iv1.xxxxxxxxxxxxxxxx"
# GITHUB_OAUTH_CLIENT_SECRET = "xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx"
# GITHUB_OAUTH_REDIRECT_URI = "https://flops.xenotech.studio/api/integrations/github/oauth/callback"
# GITHUB_OAUTH_SCOPE = "repo read:user"
# GITHUB_OAUTH_FRONTEND_URL = "https://flops.xenotech.studio"

# --------------------
# Codex 模型目录 wire-schema 版本按 owner 局部覆盖（可选；未命中者使用内置默认 0.170.0）
# --------------------
# 仅填本地 config.py，不写入公开源码；值须为 x.y.z 三段版本号。
# CODEX_CATALOG_SCHEMA_VERSION_BY_OWNER = {"example-owner": "0.177.4"}
