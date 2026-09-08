"""GET /api/transport/pubkey —— 客户端拉一次 forever 缓存的 transport 公钥。

返回格式跟 /api/srp/pubkey 对齐（同样 RSA PEM 在 pubkey_pem 字段）。密钥本体与加解密
在内核 ``flops_agent.crypto.transport``；这里只是把它暴露成 HTTP 端点。
"""
from __future__ import annotations

from typing import Dict

from fastapi import APIRouter, HTTPException

from flops_agent.crypto.transport import TransportError, public_key_pem

router = APIRouter()


@router.get("/api/transport/pubkey")
def get_transport_pubkey() -> Dict[str, str]:
    try:
        pem = public_key_pem()
    except TransportError as e:
        raise HTTPException(status_code=500, detail=str(e))
    return {"pubkey_pem": pem, "alg": "RSA-OAEP-SHA256"}
