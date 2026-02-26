"""
网络工具（搜索、读页）使用的 HTTP/浏览器代理。
默认 http://127.0.0.1:7890（如本机 Clash）；可在 config.py 中设置 PROXY_URL 覆盖或置空关闭。
腾讯云联网搜索（tencent-api）不走代理，直连。
"""
DEFAULT_PROXY_URL = "http://127.0.0.1:7890"


def get_proxy_url() -> str | None:
    """
    返回当前应使用的代理 URL，供 httpx / Playwright 使用。
    若配置为 None 或空字符串则返回 None（直连）。
    """
    try:
        import config as _config
        url = getattr(_config, "PROXY_URL", DEFAULT_PROXY_URL)
    except ImportError:
        url = DEFAULT_PROXY_URL
    if url is None or not str(url).strip():
        return None
    return str(url).strip()


def get_playwright_proxy() -> dict | None:
    """Playwright 的 proxy 参数：None 表示直连，否则 {\"server\": url}。"""
    url = get_proxy_url()
    return {"server": url} if url else None
