import logging
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from app.config import MIN_SECRET_KEY_LENGTH, Settings, get_settings
from app.deps import enforce_key_scope
from app.routers import auth, customers, dashboard, finance, inventory, orders, staff
from app.services.errors import DomainError

logger = logging.getLogger("floraos")


def startup_warnings(s: Settings) -> None:
    """Misconfiguration that is fine in dev but not in production. Warnings only, never fatal."""
    if s.registration_enabled:
        logger.warning(
            "Public registration is ENABLED (REGISTRATION_ENABLED=true): anyone can create a shop. "
            "Set REGISTRATION_ENABLED=false in production and use scripts.create_shop."
        )
    if len(s.secret_key) < MIN_SECRET_KEY_LENGTH:
        logger.warning(
            "SECRET_KEY is shorter than %d characters: generate one with `openssl rand -hex 32`.", MIN_SECRET_KEY_LENGTH
        )


@asynccontextmanager
async def lifespan(_: FastAPI):
    startup_warnings(get_settings())
    yield


app = FastAPI(
    title="FloraOS Panel API", version="0.1.0", dependencies=[Depends(enforce_key_scope)], lifespan=lifespan
)
app.add_middleware(
    CORSMiddleware,
    allow_origins=get_settings().cors_list,
    allow_methods=["*"],
    allow_headers=["*"],
)

for r in (auth, staff, customers, inventory, orders, finance, dashboard):
    app.include_router(r.router, prefix="/api/v1")


@app.exception_handler(DomainError)
async def domain_error(_: Request, exc: DomainError):
    return JSONResponse(status_code=exc.status_code, content=exc.body())


@app.exception_handler(Exception)
async def unhandled(_: Request, exc: Exception):
    logger.exception("Unhandled error")
    return JSONResponse(status_code=500, content={"detail": "Internal server error"})


@app.get("/health")
def health():
    return {"status": "ok"}
