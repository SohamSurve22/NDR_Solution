import os
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from starlette.responses import JSONResponse

from app.core.auth import CSRF_COOKIE, CUSTOMER_SESSION_COOKIE, SESSION_COOKIE
from app.core.database import engine
from app.api.auth import CSRF_EXEMPT_PATHS, csrf_token_valid, router as auth_router
from app.api.ndr_events import router as ndr_events_router
from app.api.messages import router as messages_router
from app.api.operator import router as operator_router
from app.api.demo import router as demo_router
from app.api.realtime import router as realtime_router
from app.api.eval import router as eval_router
from app.core.tms import get_tms_polling_config
from app.services.ndr_poller import NdrPollingWorker


@asynccontextmanager
async def lifespan(_app: FastAPI):
    worker: NdrPollingWorker | None = None
    polling_config = get_tms_polling_config()
    if polling_config.enabled and os.getenv("TMS_ADAPTER", "mock").strip().lower() == "real":
        worker = NdrPollingWorker()
        worker.start()
    try:
        yield
    finally:
        if worker is not None:
            worker.stop()


app = FastAPI(
    title="Dellivery NDR Rescue",
    description="AI-powered Non-Delivery Report recovery platform",
    version="0.1.0",
    lifespan=lifespan,
)

frontend_origins = [
    origin.strip()
    for origin in os.getenv(
        "FRONTEND_ORIGINS",
        "http://localhost:5173,http://127.0.0.1:5173",
    ).split(",")
    if origin.strip()
]
app.add_middleware(
    CORSMiddleware,
    allow_origins=frontend_origins,
    allow_credentials=True,
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type", "X-CSRF-Token", "X-TMS-Api-Key"],
)

_UNSAFE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}


@app.middleware("http")
async def csrf_protection(request, call_next):
    """Double-submit CSRF check for cookie-authenticated state-changing requests."""
    path = request.url.path
    if (
        request.method in _UNSAFE_METHODS
        and path not in CSRF_EXEMPT_PATHS
        and not path.startswith("/api/eval/")
        and (request.cookies.get(SESSION_COOKIE) or request.cookies.get(CUSTOMER_SESSION_COOKIE))
        and not csrf_token_valid(request)
    ):
        return JSONResponse(status_code=403, content={"detail": "CSRF token missing or invalid"})
    return await call_next(request)


app.include_router(auth_router)
app.include_router(ndr_events_router)
app.include_router(messages_router)
app.include_router(operator_router)
app.include_router(demo_router)
app.include_router(realtime_router)
app.include_router(eval_router)


@app.get("/")
async def root():
    return {
        "application": "Dellivery NDR Rescue",
        "status": "running"
    }


@app.get("/health")
async def health():
    return {"status": "healthy"}


@app.get("/health/database")
def database_health():
    try:
        with engine.connect() as connection:
            result = connection.execute(
                text("SELECT current_database(), current_user")
            )
            database, user = result.fetchone()

        return {
            "status": "connected",
            "database": database,
            "user": user
        }

    except SQLAlchemyError:
        raise HTTPException(
            status_code=503,
            detail="Database connection failed"
        )
