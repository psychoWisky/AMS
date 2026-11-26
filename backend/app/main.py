from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from app.core.config import SIMULATOR_ENVIRONMENTS, settings
from app.core.sap.environment import verify_database_environment
from app.core.sap.gateways import assert_safe_gateway_configuration
from app.api.v1.router import api_router

# SAP: refuse to start with the payment simulator configured outside development/test, or an online gateway without an explicit expiry.
assert_safe_gateway_configuration()


@asynccontextmanager
async def lifespan(_app: FastAPI):
    # SAP: refuse to start when the database's own environment marker disagrees with ENVIRONMENT (see app.core.sap.environment).
    await verify_database_environment(require_marker=settings.ENVIRONMENT not in SIMULATOR_ENVIRONMENTS)
    yield


app = FastAPI(
    title="AVFU AMS – Academic Management System",
    version="1.0.0",
    docs_url="/docs",
    redoc_url="/redoc",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(api_router)


@app.get("/health")
async def health():
    return {"status": "ok", "service": "AMS"}
