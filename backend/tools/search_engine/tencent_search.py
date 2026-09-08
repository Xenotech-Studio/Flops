"""
腾讯云联网搜索 API（搜狗数据）封装。
与 multi_web_search_handler 返回格式一致：{"success": True, "results": [{"title", "url", "desc"}, ...]}。
鉴权使用腾讯云 API 密钥（SecretId/SecretKey），与 COS 等通用；需在控制台开通「联网搜索 API」。
"""
from __future__ import annotations

import json
import logging
from typing import Any, List, cast

logger = logging.getLogger(__name__)

# desc 截断：最多保留前 30 字，从第 30 字起向后找标点/空格作为截断点，结尾加省略号
_DESC_MAX_LEN = 30
_DESC_BREAK_CHARS = frozenset("。，、．,.;:!?；：！？\t\n\r ")


def _truncate_desc_at_break(s: str, max_len: int = _DESC_MAX_LEN) -> str:
    """保留前 max_len 字；超长则从 max_len 起向后找标点或空格截断，末尾加 …。"""
    s = (s or "").strip()
    if len(s) <= max_len:
        return s
    search_region = s[max_len : max_len + 15]  # 最多向后看 15 字
    for i, c in enumerate(search_region):
        if c in _DESC_BREAK_CHARS:
            return s[: max_len + i + 1] + "…"
    return s[:max_len] + "…"


def tencent_web_search(
    queries: list[str],
    *,
    results_per_query: int = 10,
    secret_id: str | None = None,
    secret_key: str | None = None,
) -> dict[str, Any]:
    """
    调用腾讯云联网搜索 API（SearchPro），多查询依次请求。
    每条 query 按 API 返回的 score 取前 results_per_query 条，合并后按 URL 去重返回。默认每条 10 条。
    返回与 multi_web_search_handler 一致：{"success": True, "results": [{"title", "url", "desc"}, ...]} 或 {"success": False, "error": "..."}。
    密钥来源（按优先级）：传入参数 → config.TENCENT_SECRET_ID/SECRET_KEY → flow_upload.get_tencent_credentials()（与 COS 共用）。
    """
    secret_id = (secret_id or "").strip()
    secret_key = (secret_key or "").strip()
    if not secret_id or not secret_key:
        try:
            import config as _config  # type: ignore
            secret_id = (secret_id or getattr(_config, "TENCENT_SECRET_ID", "") or "").strip()
            secret_key = (secret_key or getattr(_config, "TENCENT_SECRET_KEY", "") or "").strip()
        except Exception:
            pass
    if not secret_id or not secret_key:
        try:
            from flow_upload import get_tencent_credentials
            secret_id, secret_key = get_tencent_credentials()
        except Exception:
            pass
    if not (secret_id and secret_key):
        return {"success": False, "error": "未配置腾讯云 API 密钥（在 config.py 中配置 TENCENT_SECRET_ID / TENCENT_SECRET_KEY，或环境变量同名）"}

    q_list = [str(q).strip() for q in (queries or []) if str(q).strip()]
    if not q_list:
        return {"success": False, "error": "queries 不能为空"}

    results_per_query = max(1, min(50, int(results_per_query)))

    try:
        from tencentcloud.common.credential import Credential  # pyright: ignore[reportMissingTypeStubs]
        from tencentcloud.common.exception.tencent_cloud_sdk_exception import TencentCloudSDKException  # pyright: ignore[reportMissingTypeStubs]
        from tencentcloud.wsa.v20250508 import wsa_client, models  # pyright: ignore[reportMissingTypeStubs]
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
    results_by_query: dict[str, list[dict[str, Any]]] = {}

    for query in q_list:
        req = models.SearchProRequest()
        req.Query = query
        try:
            resp = client.SearchPro(req)  # pyright: ignore[reportUnknownMemberType] —— tencentcloud SDK 无类型 stub
        except TencentCloudSDKException as e:
            logger.warning("腾讯云 SearchPro 请求失败 query=%s: %s", query[:50], e)
            results_by_query[query] = []
            continue
        pages = getattr(resp, "Pages", None)
        if not pages:
            results_by_query[query] = []
            continue
        query_items: list[dict[str, Any]] = []
        for item in cast(List[Any], pages):
            if not isinstance(item, str):
                continue
            try:
                obj = json.loads(item)
            except json.JSONDecodeError:
                continue
            url = (obj.get("url") or "").strip()
            if not url:
                continue
            title = (obj.get("title") or "").strip()
            passage = (obj.get("passage") or "").strip()
            score = float(obj.get("score", 0)) if obj.get("score") is not None else 0.0
            query_items.append({"title": title, "url": url, "desc": _truncate_desc_at_break(passage), "_score": score})
        query_items.sort(key=lambda x: x.get("_score", 0), reverse=True)
        # 该 query 的直接结果（前 results_per_query 条，供前端按 query 展开；不提供给 Agent）
        direct = [{"title": r["title"], "url": r["url"], "desc": r["desc"]} for r in query_items[:results_per_query]]
        results_by_query[query] = direct
        taken = 0
        for r in query_items:
            if taken >= results_per_query:
                break
            url = r["url"]
            if url in seen_urls:
                continue
            seen_urls.add(url)
            all_results.append({"title": r["title"], "url": url, "desc": r["desc"]})
            taken += 1

    results = [{"title": r["title"], "url": r["url"], "desc": r["desc"]} for r in all_results]
    return {"success": True, "results": results, "results_by_query": results_by_query}
