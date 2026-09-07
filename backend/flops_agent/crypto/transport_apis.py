"""GET /api/transport/pubkey —— 客户端拉一次 forever 缓存。

返回格式跟 /api/srp/pubkey 对齐（同样 RSA PEM 在 pubkey_pem 字段）。
"""

from __future__ import annotations

from fastapi import FastAPI, HTTPException

from .transport import TransportError, public_key_pem


def register_transport_apis(app: FastAPI) -> None:
    """在传入的 FastAPI app 上注册 transport 相关端点。"""

    @app.get("/api/transport/pubkey")
    def get_transport_pubkey():  # pyright: ignore[reportUnusedFunction] —— FastAPI 路由，经装饰器注册而非直接调用
        try:
            pem = public_key_pem()
        except TransportError as e:
            raise HTTPException(status_code=500, detail=str(e))
        return {"pubkey_pem": pem, "alg": "RSA-OAEP-SHA256"}


__all__ = ["register_transport_apis"]
