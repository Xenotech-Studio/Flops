"""
腾讯云联网搜索 API（搜狗数据）封装。
与 multi_web_search_handler 返回格式一致：{"success": True, "results": [{"title", "url", "desc"}, ...]}。
鉴权使用腾讯云 API 密钥（SecretId/SecretKey），与 COS 等通用；需在控制台开通「联网搜索 API」。
"""
from __future__ import annotations

import json
import logging
from typing import Any

logger = logging.getLogger(__name__)

def tencent_web_search(
    queries: list[str],
    *,
    top_n: int = 10,
    secret_id: str | None = None,
    secret_key: str | None = None,
) -> dict[str, Any]:
    """
    调用腾讯云联网搜索 API（SearchPro），多查询依次请求后合并去重、按相关性取前 top_n 条。
    返回与 multi_web_search_handler 一致：{"success": True, "results": [{"title", "url", "desc"}, ...]} 或 {"success": False, "error": "..."}。
    密钥来源（按优先级）：传入参数 → config.TENCENT_SECRET_ID/SECRET_KEY → user_system.cos_upload.get_tencent_credentials()（与 COS 共用）。
    """
    secret_id = (secret_id or "").strip()
    secret_key = (secret_key or "").strip()
    if not secret_id or not secret_key:
        try:
            import config as _config
            secret_id = (secret_id or getattr(_config, "TENCENT_SECRET_ID", "") or "").strip()
            secret_key = (secret_key or getattr(_config, "TENCENT_SECRET_KEY", "") or "").strip()
        except Exception:
            pass
    if not secret_id or not secret_key:
        try:
            from user_system.cos_upload import get_tencent_credentials
            secret_id, secret_key = get_tencent_credentials()
        except Exception:
            pass
    if not (secret_id and secret_key):
        return {"success": False, "error": "未配置腾讯云 API 密钥（在 config.py 中配置 TENCENT_SECRET_ID / TENCENT_SECRET_KEY，或与 COS 共用 user_system）"}

    q_list = [str(q).strip() for q in (queries or []) if str(q).strip()]
    if not q_list:
        return {"success": False, "error": "queries 不能为空"}

    top_n = max(1, min(50, int(top_n)))

    try:
        from tencentcloud.common.credential import Credential
        from tencentcloud.common.exception.tencent_cloud_sdk_exception import TencentCloudSDKException
        from tencentcloud.wsa.v20250508 import wsa_client, models
    except ImportError as e:
        logger.warning("腾讯云 WSA SDK 未安装: %s", e)
        return {
            "success": False,
            "error": "未安装 tencentcloud-sdk-python-wsa，请执行: pip install tencentcloud-sdk-python-wsa",
        }

    cred = Credential(secret_id=secret_id, secret_key=secret_key)
    client = wsa_client.WsaClient(cred, "")

    all_results: list[dict[str, Any]] = []
    seen_urls: set[str] = set()

    for query in q_list:
        req = models.SearchProRequest()
        req.Query = query
        try:
            resp = client.SearchPro(req)
        except TencentCloudSDKException as e:
            logger.warning("腾讯云 SearchPro 请求失败 query=%s: %s", query[:50], e)
            continue
        if not getattr(resp, "Pages", None):
            continue
        for item in resp.Pages:
            if not isinstance(item, str):
                continue
            try:
                obj = json.loads(item)
            except json.JSONDecodeError:
                continue
            url = (obj.get("url") or "").strip()
            if not url or url in seen_urls:
                continue
            seen_urls.add(url)
            title = (obj.get("title") or "").strip()
            passage = (obj.get("passage") or "").strip()
            score = float(obj.get("score", 0)) if obj.get("score") is not None else 0.0
            all_results.append({"title": title, "url": url, "desc": passage, "_score": score})

    # 按 score 降序后取前 top_n
    all_results.sort(key=lambda x: x.get("_score", 0), reverse=True)
    results = [{"title": r["title"], "url": r["url"], "desc": r["desc"]} for r in all_results[:top_n]]
    return {"success": True, "results": results}
