#!/usr/bin/env python3
"""
只请求一次 DDG HTML 版，把返回的状态码和页面内容打印/保存，方便看「打开的页面为啥不行」。

用法（项目根目录）:
  python -m tools.search_engine.inspect_ddg_page
  python -m tools.search_engine.inspect_ddg_page "你好"
  python -m tools.search_engine.inspect_ddg_page "test"

使用与 engine_crawler 相同的：URL（html.duckduckgo.com/html）、User-Agent、代理（proxy_config）。
完整响应会保存到 ~/flops_ddg_inspect.html，可直接用浏览器打开查看。
"""
from __future__ import annotations

import os
import sys
import urllib.parse
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

def main() -> None:
    query = (sys.argv[1] if len(sys.argv) > 1 else "你好").strip()
    base = "https://html.duckduckgo.com/html"
    url = f"{base}?q={urllib.parse.quote_plus(query)}"

    try:
        from agent.llm_system.proxy_config import get_proxy_url
    except ImportError:
        def get_proxy_url(engine: str | None = None) -> str | None:
            return None

    ua = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    )
    proxy = get_proxy_url(engine="duckduckgo")
    print("URL:", url, file=sys.stderr)
    print("Proxy:", proxy or "(直连)", file=sys.stderr)
    print("-" * 60, file=sys.stderr)

    try:
        import httpx
    except ImportError:
        print("未安装 httpx，请 pip install httpx", file=sys.stderr)
        sys.exit(1)

    try:
        r = httpx.get(
            url,
            timeout=20,
            follow_redirects=True,
            headers={"User-Agent": ua},
            proxy=proxy,
            trust_env=False,  # 只认显式 proxy，不叠加进程 env
        )
    except Exception as e:
        print("请求异常:", e, file=sys.stderr)
        sys.exit(1)

    body = r.text or ""
    print("状态码:", r.status_code, file=sys.stderr)
    print("响应长度:", len(body), "字符", file=sys.stderr)
    print("最终 URL:", r.url, file=sys.stderr)
    print("-" * 60, file=sys.stderr)
    print("响应内容（前 2000 字）:", file=sys.stderr)
    print(body[:2000], file=sys.stderr)
    if len(body) > 2000:
        print("\n... (后续省略)", file=sys.stderr)

    out_path = os.path.expanduser("~/flops_ddg_inspect.html")
    try:
        with open(out_path, "w", encoding="utf-8") as f:
            f.write(body)
        print("\n完整响应已保存到:", out_path, file=sys.stderr)
    except Exception as e:
        print("\n保存失败:", e, file=sys.stderr)


if __name__ == "__main__":
    main()
