from collections.abc import Awaitable, Callable
from pathlib import Path

from fastapi import FastAPI, Request, Response
from fastapi.staticfiles import StaticFiles

from app.api import alerts, audit, auth, health, hooks, plans, runs, targets, ui
from app.config import get_settings
from app.errors import register_error_handlers, unexpected_error


def create_app() -> FastAPI:
    # No /docs or /openapi.json: the API is behind a token, and its schema shouldn't be served without one.
    app = FastAPI(title="sharpwire", docs_url=None, redoc_url=None, openapi_url=None)
    register_error_handlers(app)
    app.include_router(health.router)
    for module in (auth, targets, plans, runs, alerts, audit, hooks):
        app.include_router(module.router)
    app.include_router(alerts.router_changes)
    app.include_router(runs.router_changes)
    app.include_router(ui.router)
    app.mount("/static", StaticFiles(directory=Path(__file__).parent / "static"), name="static")

    https = get_settings().secure_cookies

    @app.middleware("http")
    async def security_headers(request: Request, call_next: Callable[[Request], Awaitable[Response]]) -> Response:
        try:
            response = await call_next(request)
        except Exception as exc:
            response = unexpected_error(request, exc)
        # The UI has no scripts and loads nothing from elsewhere; nothing may frame it.
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; script-src 'none'; frame-ancestors 'none'; form-action 'self'; base-uri 'none'"
        )
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "same-origin"
        # Pages hold CSRF tokens, diffs and exports: nothing but the stylesheet may stay in a cache or in history.
        if not request.url.path.startswith("/static/"):
            response.headers["Cache-Control"] = "no-store"
        if https:
            response.headers["Strict-Transport-Security"] = "max-age=31536000"
        return response

    return app


app = create_app()
