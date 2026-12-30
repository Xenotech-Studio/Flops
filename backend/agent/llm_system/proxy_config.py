"""
网络工具（搜索、读页）使用的 HTTP/浏览器代理。
默认 http://127.0.0.1:7890（如本机 Clash）；可在 config.py 中设置 PROXY_URL 覆盖或置空关闭。
腾讯云联网搜索（tencent-api）不走代理，直连。
百度、B 站等国内引擎不走代理，直连，避免 VPN 拖慢或断连。
"""
from __future__ import annotations

from types import TracebackType
from typing import Any, Dict, Optional, Type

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


def get_playwright_proxy(engine: str | None = None) -> Dict[str, str] | None:
    """Playwright 的 proxy 参数：None 表示直连，否则 {\"server\": url}。百度/B 站时强制直连。"""
    url = get_proxy_url(engine=engine)
    return {"server": url} if url else None


# ── 按目标 URL 的直连/代理自动策略（fetch_url / fetch_url_rendered 共用）────────────
# 国内站走境外代理只会更慢，还常被网关按地域拒；自家域名同理（对齐下方 LLM_DIRECT_PREFIXES
# 里 flops/ 直连的先例）。转发代理更够不着 LAN / 本机，硬走一路 502。
# 按**域名后缀**匹配（host == s 或 host 以 "." + s 结尾），故 myqcloud.com 天然覆盖
# flowtask-1302933783.cos.ap-guangzhou.myqcloud.com 这种多级子域。
DIRECT_HOST_SUFFIXES = frozenset({
    # 云厂商 / 对象存储
    "myqcloud.com",
    "aliyuncs.com",
    "aliyun.com",
    "tencent.com",
    "qq.com",
    # 内容站
    "baidu.com",
    "bilibili.com",
    "zhihu.com",
    "csdn.net",
    "xiaohongshu.com",
    "douyin.com",
    "toutiao.com",
    "weibo.com",
    "163.com",
    "126.com",
    # 自家域名
    "xenotech.studio",
    "kiri-engine.com",
})


def is_direct_host(url_or_host: str) -> bool:
    """该 URL / 主机名在自动策略下是否直连：本机、内网、或命中 DIRECT_HOST_SUFFIXES。

    取不到主机名（相对路径、畸形 URL）时返回 True——没有主机就没有「境外目标」可言，
    让下游直接报错比先绕一圈代理更清楚。
    """
    import ipaddress
    from urllib.parse import urlsplit

    s = (url_or_host or "").strip()
    if not s:
        return True
    host = (urlsplit(s).hostname or "").strip().lower()
    if not host:
        # 没有 scheme 时 urlsplit 取不到 hostname，退化按裸主机名解析
        host = s.split("/")[0].split(":")[0].strip().lower()
    if not host:
        return True
    if host == "localhost" or host.endswith((".local", ".localhost")):
        return True
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        return ip.is_loopback or ip.is_private or ip.is_link_local
    return any(host == suffix or host.endswith("." + suffix) for suffix in DIRECT_HOST_SUFFIXES)


def resolve_proxy_url_for_url(
    url: str, *, use_proxy: bool | None = None, engine: str | None = None
) -> str | None:
    """按 use_proxy 三态解析某个目标 URL 该用的 httpx proxy。

    - None（默认）：自动——is_direct_host 命中则直连，否则走代理；
    - True：强制走代理，即使命中直连清单（未配置 PROXY_URL 时仍是直连，没得可走）；
    - False：强制直连。
    """
    if use_proxy is False:
        return None
    if use_proxy is True:
        return get_proxy_url(engine=engine)
    return None if is_direct_host(url) else get_proxy_url(engine=engine)


def resolve_playwright_proxy_for_url(
    url: str, *, use_proxy: bool | None = None, engine: str | None = None
) -> Dict[str, str] | None:
    """同 resolve_proxy_url_for_url，返回 Playwright 形态的 {"server": url} / None。"""
    u = resolve_proxy_url_for_url(url, use_proxy=use_proxy, engine=engine)
    return {"server": u} if u else None


