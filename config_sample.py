# 配置文件示例
# 复制此文件为 config.py 并填入真实的配置值

# OpenRouter API Key
LITELLM_OPENROUTER_API_KEY = "sk-xxx"

# MiniMax API Key（可选，用于可选模型列表中的 MiniMax M2 / M2.1 / M2.5 等）
# MINIMAX_API_KEY = "sk-xxx"

# Qwen 直连 DashScope API Key（可选，用于可选模型列表中的 Qwen Plus/Turbo/Max 直连）
# DASHSCOPE_API_KEY = "sk-xxx"

# BoundlessAI API Key（可选，用于可选模型列表中的 BoundlessAI 模型，见 docs/boundlessai-api.md）
# BOUNDLESSAI_API_KEY = "sk-xxx"

# FlowTaskServer 的 base URL（可选，默认 https://task.xenotech.studio）
# FLOWTASK_SERVER_URL = "https://task.xenotech.studio"

# --------------------
# FlowDoc（文档树 / 文档块工具、快照与 WS 代理）
# --------------------
# FlowDoc 后端地址，用于 get_doc_tree、start_doc_recording 及代理转发
FLOWDOC_API_BASE_URL = "https://doc.xenotech.studio"
# 可选：FlowDoc 认证头（如 "Bearer <token>"），未设时可由会话 flowdoc_auth_header 提供
# FLOWDOC_AUTH_HEADER = "Bearer xxx"

# 管理员用户 ID 列表（用于后台与发布相关接口权限校验）
# 真实部署请在本地的 `config.py`（gitignore）里配置
# 这里仅给出最小示例
ADMIN_USER_IDS = ("steven",)

# --------------------
# 网络代理（搜索、读页等网络工具默认走代理；腾讯云联网搜索 tencent-api 始终直连）
# --------------------
# 默认 http://127.0.0.1:7890（如本机 Clash）。设为 None 或 "" 则关闭代理、直连。
# PROXY_URL = "http://127.0.0.1:7890"

# --------------------
# 腾讯云 API 密钥（与 COS 上传、联网搜索 search_mode=tencent-api 共用）
# --------------------
# 不配置时，COS 与联网搜索会使用 user_system/cos_upload 中的默认密钥。若需单独配置可在此填写。
# TENCENT_SECRET_ID = "your-secret-id"
# TENCENT_SECRET_KEY = "your-secret-key"

# --------------------
# SerpAPI Key（search_mode=serpapi 时使用，支持 Google/Bing/DuckDuckGo 等）
# --------------------
# SERPAPI_API_KEY = "your-serpapi-key"

# --------------------
# Debug：记录每次发给 LLM 的原始请求
# --------------------
# 说明：
# - 开启后会在仓库根目录生成 llm_logs/ 文件夹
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
# FLOPS_CONTEXT_COMPRESS_ENABLED = True
# FLOPS_CONTEXT_COMPRESS_KEEP_LAST = 8       # 尾部保留条数（canonical messages）
# FLOPS_CONTEXT_COMPRESS_MIN_TOTAL = 20      # 至少多少条消息才考虑压缩
# FLOPS_CONTEXT_COMPRESS_MIN_NEW = 10        # 相对上次覆盖终点至少新增多少条才触发新一轮压缩
# 截断/重新生成后 active 失效时，从 context_summaries 里重选摘要：尾部明文条数 = len(messages)-covers_exclusive_end
# FLOPS_CONTEXT_COMPRESS_ROLLBACK_MIN_VERBATIM = 0   # 下限；0 表示用 max(KEEP_LAST, MIN_NEW)
# FLOPS_CONTEXT_COMPRESS_ROLLBACK_MAX_VERBATIM = 0   # 上限；0 表示自动 max(120, MIN_TOTAL*3, KEEP_LAST*10)

