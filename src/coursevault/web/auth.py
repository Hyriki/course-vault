"""Login sessions shared by the web and stream services.

A signed, HTTP-only cookie (Starlette SessionMiddleware) holds the username. Both services get the
same SESSION_SECRET from Secrets Manager, so a login on the web app also works for /stream/*.
"""
import os

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse
from starlette.middleware.sessions import SessionMiddleware


class NotLoggedIn(Exception):
    pass


def install(app: FastAPI):
    secret = os.environ.get("SESSION_SECRET")
    if not secret:
        if os.environ.get("COURSEVAULT_DEV") != "1":
            raise RuntimeError("SESSION_SECRET is not set")
        secret = "dev-only-secret"
    app.add_middleware(SessionMiddleware, secret_key=secret, session_cookie="cv_session",
                       max_age=14 * 24 * 3600, same_site="lax",
                       https_only=os.environ.get("COOKIE_SECURE", "1") == "1")

    @app.exception_handler(NotLoggedIn)
    async def _not_logged_in(request: Request, exc: NotLoggedIn):
        if request.url.path.startswith("/stream/") or request.method != "GET":
            return JSONResponse({"detail": "Not logged in"}, status_code=401)
        return RedirectResponse("/login", status_code=303)


def require_user(request: Request) -> str:
    user = request.session.get("user")
    if not user:
        raise NotLoggedIn()
    return user


def check_same_origin(request: Request):
    """Light CSRF guard for form posts: SameSite=Lax cookies plus an Origin check when the browser sends one."""
    origin = request.headers.get("origin")
    allowed = {request.headers.get("host", "")}
    for url in os.environ.get("PUBLIC_URL", "").split(","):  # CloudFront address and own domain, if any
        if url.strip():
            allowed.add(url.strip().split("://", 1)[-1].rstrip("/"))
    if origin and origin.split("://", 1)[-1] not in allowed:
        raise HTTPException(403, "Cross-site request refused")
