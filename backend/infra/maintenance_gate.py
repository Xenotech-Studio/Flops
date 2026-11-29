"""Request admission during account maintenance, including direct HTTP clients."""
from pathlib import Path
import stat

from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send


class AccountMaintenanceGate:
    def __init__(self, app: ASGIApp, marker: Path) -> None:
        self.app = app
        self.marker = marker

    def closed(self) -> bool:
        try:
            parent = self.marker.parent.lstat()
            if not stat.S_ISDIR(parent.st_mode) or stat.S_IMODE(parent.st_mode) != 0o700:
                return True
        except OSError:
            return True
        try:
            self.marker.lstat()
        except FileNotFoundError:
            return False
        except OSError:
            return True
        return True

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http":
            health = scope["method"] in ("GET", "HEAD") and scope["path"] == "/openapi.json"
            if not health and self.closed():
                response = JSONResponse(
                    {"detail": "Account maintenance in progress"},
                    status_code=503,
                    headers={"Retry-After": "60", "Cache-Control": "no-store"},
                )
                await response(scope, receive, send)
                return
        if scope["type"] == "websocket" and scope["path"] != "/api/ws/executor" and self.closed():
            await send({"type": "websocket.close", "code": 1013})
            return
        await self.app(scope, receive, send)
