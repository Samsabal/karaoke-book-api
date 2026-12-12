"""Default-deny administrative HTTP Basic authentication for the whole app."""
import base64
import binascii
import os
from hmac import compare_digest

from starlette.responses import JSONResponse

PUBLIC_ROUTES = frozenset({("GET", "/api/catalog/songs"), ("GET", "/health")})


def admin_credentials_configured():
    username = os.environ.get("ADMIN_USERNAME")
    return bool(username and ":" not in username and os.environ.get("ADMIN_PASSWORD"))


class AdminAuthenticationMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] not in ("http", "websocket"):
            return await self.app(scope, receive, send)
        if scope["type"] == "http" and (scope["method"], scope["path"]) in PUBLIC_ROUTES:
            return await self.app(scope, receive, send)

        username = os.environ.get("ADMIN_USERNAME")
        password = os.environ.get("ADMIN_PASSWORD")
        configured = admin_credentials_configured()
        authorized = False
        if configured:
            headers = [value for key, value in scope.get("headers", []) if key.lower() == b"authorization"]
            if len(headers) == 1:
                try:
                    scheme, encoded = headers[0].split()
                    if scheme.lower() == b"basic":
                        supplied_user, supplied_password = base64.b64decode(encoded, validate=True).split(b":", 1)
                        # Evaluate both comparisons, even when the username is wrong.
                        user_matches = compare_digest(supplied_user, username.encode("utf-8"))
                        password_matches = compare_digest(supplied_password, password.encode("utf-8"))
                        authorized = user_matches & password_matches
                except (ValueError, binascii.Error):
                    pass
        if authorized:
            return await self.app(scope, receive, send)
        if scope["type"] == "websocket":
            return await send({"type": "websocket.close", "code": 1008})

        headers = {"Cache-Control": "no-store"}
        if configured:
            headers["WWW-Authenticate"] = 'Basic realm="Salon Tropica admin", charset="UTF-8"'
        response = JSONResponse(
            {"detail": "Invalid or missing administrator credentials" if configured
             else "Administrative access is not configured"},
            status_code=401 if configured else 503, headers=headers,
        )
        await response(scope, receive, send)
