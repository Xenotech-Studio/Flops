"""GitHub 直连集成工具包（/tools/github）。

服务端直连 GitHub REST API（httpx，非 gh CLI、非 MCP）。凭证走本包**独立**的
``credentials`` 仓库——与 ``llm_system.user_provider_keys``（LLM BYOK）完全隔离：
不同模块、不同 Redis 命名空间、AES-GCM 加密落库、独立端点、独立设置 UI。
"""
