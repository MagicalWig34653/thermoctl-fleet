"""Request-level hardening for the agent API and the public surface (sim
findings 12, 13, 20-23): API docs switch, request body caps, a 4xx for
pathologically nested JSON, and a templated 404 for browsers under `/ui/`.

Kept out of `fleet/app.py` so each piece is testable on its own.
"""

from __future__ import annotations

import os
import re
from typing import Any
from urllib.parse import quote

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.exception_handlers import http_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from fleet.permissions import MISSING_PERMISSION_DETAIL
from protocol.zigbee_topology import MAX_REPORT_BYTES

API_DOCS_ENV = "FLEET_ENABLE_API_DOCS"
MAX_HEARTBEAT_BODY_ENV = "FLEET_MAX_HEARTBEAT_BODY_BYTES"
MAX_HEARTBEAT_BATCH_BODY_ENV = "FLEET_MAX_HEARTBEAT_BATCH_BODY_BYTES"

# A heartbeat is a few hundred bytes (a full per-device list stays far below
# 64 KiB); a catch-up batch holds at most 240 of them.
DEFAULT_MAX_HEARTBEAT_BODY_BYTES = 64 * 1024
DEFAULT_MAX_HEARTBEAT_BATCH_BODY_BYTES = 4 * 1024 * 1024
# Every other request body: forms and JSON documents. The largest are a log excerpt
# (256 KiB of text) and a maintenance result, both with room for JSON escapes.
DEFAULT_MAX_BODY_BYTES = 1024 * 1024
# These routes stream their body and enforce their own cap.
_UPLOAD_PATH = re.compile(r"/v1/(?:backups|external/backups|commands/[^/]+/bundle)")

_TRUTHY = {"1", "true", "yes", "on"}


def api_docs_enabled() -> bool:
    """`/docs`, `/redoc` and `/openapi.json` are off unless explicitly enabled."""

    return os.environ.get(API_DOCS_ENV, "").strip().lower() in _TRUTHY


def fastapi_docs_kwargs() -> dict[str, Any]:
    if api_docs_enabled():
        return {}
    return {"docs_url": None, "redoc_url": None, "openapi_url": None}


