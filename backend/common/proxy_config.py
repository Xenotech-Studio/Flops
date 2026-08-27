"""
网络工具（搜索、读页）使用的 HTTP/浏览器代理。
默认 http://127.0.0.1:7890（如本机 Clash）；可在 config.py 中设置 PROXY_URL 覆盖或置空关闭。
腾讯云联网搜索（tencent-api）不走代理，直连。
百度、B 站等国内引擎不走代理，直连，避免 VPN 拖慢或断连。
"""
DEFAULT_PROXY_URL = "http://127.0.0.1:7890"

# 以下引擎为国内站点，一律不走代理
_NO_PROXY_ENGINES = frozenset({"baidu", "bilibili"})


def get_proxy_url(engine: str | None = None) -> str | None:
    """
    返回当前应使用的代理 URL，供 httpx / Playwright 使用。
    engine 为 baidu / bilibili 时强制直连（不走 VPN）；否则若配置为 None 或空字符串则返回 None（直连）。
    """
    if engine is not None and str(engine).strip().lower() in _NO_PROXY_ENGINES:
        return None
    try:
        import config as _config
        url = getattr(_config, "PROXY_URL", DEFAULT_PROXY_URL)
    except ImportError:
        url = DEFAULT_PROXY_URL
    if url is None or not str(url).strip():
        return None
    return str(url).strip()


def get_playwright_proxy(engine: str | None = None) -> dict | None:
    """Playwright 的 proxy 参数：None 表示直连，否则 {\"server\": url}。百度/B 站时强制直连。"""
    url = get_proxy_url(engine=engine)
    return {"server": url} if url else None


# 以下供应商走直连，不注入 HTTP(S)_PROXY 给 litellm —— 直连这些国内/亚太厂商更快且不会被
# 国际网关误判。OpenRouter / 等公共网关需要走代理才能不被区域锁。
LLM_DIRECT_PREFIXES = (
    "minimax/",
    "dashscope/",
    "deepseek/",
    "boundlessai/",
    "bailianplan/",  # 百炼订阅 Token Plan：国内 maas 域名，走代理会被劫持断连，必须直连
    "kimicode/",  # Kimi Code API（api.kimi.com）：国内 API，必须直连
    "zhipu/",  # 智谱 BigModel（open.bigmodel.cn）：国内 API，直连更快且不会被国际网关区域锁
    "zhipu-coding/",  # 智谱 Coding Plan（open.bigmodel.cn/coding）：同为国内 API，必须直连
    "flops/",  # Flops 资源节点网关 flops.xenotech.studio（自家域名，经本机 nginx）：直连 200、走 Clash 即 SSL eof，必须直连
)


def llm_model_needs_proxy(model_id: str) -> bool:
    """该 logical model_id 是否需要把 HTTP(S)_PROXY 注入进程环境。先剥 owner 再看 market 前缀。"""
    from llm_system.model_identity import market_id_of

    mid = market_id_of(str(model_id or "").strip())
    if not mid:
        return False
    return not any(mid.startswith(p) for p in LLM_DIRECT_PREFIXES)


class llm_proxy_env_for_model:
    """
    Context manager：在 ``with`` 块内为指定 logical model 配置 HTTP(S)_PROXY 环境变量，
    退出时还原。需要代理的供应商（OpenRouter 等）才注入；直连供应商不动环境。

    主对话路径与管理端能力测试**共用**此入口——proxy 分配规则集中在一处维护。

    用法::

        with llm_proxy_env_for_model("openrouter/anthropic/claude-haiku-4.5"):
            await litellm.acompletion(...)
    """

    _KEYS = ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy")

    def __init__(self, model_id: str):
        self._model_id = model_id
        self._saved: dict[str, str | None] = {}
        self._applied = False

    def __enter__(self) -> "llm_proxy_env_for_model":
        import os
        needs_proxy = llm_model_needs_proxy(self._model_id)
        proxy_url = get_proxy_url()
        if needs_proxy and proxy_url:
            # 需代理供应商（OpenRouter 等）：注入 HTTP(S)_PROXY，退出还原。
            for k in self._KEYS:
                self._saved[k] = os.environ.get(k)
                os.environ[k] = proxy_url
            self._applied = True
        elif not needs_proxy:
            # 直连供应商（DashScope / MiniMax / DeepSeek / flops 等）：主动清掉环境里已有的
            # HTTP(S)_PROXY，退出还原。用于嵌套在「需代理主模型」proxy 上下文里的直连旁路调用
            # ——如 read_image 恒走 DashScope 视觉模型：若继承外层 OpenRouter 代理会被 Clash
            # 劫持导致 SSL eof。正常无外层代理时此分支为空操作，不改变既有直连行为。
            _stripped = False
            for k in self._KEYS:
                if k in os.environ:
                    self._saved[k] = os.environ.get(k)
                    del os.environ[k]
                    _stripped = True
            if _stripped:
                self._applied = True
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        if not self._applied:
            return
        import os
        for k, v in self._saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self._applied = False