def coerce_use_proxy(value: Any) -> bool | None:
    """把模型 / 客户端传来的 use_proxy 归一成 True / False / None（不填即自动）。

    LLM 常把布尔写成字符串（"true" / "false"），此处一并认掉；其它值一律当没填。
    """
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        v = value.strip().lower()
        if v in ("true", "1", "yes"):
            return True
        if v in ("false", "0", "no"):
            return False
    return None


# 以下供应商走直连，不注入 HTTP(S)_PROXY 给 litellm —— 直连这些国内/亚太厂商更快且不会被
# 国际网关误判。OpenRouter 等经 litellm 出网的国际网关需要注入 env 代理才能不被区域锁；
# siwc/ 与 openai/ 不经 litellm，由各自 Responses 后端用 httpx(proxy=get_proxy_url(), trust_env=False)
# 独立走代理，列在此处避免污染同一进程内的 HTTP(S)_PROXY 环境变量。
LLM_DIRECT_PREFIXES = (
    "suanli-guochan/",  # 同共绩 API base，key 分组独立
    "suanli/",  # 共绩算力国内 OpenAI 兼容 API
    "minimax/",
    "dashscope/",
    "deepseek/",
    "boundlessai/",
    "bailianplan/",  # 百炼订阅 Token Plan：国内 maas 域名，走代理会被劫持断连，必须直连
    "kimicode/",  # Kimi Code API（api.kimi.com）：国内 API，必须直连
    "zhipu/",  # 智谱 BigModel（open.bigmodel.cn）：国内 API，直连更快且不会被国际网关区域锁
    "zhipu-coding/",  # 智谱 Coding Plan（open.bigmodel.cn/coding）：同为国内 API，必须直连
    "compshare-coding/",  # 优云智算 Coding Plan（cp.compshare.cn）：国内 API，必须直连
    "compshare/",  # 优云智算 ModelVerse（api.modelverse.cn）：同为国内 API，必须直连
    "siwc/",  # Sign in with ChatGPT：这条请求不经 litellm（产品层 LLM seam 分流进 siwc_stream，
    #            进程内转 Responses），出网由 siwc_stream 自己的 httpx 显式带 proxy= 完成且
    #            trust_env=False。列在此处是为了不往 env 注入 HTTP(S)_PROXY —— 注了也不影响
    #            siwc 自己，但会污染同一 with 块里的其它调用。
    "openai/",  # OpenAI 官方 API（纯 BYOK）：固定走 openai_responses（Responses-only），出网由
    #             responses_backend 自己的 httpx 显式带 proxy=get_proxy_url() 且 trust_env=False；
    #             同 siwc/，列在此处避免往进程 env 注入 HTTP(S)_PROXY 污染并发调用。
    "gemini/",  # Google AI Studio Gemini Developer API（纯 BYOK）：固定走 gemini_native 原生 REST，
    #             出网由自身 httpx 显式带 proxy=get_proxy_url() 且 trust_env=False，不污染进程 env。
    "anthropic/",  # Anthropic Claude 官方 Messages API（纯 BYOK）：固定走 anthropic_messages 原生 REST，
    #                出网由自身 httpx 显式带 proxy=get_proxy_url() 且 trust_env=False，不污染进程 env。
    "xingchiapi/",  # 星驰 API（第三方中转，纯 BYOK）：固定走 xingchiapi_responses（Responses-only），出网由
    #                 responses_backend 自己的 httpx 显式按 resolve_use_proxy/get_proxy_url() 且 trust_env=False，
    #                 避免污染进程级 HTTP(S)_PROXY 环境变量（海外无 PROXY_URL 时自然直连）。
    "flops/",  # Flops 资源节点网关 flops.xenotech.studio（自家域名，经本机 nginx）：直连 200、走 Clash 即 SSL eof，必须直连
)


def llm_model_needs_proxy(model_id: str) -> bool:
    """该 logical model_id 是否需要把 HTTP(S)_PROXY 注入进程环境。先剥 owner 再看 market 前缀。"""
    from agent.llm_system.model_identity import market_id_of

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

    def __exit__(
        self,
        exc_type: Optional[Type[BaseException]],
        exc: Optional[BaseException],
        tb: Optional[TracebackType],
    ) -> None:
        if not self._applied:
            return
        import os
        for k, v in self._saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self._applied = False