def _int_env(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    value = int(raw)
    if value <= 0:
        raise ValueError(f"{name} must be a positive number of bytes.")
    return value


_TOO_LARGE_PAGE = "Die Eingabe ist zu groß. Kürzen Sie den Text und senden Sie ihn erneut."


def _too_large(scope: Scope, limit: int) -> Response:
    """A browser gets a page for a form under `/ui/`, everything else JSON."""

    request = Request(scope)
    path = scope["path"]
    if path.startswith("/ui/") and "text/html" in request.headers.get("accept", ""):
        from fleet.ui_routes import templates

        context = {"message": _TOO_LARGE_PAGE, "back": _page_of(path)}
        return templates.TemplateResponse(request, "bad_request.html", context, status_code=413)
    return JSONResponse({"detail": f"Request body exceeds {limit} bytes."}, status_code=413)


class BodyLimitMiddleware:
    """Refuses a request body above the cap of its route with `413` -- by
    `Content-Length` first, then by counting the streamed bytes (a client may
    omit or lie about the header). Runs before routing and authentication.
    The body is buffered (at most the cap) and replayed; only the uploads
    pass through."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    def _limit_for(self, scope: Scope) -> int | None:
        if scope["type"] != "http":
            return None
        path = scope["path"]
        if scope["method"] == "POST":
            if _UPLOAD_PATH.fullmatch(path):
                return None
            if path == "/v1/heartbeat":
                return _int_env(MAX_HEARTBEAT_BODY_ENV, DEFAULT_MAX_HEARTBEAT_BODY_BYTES)
            if path == "/v1/heartbeats":
                return _int_env(
                    MAX_HEARTBEAT_BATCH_BODY_ENV, DEFAULT_MAX_HEARTBEAT_BATCH_BODY_BYTES
                )
            if path == "/v1/zigbee-topology":
                return MAX_REPORT_BYTES
        return DEFAULT_MAX_BODY_BYTES

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        limit = self._limit_for(scope)
        if limit is None:
            await self.app(scope, receive, send)
            return

        for name, value in scope["headers"]:
            if name == b"content-length":
                try:
                    declared = int(value)
                except ValueError:
                    break  # malformed: the byte count below decides
                if declared > limit:
                    await _too_large(scope, limit)(scope, receive, send)
                    return
                break

        chunks: list[bytes] = []
        total = 0
        while True:
            message = await receive()
            if message["type"] != "http.request":  # pragma: no cover -- disconnect
                await self.app(scope, receive, send)
                return
            body = message.get("body", b"")
            total += len(body)
            if total > limit:
                await _too_large(scope, limit)(scope, receive, send)
                return
            chunks.append(body)
            if not message.get("more_body", False):
                break

        replayed = False

        async def replay() -> Message:
            nonlocal replayed
            if not replayed:
                replayed = True
                return {"type": "http.request", "body": b"".join(chunks), "more_body": False}
            return await receive()  # only a disconnect is left

        await self.app(scope, replay, send)


def _recursion_error_handler(request: Request, exc: Exception) -> Response:
    return JSONResponse({"detail": "Request body is nested too deeply."}, status_code=422)


class UiRefusal(HTTPException):
    """A 400 whose `detail` is a German sentence for a person. The refusal page shows
    only these; any other detail is written for programs."""

    def __init__(self, detail: str) -> None:
        super().__init__(status_code=400, detail=detail)


_REFUSED = "Das passt nicht zum aktuellen Stand. Laden Sie die Seite neu."


def _page_of(path: str) -> str:
    """The page holding the form that posts to `path`."""

    parts = path.split("/")[2:]
    if parts[:1] == ["rollouts"] and len(parts) > 2:
        return f"/ui/rollouts/{quote(parts[1], safe='')}"
    if parts[:1] == ["apartments"] and len(parts) > 2:
        page = f"/ui/apartments/{quote(parts[1], safe='')}"
        return f"{page}/desired-state/edit" if parts[2] == "desired-state" else page
    if parts[:1] in (["account"], ["inventory"]):
        return f"/ui/{parts[0]}"
    return "/ui/"


async def _not_found_handler(request: Request, exc: Exception) -> Response:
    assert isinstance(exc, StarletteHTTPException)
    path = request.url.path
    wants_html = "text/html" in request.headers.get("accept", "")
    is_ui = path == "/ui" or path.startswith("/ui/")
    if exc.status_code == 403 and exc.detail == MISSING_PERMISSION_DETAIL and is_ui and wants_html:
        # F11: a missing UI permission is a plain-language page, not JSON.
        from fleet.ui_routes import templates

        # `require_ui_user` stored the session before the permission check
        # failed, so the page keeps the app frame (sidebar, account menu).
        session = getattr(request.state, "ui_session", None)
        context = (
            {"ui_session": session, "csrf_token": session.session.csrf_token} if session else {}
        )
        return templates.TemplateResponse(request, "forbidden.html", context, status_code=403)
    # Every UI 404, also "unknown apartment": after a removal, the back button
    # leads to the old address.
    if exc.status_code == 404 and is_ui and wants_html:
        # Imported here: `fleet.ui_routes` imports a lot, and this module
        # must stay importable on its own.
        from fleet.ui_routes import templates

        session = getattr(request.state, "ui_session", None)
        context = (
            {"ui_session": session, "csrf_token": session.session.csrf_token} if session else {}
        )
        return templates.TemplateResponse(request, "not_found.html", context, status_code=404)
    if exc.status_code == 400 and is_ui and wants_html:
        # A form sent past the browser's own checks: a sentence, not JSON.
        from fleet.ui_routes import templates

        session = getattr(request.state, "ui_session", None)
        context = {
            "message": exc.detail if isinstance(exc, UiRefusal) else _REFUSED,
            "back": _page_of(path),
        } | (
            {"ui_session": session, "csrf_token": session.session.csrf_token} if session else {}
        )
        return templates.TemplateResponse(request, "bad_request.html", context, status_code=400)
    return await http_exception_handler(request, exc)


def _validation_error_handler(request: Request, exc: Exception) -> Response:
    """422 without echoing the offending `input`: FastAPI's default puts it
    into the JSON body, which for a NaN/inf value cannot even be encoded
    (a 500 instead of a 422) and for a huge value echoes it back."""

    assert isinstance(exc, RequestValidationError)
    errors = [{"loc": list(e["loc"]), "msg": e["msg"], "type": e["type"]} for e in exc.errors()]
    return JSONResponse({"detail": errors}, status_code=422)


def install_error_handlers(app: FastAPI) -> None:
    app.add_exception_handler(RequestValidationError, _validation_error_handler)
    app.add_exception_handler(RecursionError, _recursion_error_handler)
    app.add_exception_handler(StarletteHTTPException, _not_found_handler)
