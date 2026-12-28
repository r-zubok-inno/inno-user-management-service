from fastapi import FastAPI
from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

from src.api.errors import register_exception_handlers
from src.api.impersonation import impersonation_audit_middleware
from src.api.lifespan import lifespan
from src.api.middleware import request_id_middleware
from src.api.openapi import install_openapi
from src.api.state import AppState
from src.api.v1.router import api_router
from src.core.config import Settings, get_settings


def create_app(state: AppState | None = None) -> FastAPI:
    """Run with `uvicorn --factory src.main:create_app`. Tests pass a prepared AppState."""
    settings: Settings = state.settings if state is not None else get_settings()
    app = FastAPI(
        title="Identity Service",
        openapi_url="/api/v1/openapi.json" if settings.docs_enabled else None,
        docs_url="/api/v1/docs" if settings.docs_enabled else None,
        redoc_url=None,
        lifespan=None if state is not None else lifespan,
    )
    if state is not None:
        app.state.app_state = state
    # Registered first = inner: the request id is already bound when the audit row is written.
    app.middleware("http")(impersonation_audit_middleware)
    app.middleware("http")(request_id_middleware)
    # Outermost: request.client must be the real client before any dependency or limiter reads it.
    app.add_middleware(ProxyHeadersMiddleware, trusted_hosts=settings.forwarded_allow_ips)
    register_exception_handlers(app)
    app.include_router(api_router, prefix="/api/v1")
    install_openapi(app)
    return app
