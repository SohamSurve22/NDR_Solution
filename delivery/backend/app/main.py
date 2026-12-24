from fastapi import FastAPI, HTTPException
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from app.core.database import engine

app = FastAPI(
    title="Dellivery NDR Rescue",
    description="AI-powered Non-Delivery Report recovery platform",
    version="0.1.0"
)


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