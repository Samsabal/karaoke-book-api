from pathlib import Path
from contextlib import asynccontextmanager
import os

from fastapi import FastAPI
from fastapi.responses import FileResponse, JSONResponse

from app.db import init_db
from app.api.libary import router as library_router
from app.api.dashboard import router as dashboard_router
from app.api.validation import router as validation_router
from app.api.catalog import router as catalog_router
from app.api.sync import router as sync_router
from app.security import AdminAuthenticationMiddleware
from app.services.readiness import check_production_startup, readiness_report


@asynccontextmanager
async def lifespan(app):
    environment = os.environ.get('KARAOKE_ENV', 'development')
    if environment == 'production':
        check_production_startup()
    elif environment == 'development':
        init_db()
    else:
        raise RuntimeError('KARAOKE_ENV must be development or production')
    yield


app = FastAPI(title="Karaoke Book API", lifespan=lifespan)
app.add_middleware(AdminAuthenticationMiddleware)

app.include_router(library_router, prefix="/api")
app.include_router(dashboard_router, prefix="/api")
app.include_router(validation_router, prefix="/api")
app.include_router(catalog_router, prefix="/api")
app.include_router(sync_router, prefix="/api")

STATIC_DIR = Path(__file__).parent / "static"


@app.get("/", include_in_schema=False)
def dashboard():
    return FileResponse(STATIC_DIR / "index.html")


@app.get("/health")
def health():
    return {
        "status": "ok",
        "service": "karaoke-book",
    }


@app.get('/api/readiness')
def readiness():
    report = readiness_report()
    return JSONResponse(report, status_code=200 if report['ready'] else 503,
                        headers={'Cache-Control': 'no-store'})
