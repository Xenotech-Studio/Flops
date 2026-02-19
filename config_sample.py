# 配置文件示例
# 复制此文件为 config.py 并填入真实的配置值

# OpenRouter API Key
LITELLM_OPENROUTER_API_KEY = "sk-xxx"

# 使用的模型名称
# DeepSeek 模型选项：
# - deepseek/deepseek-chat (推荐，通用聊天模型)
# - deepseek/deepseek-coder (代码专用)
# - deepseek/deepseek-reasoner (推理模型)
# - deepseek/deepseek-r1:free (免费推理模型)
LITELLM_MODEL = "deepseek/deepseek-chat"

# FlowTaskServer 的 base URL（可选，默认 https://task.xenotech.studio）
# FLOWTASK_SERVER_URL = "https://task.xenotech.studio"

# --------------------
# Debug：记录每次发给 LLM 的原始请求
# --------------------
# 说明：
# - 开启后会在仓库根目录生成 llm_logs/ 文件夹
# - 每次调用 LLM 会写一个独立 JSON 文件（包含 messages/tools 等），仅建议 debug 阶段使用
FLOPS_DEBUG_LLM_LOGS = False

# 单次日志中允许写入的最大字符数（仅对超长字符串截断，避免文件过大）
FLOPS_DEBUG_LLM_LOG_MAX_CHARS = 2_000_000

