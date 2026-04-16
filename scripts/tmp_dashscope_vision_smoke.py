#!/usr/bin/env python3
"""
临时：直连阿里云百炼 OpenAI 兼容 Chat Completions，测多模态（不经 Flops / agent）。

用法（在 Flops 仓库根或任意目录均可，需能访问公网）：
  export DASHSCOPE_API_KEY='sk-...'
  python3 scripts/tmp_dashscope_vision_smoke.py

可选环境变量：
  MODEL 默认 qwen-plus
  IMAGE_URL       默认下面示例 COS 图
  PROMPT          默认简短中文看图指令
  DASHSCOPE_COMPAT_BASE  默认 https://dashscope.aliyuncs.com/compatible-mode/v1
    国际区可试：https://dashscope-intl.aliyuncs.com/compatible-mode/v1
"""
from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.request

DEFAULT_IMAGE = (
    "https://flowtask-1302933783.cos.ap-guangzhou.myqcloud.com/IMG_3957.jpeg"
)


def main() -> None:
    key = (os.environ.get("DASHSCOPE_API_KEY") or "").strip()
    if not key:
        print("请设置环境变量 DASHSCOPE_API_KEY", file=sys.stderr)
        sys.exit(1)

    base = (
        os.environ.get("DASHSCOPE_COMPAT_BASE") or ""
    ).strip().rstrip("/") or "https://dashscope.aliyuncs.com/compatible-mode/v1"
    model = (os.environ.get("MODEL") or "qwen-plus").strip()
    image_url = (os.environ.get("IMAGE_URL") or DEFAULT_IMAGE).strip()
    prompt = (
        os.environ.get("PROMPT") or "请简要描述这张图片里有什么，中文回答，一两段即可。"
    ).strip()

    url = f"{base}/chat/completions"
    payload = {
        "model": model,
        "messages": [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": prompt},
                    {"type": "image_url", "image_url": {"url": image_url}},
                ],
            }
        ],
        "max_tokens": 1024,
    }

    req = urllib.request.Request(
        url,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {key}",
        },
        method="POST",
    )

    print(f"POST {url}", file=sys.stderr)
    print(f"model={model}", file=sys.stderr)
    print(f"image={image_url[:80]}...", file=sys.stderr)

    try:
        with urllib.request.urlopen(req, timeout=120) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as e:
        err_body = e.read().decode("utf-8", errors="replace")
        print(f"HTTP {e.code}\n{err_body}", file=sys.stderr)
        sys.exit(1)

    try:
        body = json.loads(raw)
    except json.JSONDecodeError:
        print(raw, file=sys.stderr)
        sys.exit(1)

    try:
        content = body["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError):
        print(json.dumps(body, ensure_ascii=False, indent=2))
        sys.exit(1)

    if isinstance(content, list):
        # 少数实现返回 content 为 part 列表
        text_parts = []
        for part in content:
            if isinstance(part, dict) and part.get("type") == "text":
                text_parts.append(part.get("text") or "")
        content = "\n".join(text_parts) or json.dumps(content, ensure_ascii=False)

    print(content)


if __name__ == "__main__":
    main()
