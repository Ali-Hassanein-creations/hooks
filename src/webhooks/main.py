import logging
import re
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import HTMLResponse
from sqlalchemy import text

from webhooks import deliveries, endpoints, events, logs, metrics
from webhooks.db import engine

log = logging.getLogger("webhooks.api")
_STATIC = Path(__file__).with_name("static")
# A client-supplied request id is echoed only if it looks like one; anything else is replaced.
_REQUEST_ID = re.compile(r"[A-Za-z0-9._-]{1,64}")
_DASHBOARD_CSP = "default-src 'self'; style-src 'self' 'unsafe-inline'; frame-ancestors 'none'"


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    logs.setup()  # here, not at import, so tests keep pytest's log capture
    yield


app = FastAPI(title="Webhook Delivery Platform", version="0.2.0", lifespan=lifespan)
for r in (endpoints.router, events.router, deliveries.router, metrics.router):
    app.include_router(r)


@app.middleware("http")
async def request_context(
    request: Request, call_next: Callable[[Request], Awaitable[Response]]
) -> Response:
    rid = request.headers.get("X-Request-ID", "")
    if not _REQUEST_ID.fullmatch(rid):
        rid = uuid.uuid4().hex
    token = logs.request_id.set(rid)
    start = time.perf_counter()
    try:
        response = await call_next(request)
        response.headers["X-Request-ID"] = rid
        fields = {
            "method": request.method,
            "path": request.url.path,  # never the query string or headers (API keys)
            "status": response.status_code,
            "duration_ms": int((time.perf_counter() - start) * 1000),
        }
        log.info("request", extra=fields)
        return response
    finally:
        logs.request_id.reset(token)


@app.get("/healthz")
async def healthz() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/readyz")
async def readyz() -> dict[str, str]:
    # Postgres is also the job queue, so one check covers both.
    try:
        async with engine.connect() as conn:
            await conn.execute(text("SELECT 1"))
    except Exception as exc:
        raise HTTPException(503, "database unavailable") from exc
    return {"status": "ready"}


@app.get("/dashboard", include_in_schema=False)
async def dashboard() -> HTMLResponse:
    html = (_STATIC / "dashboard.html").read_text(encoding="utf-8")
    return HTMLResponse(html, headers={"Content-Security-Policy": _DASHBOARD_CSP})


@app.get("/dashboard.js", include_in_schema=False)
async def dashboard_js() -> Response:
    js = (_STATIC / "dashboard.js").read_text(encoding="utf-8")
    return Response(js, media_type="text/javascript")
