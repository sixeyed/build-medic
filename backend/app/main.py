"""FastAPI application.

The readiness contract is the one that matters most (see ``backend.md``):
``/readyz`` runs a real DB query and returns 200 only when Postgres is
reachable. Kubernetes uses it to gate traffic, and it is the primary signal the
build-medic reads when deciding whether a stack is healthy. It is honest by
design — a server that reports Ready while its DB is down would defeat the
whole exercise.
"""

import asyncio
import logging
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.db import Item, get_session, init_db, ping

# Honour the configured log level (LOG_LEVEL env → settings.log_level) for the
# app's own loggers. uvicorn configures its own handlers; this ensures the
# server/db loggers (e.g. the "/readyz not-ready" warnings) emit at that level.
logging.basicConfig(
    level=getattr(logging, settings.log_level.upper(), logging.INFO),
    format="%(asctime)s %(name)s %(levelname)s %(message)s",
)
log = logging.getLogger("server")

# Schema readiness. The DB often comes up AFTER the server (it is a separate
# pod), so table creation is retried in the background until it succeeds, and
# /readyz stays not-ready until then. A single best-effort attempt at startup
# would silently leave the schema missing if the DB was slow, so the server
# would report ready with no `items` table and fail writes with 500.
_schema_ready = False


async def _ensure_schema() -> None:
    global _schema_ready
    while not _schema_ready:
        try:
            await init_db()
            _schema_ready = True
            log.info("schema initialised")
        except Exception as exc:  # noqa: BLE001 — keep retrying until the DB is up
            log.warning("schema not ready yet (%s); retrying", exc)
            await asyncio.sleep(2)


@asynccontextmanager
async def lifespan(app: FastAPI):
    task = asyncio.create_task(_ensure_schema())
    yield
    task.cancel()


app = FastAPI(title="Build Medic demo server", lifespan=lifespan)


class ItemIn(BaseModel):
    name: str


class ItemOut(BaseModel):
    id: int
    name: str


@app.get("/healthz")
async def healthz() -> dict[str, str]:
    """Liveness — the process is up. No DB call."""
    return {"status": "ok"}


@app.get("/readyz")
async def readyz() -> JSONResponse:
    """Readiness — 200 only when Postgres is reachable AND the schema exists.

    Gating on the schema (not just `SELECT 1`) is what makes readiness honest:
    the build-medic and the tests rely on a Ready pod actually being able to
    serve writes.

    The DB ping is bounded by a short timeout and the failure is LOGGED so that
    an unreachable database (e.g. a server↔DB network partition) fails fast and
    loud — `/readyz` returns 503 with a clear reason instead of hanging until the
    kubelet probe deadline. That logged reason is the signal the build-medic
    reads to diagnose a database-connectivity fault.
    """
    if not _schema_ready:
        return JSONResponse(
            status_code=503,
            content={"status": "not-ready", "detail": "schema not initialised"},
        )
    try:
        await asyncio.wait_for(ping(), timeout=settings.readyz_db_timeout_s)
    except Exception as exc:  # noqa: BLE001 — any DB failure means not-ready
        detail = (
            "database unreachable (timeout)"
            if isinstance(exc, asyncio.TimeoutError)
            else f"database unreachable: {exc}"
        )
        log.warning("/readyz not-ready: %s", detail)
        return JSONResponse(status_code=503, content={"status": "not-ready", "detail": detail})
    return JSONResponse(status_code=200, content={"status": "ready"})


@app.get("/items", response_model=list[ItemOut])
async def list_items(session: AsyncSession = Depends(get_session)) -> list[Item]:
    result = await session.execute(select(Item).order_by(Item.id))
    return list(result.scalars().all())


@app.post("/items", response_model=ItemOut, status_code=201)
async def create_item(payload: ItemIn, session: AsyncSession = Depends(get_session)) -> Item:
    item = Item(name=payload.name)
    session.add(item)
    await session.commit()
    await session.refresh(item)
    return item


@app.get("/items/{item_id}", response_model=ItemOut)
async def get_item(item_id: int, session: AsyncSession = Depends(get_session)) -> Item:
    item = await session.get(Item, item_id)
    if item is None:
        raise HTTPException(status_code=404, detail="item not found")
    return item
