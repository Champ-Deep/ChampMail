import asyncio
import logging

from fastapi import FastAPI
from fastapi.responses import JSONResponse
from sqlalchemy import text

from app.api.v1 import router as v1_router
from app.api.v1 import tracking
from app.config import get_settings
from app.db.postgres import async_session_maker
from app.db.redis import redis_client

log = logging.getLogger("champmail.ready")

get_settings()  # raises at import, so uvicorn exits, when production secrets are unset

app = FastAPI(title="ChampMail v3")
app.include_router(v1_router)
app.include_router(tracking.router)


@app.get("/healthz")
def healthz() -> dict:
    return {"status": "ok"}


@app.get("/readyz")
async def readyz():
    """For an uptime check: 503 while the database or Redis does not answer. /healthz only says the process is up."""
    try:
        async with asyncio.timeout(4):
            async with async_session_maker() as session:
                await session.execute(text("SELECT 1"))
            await (await redis_client._get_client()).ping()
    except Exception as exc:
        log.warning("not ready: %s", type(exc).__name__)
        return JSONResponse({"status": "unavailable"}, status_code=503)
    return {"status": "ok"}
