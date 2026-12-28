import asyncio
from contextlib import asynccontextmanager, suppress

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from app.database import engine
from app.topups import router as topups_router
from app.webhooks import router as webhooks_router
from app.reconciliation import reconciliation_loop, router as reconciliation_router
from app.orders import router as orders_router


@asynccontextmanager
async def lifespan(app):
    task = asyncio.create_task(reconciliation_loop())
    yield
    task.cancel()
    with suppress(asyncio.CancelledError):
        await task


app = FastAPI(title="Сервис сверки платежей", lifespan=lifespan)
app.include_router(topups_router)
app.include_router(webhooks_router)
app.include_router(reconciliation_router)
app.include_router(orders_router)
app.mount("/static", StaticFiles(directory="static"), name="static")


@app.get("/")
def index():
    return FileResponse("static/index.html")


@app.get("/health/live")
def liveness():
    return {"status": "ok"}


@app.get("/health/ready")
def readiness():
    try:
        with engine.connect() as connection:
            connection.execute(text("SELECT 1"))
    except SQLAlchemyError as exc:
        raise HTTPException(status_code=503, detail="База данных недоступна") from exc
    return {"status": "ok", "database": "ok"}
