# app/main.py

import asyncio
import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.requests import Request

from app.body_limit import LimitRequestBody
import app.database as database
from app.config import settings
from app.database import init_db, close_db
from app import cron
from app.routes import v3
from app.services import alerts, breakers, push, wake_hold

# Status and our own messages only. No request bodies, no client IPs.
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)s  %(name)s  %(message)s",
)
logging.getLogger("uvicorn.access").disabled = True
logging.getLogger("uvicorn.access").propagate = False
# httpx logs every request URL at INFO, and an APNs URL contains the device's
# push token. Only warnings and errors from these libraries are kept.
for noisy in ("httpx", "httpcore", "hpack", "h2"):
    logging.getLogger(noisy).setLevel(logging.WARNING)

logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    logger.info("Starting AfterCare backend")
    await init_db()
    alerts.log_startup_state()
    breakers.reset_all()

    cleanup_task = None
    hold_task = None
    if settings.run_background_jobs:
        cleanup_task = asyncio.create_task(cron.run_cleanup())
        # The recipient hold (in memory only) runs only while its worker does.
        wake_hold.tracker.active = True
        hold_task = asyncio.create_task(wake_hold.run_worker())
        logger.info("Background jobs started")

    yield

    wake_hold.tracker.active = False
    tasks = [t for t in (cleanup_task, hold_task) if t]
    for task in tasks:
        task.cancel()
    # Let the jobs stop before the client and the pool they use are closed.
    await asyncio.gather(*tasks, return_exceptions=True)
    # A graceful stop (SIGTERM on a deploy) sends every held push at once, so a deploy loses
    # no buzz. Bounded by the push timeouts. The messages are in the tables either way.
    try:
        await wake_hold.send_held(wake_hold.tracker.drain())
    except Exception as exc:
        logger.error("Shutdown flush failed: %s", type(exc).__name__)
    wake_hold.tracker.clear()
    await push.close_apns_client()
    await close_db()
    logger.info("AfterCare backend stopped")


def app_kwargs(environment: str) -> dict:
    # In production the API schema is not public either, not just /docs.
    dev = environment == "development"
    return dict(
        title="AfterCare API",
        description="Anonymous STI exposure notification backend",
        version="1.0.0",
        docs_url="/docs" if dev else None,
        redoc_url=None,
        openapi_url="/openapi.json" if dev else None,
        lifespan=lifespan,
        # FastAPI's built-in OpenTelemetry records request bodies and exceptions.
        # All of it off, in every environment: no telemetry (CLAUDE.md), invariant 3.
        telemetry={
            "auto_configure": False,
            "tracing": False,
            "metrics": False,
            "logs": False,
            "operation_spans": False,
        },
    )


app = FastAPI(**app_kwargs(settings.environment))

app.include_router(v3.router, prefix="/v3")


@app.middleware("http")
async def strip_forwarded_client(request: Request, call_next):
    """
    Ignore client identity headers so application code cannot accidentally
    treat a forwarded IP as a user identifier. This does not change what the
    host's own router logs; that is a hosting setting to check (see Procfile).
    """
    headers = request.scope.get("headers")
    if headers is not None:
        request.scope["headers"] = [
            (k, v)
            for k, v in headers
            if k.lower() not in (b"x-forwarded-for", b"x-real-ip", b"forwarded")
        ]
    return await call_next(request)


_LOGGABLE_METHODS = {"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"}


class CatchUnexpectedErrors:
    """
    Stop any unexpected exception inside the app. It is never re-raised, so
    Starlette's ServerErrorMiddleware and uvicorn never log its message or
    traceback (an asyncpg error message can hold a stored hash). The only log
    line carries the method, the route template and the exception type name.
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        started = False

        async def tracking_send(message):
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
            await send(message)

        try:
            await self.app(scope, receive, tracking_send)
        except Exception as exc:
            method = scope.get("method")
            if method not in _LOGGABLE_METHODS:
                method = "OTHER"
            route = getattr(scope.get("route"), "path", None) or "unmatched"
            logger.error("Unhandled %s on %s %s", type(exc).__name__, method, route)
            # No route streams, and uvicorn's message for a cut-off response is fixed text.
            if not started:
                response = JSONResponse({"detail": "internal_error"}, status_code=500)
                await response(scope, receive, send)


# The last one added is outermost: the cap is added first so it sits inside
# CatchUnexpectedErrors and a bug in it is caught without a traceback.
app.add_middleware(LimitRequestBody)
app.add_middleware(CatchUnexpectedErrors)


# ctx keys that come from the schema or are counts, never from the input.
_SAFE_CTX_KEYS = {
    "min_length", "max_length", "expected_length", "actual_length", "field_type",
    "gt", "ge", "lt", "le",
    "multiple_of", "pattern", "expected", "allowed_lengths", "ordered",
}
# Types whose msg is fixed text of ours or of FastAPI.
_FIXED_MSG_TYPES = {"value_error", "json_invalid"}


def _clean_error(err: dict) -> dict:
    ctx = err.get("ctx") or {}
    msg = err.get("msg", "")
    if err.get("type") not in _FIXED_MSG_TYPES and not set(ctx) <= _SAFE_CTX_KEYS:
        # e.g. uuid_parsing quotes a character of the input in its message.
        msg = "Invalid value"
    return {"loc": err.get("loc", []), "type": err.get("type", ""), "msg": msg}


@app.exception_handler(RequestValidationError)
async def validation_handler(request: Request, exc: RequestValidationError):
    # Never log the body, and never echo input, ctx or url back.
    return JSONResponse(
        {"detail": [_clean_error(e) for e in exc.errors()]}, status_code=422
    )


HEALTH_TIMEOUT_SECONDS = 2.0


@app.get("/health")
async def health():
    try:
        # The timeout also covers waiting for a free connection from the pool.
        async with asyncio.timeout(HEALTH_TIMEOUT_SECONDS):
            async with database.pool.acquire() as conn:
                await conn.fetchval("SELECT 1")
    except Exception as exc:
        logger.error("Health check failed: %s", type(exc).__name__)
        return JSONResponse({"status": "unavailable"}, status_code=503)
    return {"status": "ok"}
