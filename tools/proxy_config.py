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
