"""Sync Orchestrator — vstupní bod aplikace.

Páry NAS1 ↔ NAS2: tlačítko Aktualizovat přeskenuje obě strany, porovnání a plán se
dopočítají samy a výstupem je skript pro přenos přes disk.
"""
from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from urllib.parse import urlsplit

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy import text

from app.apps.overview.routers import router as overview_router
from app.apps.pairs.routers import router as pairs_router
from app.apps.settings.routers import router as settings_router
from app.apps.pairs import db as pairs_db
from app.config import STATIC_DIR, settings
from app.db import DatabaseSetupError, get_engine, init_db
from app.scan.runner import recover_interrupted
from app.transfer import traffic
from app.transfer.runner import recover_interrupted as recover_interrupted_transfers
from app.transfer.runner import transfer_runner
from app.transfer.scheduler import scheduler

logging.basicConfig(
    level=getattr(logging, settings.log_level, logging.INFO),
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logging.getLogger("paramiko").setLevel(logging.WARNING)
logger = logging.getLogger("sync")


@asynccontextmanager
async def lifespan(_app: FastAPI):
    try:
        init_db()
    except DatabaseSetupError as e:
        logger.error("NELZE SPUSTIT: %s", e)
        raise SystemExit(1) from None
    interrupted = recover_interrupted()
    if interrupted:
        logger.warning("Po restartu označeno %d nedokončených skenů jako selhané.", interrupted)
    interrupted = recover_interrupted_transfers()
    if interrupted:
        logger.warning("Po restartu: %d přerušených přenosů se zařadilo zpět do fronty.", interrupted)
    fixed = pairs_db.rebuild_keys()
    if fixed:
        logger.info("Opraveny názvy %d souborů v uložených skenech.", fixed)
    try:
        filled = traffic.backfill()
        if filled:
            logger.info("Grafy: historie naplněna z posledních přenosů (%d souborů).", filled)
    except Exception:  # noqa: BLE001 — kvůli grafům nesmí aplikace nenaběhnout
        logger.exception("Grafy: historii se nepodařilo naplnit z posledních přenosů")
    scheduler.start()
    yield
    scheduler.stop()
    transfer_runner.save_all()


app = FastAPI(title=settings.app_name, docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)


def _foreign_origin(request: Request) -> bool:
    """Požadavek odeslala jiná stránka než tato aplikace (CSRF). Sec-Fetch-Site prohlížeč posílá jen přes
    HTTPS a na localhostu, jinak se porovná Origin s Host. Bez obou hlaviček (curl) se požadavek pustí."""
    site = request.headers.get("sec-fetch-site")
    if site:
        return site not in ("same-origin", "none")
    origin = request.headers.get("origin")
    if not origin:
        return False
    return urlsplit(origin).netloc not in (request.headers.get("host"), request.headers.get("x-forwarded-host"))


@app.middleware("http")
async def security_headers(request: Request, call_next):
    if request.method not in ("GET", "HEAD", "OPTIONS") and _foreign_origin(request):
        logger.warning("Odmítnut požadavek z jiné stránky: %s %s", request.method, request.url.path)
        response = PlainTextResponse("Požadavek přišel z jiné stránky, proto ho aplikace odmítla.", status_code=403)
    else:
        response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
    return response


app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

app.include_router(overview_router)
app.include_router(pairs_router)
app.include_router(settings_router)


@app.get("/health")
def health():
    """Healthcheck pro Docker i reverzní proxy — ověřuje i databázi."""
    try:
        with get_engine().connect() as conn:
            conn.execute(text("SELECT 1"))
        return {"status": "ok", "database": "connected"}
    except Exception:
        logger.exception("Health check: databáze nedostupná")
        return JSONResponse(status_code=503, content={"status": "error", "database": "disconnected"})
