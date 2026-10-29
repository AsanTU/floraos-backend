import logging

from fastapi import Depends, FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from app.config import get_settings
from app.deps import enforce_key_scope
from app.routers import auth, customers, dashboard, finance, inventory, orders, staff
from app.services.errors import DomainError

logger = logging.getLogger("floraos")

app = FastAPI(title="FloraOS Panel API", version="0.1.0", dependencies=[Depends(enforce_key_scope)])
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
    return JSONResponse(status_code=exc.status_code, content={"detail": exc.message})


@app.exception_handler(Exception)
async def unhandled(_: Request, exc: Exception):
    logger.exception("Unhandled error")
    return JSONResponse(status_code=500, content={"detail": "Internal server error"})


@app.get("/health")
def health():
    return {"status": "ok"}
