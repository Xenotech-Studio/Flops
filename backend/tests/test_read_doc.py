#!/usr/bin/env python3
"""
测试 doc_read 工具：直接调用项目内的 doc_read_handler，获取文档 Markdown。

用法:
  python scripts/test_read_doc.py [doc_id]
  python scripts/test_read_doc.py b61184279820 --user steven   # 从 Redis 取 steven 的 token

环境变量（可选，优先从 config.py 读取）:
  FLOWDOC_API_BASE_URL  FlowDoc 前端地址
  REDIS_HOST / REDIS_PORT  覆盖 Redis 连接
"""
import argparse
import asyncio
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


async def main():
    parser = argparse.ArgumentParser(description="测试 doc_read：获取文档 Markdown")
    parser.add_argument("doc_id", nargs="?", default=os.getenv("DOC_ID", "b61184279820"))
    parser.add_argument("-u", "--user", metavar="USER", help="从 Redis 取该用户的 token（user_id 或 nickname，如 steven）")
    parser.add_argument("--headless", action="store_true", default=True, help="无头模式")
    parser.add_argument("--no-headless", dest="headless", action="store_false")
    parser.add_argument("--save-html", metavar="FILE", help="失败时保存页面 HTML 到文件")
    parser.add_argument("--timeout", type=int, default=60, help="超时秒数")
    args = parser.parse_args()

    # 配置：优先从 config.py 读取
    try:
        from config import FLOWDOC_API_BASE_URL as base_url
    except ImportError:
        base_url = os.getenv("FLOWDOC_API_BASE_URL", "")
    base_url = (base_url or "").strip()

    # Token：环境变量 或 从 Redis 直接取
    auth_header = os.getenv("FLOWDOC_AUTH_HEADER", "").strip()
    if args.user and not auth_header:
        from redis import Redis
        r = Redis(
            host=os.getenv("REDIS_HOST", "127.0.0.1"),
            port=int(os.getenv("REDIS_PORT", "6379")),
            db=7,
            decode_responses=False,
        )
        token_keys = r.keys(f"access_token:{args.user}:*")
        if not token_keys:
            for key in r.keys("user:*"):
                raw = r.get(key)
                if raw:
                    try:
                        info = json.loads(raw)
                        if info.get("nickname") == args.user:
                            token_keys = r.keys(f"access_token:{info.get('id')}:*")
                            break
                    except Exception:
                        pass
        if token_keys:
            token = token_keys[0].decode("utf-8").split(":")[-1]
            auth_header = f"Bearer {token}"
            print(f"已从 Redis 获取用户 {args.user} 的 token", file=sys.stderr)
        else:
            print(f"错误: 未找到用户 {args.user} 的 token", file=sys.stderr)
            sys.exit(1)
    elif not auth_header:
        auth_header = ""

    if not base_url:
        print("错误: 请设置 FLOWDOC_API_BASE_URL（config.py 或环境变量）", file=sys.stderr)
        sys.exit(1)

    # 直接调用项目内的 doc_read_handler
    from agent.tool_system.flowdoc.tools import doc_read_handler

    print(f"请求 doc_id={args.doc_id}", file=sys.stderr)
    result = await doc_read_handler(
        doc_id=args.doc_id,
        base_url=base_url,
        auth_header=auth_header,
        timeout_ms=args.timeout * 1000,
        headless=args.headless,
    )

    if args.save_html and not result.get("success"):
        try:
            from playwright.async_api import async_playwright
            url = f"{base_url.rstrip('/')}/tools_for_backend/export_doc?doc_id={args.doc_id}"
            if auth_header:
                token = auth_header.replace("Bearer ", "").strip()
                url += f"&access_token={token}"
            async with async_playwright() as p:
                browser = await p.chromium.launch(headless=True)
                page = await browser.new_page()
                await page.goto(url, wait_until="domcontentloaded", timeout=args.timeout * 1000)
                with open(args.save_html, "w", encoding="utf-8") as f:
                    f.write(await page.content())
                print(f"已保存页面 HTML 到 {args.save_html}", file=sys.stderr)
                await browser.close()
        except Exception as e:
            print(f"保存 HTML 失败: {e}", file=sys.stderr)

    if result.get("success"):
        print(result.get("markdown", ""))
    else:
        print(f"错误: {result.get('error', 'unknown')}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    asyncio.run(main())
