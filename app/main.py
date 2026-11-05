import logging
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.config import MIN_SECRET_KEY_LENGTH, Settings, get_settings, is_placeholder_secret
from app.db import get_db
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
    if "*" in s.cors_list:
        logger.warning(
            "CORS_ORIGINS contains '*': every website may call this API from a browser. "
            "Set it to the exact frontend origin, e.g. https://panel.example.com."
        )
    if len(s.secret_key) < MIN_SECRET_KEY_LENGTH:
        logger.warning(
            "SECRET_KEY is shorter than %d characters: generate one with `openssl rand -hex 32`.", MIN_SECRET_KEY_LENGTH
        )
    if is_placeholder_secret(s.secret_key):
        # never log the key itself
        logger.warning(
            "SECRET_KEY looks like a placeholder from the documentation (.env.example): anyone can forge login "
            "tokens with it. Generate a real one with `openssl rand -hex 32`."
        )


@asynccontextmanager
async def lifespan(_: FastAPI):
    startup_warnings(get_settings())
    yield


def create_app(s: Settings | None = None) -> FastAPI:
    s = s or get_settings()
    docs = {} if s.docs_enabled else {"docs_url": None, "redoc_url": None, "openapi_url": None}
    application = FastAPI(
        title="FloraOS Panel API", version="0.1.0", dependencies=[Depends(enforce_key_scope)], lifespan=lifespan, **docs
    )
    application.add_middleware(
        CORSMiddleware,
        allow_origins=s.cors_list,
        allow_methods=["*"],
        allow_headers=["*"],
    )
    for r in (auth, staff, customers, inventory, orders, finance, dashboard):
        application.include_router(r.router, prefix="/api/v1")
    application.add_exception_handler(DomainError, domain_error)
    application.add_exception_handler(Exception, unhandled)
    application.add_api_route("/health", health, methods=["GET"])
    application.add_api_route("/health/ready", health_ready, methods=["GET"])
    return application


async def domain_error(_: Request, exc: DomainError):
    return JSONResponse(status_code=exc.status_code, content=exc.body())


async def unhandled(_: Request, exc: Exception):
    logger.exception("Unhandled error")
    return JSONResponse(status_code=500, content={"detail": "Internal server error"})


def health():
    """Liveness: constant, never touches the database (cheap enough for a frequent platform health check)."""
    return {"status": "ok"}


def health_ready(db: Session = Depends(get_db)):
    """Readiness: also proves the database answers a trivial query. 503 when it does not. The body and
    the log carry only the exception class: driver messages can contain host names or connection details."""
    try:
        db.execute(text("SELECT 1"))
    except Exception as exc:
        logger.error("Readiness check failed: database unreachable (%s)", type(exc).__name__)
        return JSONResponse(status_code=503, content={"status": "unavailable", "database": "error"})
    return {"status": "ok", "database": "ok"}


app = create_app()
