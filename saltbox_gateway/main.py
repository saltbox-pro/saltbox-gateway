import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from saltbox_gateway import __version__
from saltbox_gateway.config import APP_DESC, APP_NAME, SETTINGS, broker, logger
from saltbox_gateway.middlwares.authn import AuthMiddleware
from saltbox_gateway.routers.discovery_router import router as discovery_router
from saltbox_gateway.routers.permissions_router import router as permissions_router
from saltbox_gateway.routers.proxy_router import router as proxy_router
from saltbox_gateway.routers.static_proxy_router import router as static_proxy_router
from saltbox_gateway.routers.user_settings_router import router as settings_router
from saltbox_gateway.services.health_checker import get_health_checker_service
from saltbox_gateway.tmp_ws_proxy.router import ws_core_jobs_router, ws_core_policies_router, ws_core_tasks_router
from saltbox_gateway.utils.redis_cache import CustomRedisCache
from saltbox_gateway.utils.redis_config import close_redis_pool, get_redis_connection
from saltbox_sdk.exceptions import SaltBoxBaseException
from saltbox_sdk.fastapi_utils.custom_openapi import custom_openapi, patch_swagger_config
from saltbox_sdk.fastapi_utils.exception_handlers import custom_http_handler
from saltbox_sdk.fastapi_utils.middlewares import AuditContextMiddleware, ServerTimingMiddleware
from saltbox_sdk.fastapi_utils.promethes_metrics.exporter import PrometheusExporter
from saltbox_sdk.utilities.audit import AuditEventPublisher


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator:
    await broker.start()
    health_checker = get_health_checker_service()
    health_task = None
    if health_checker:
        logger.debug('Starting health checker service')
        health_task = asyncio.create_task(health_checker.start())
    else:
        logger.warning('Health checker service is not available')
    audit_publisher = AuditEventPublisher(broker=broker, max_concurrent=100)
    await audit_publisher.start()
    app.state.audit_publisher = audit_publisher

    yield

    if health_task:
        await health_checker.stop()
        health_task.cancel()
        try:
            await health_task
        except asyncio.CancelledError:
            pass
    await audit_publisher.stop()
    await broker.stop()
    # Clean up redis cache
    await CustomRedisCache.clear_cache(get_redis_connection())
    # Close the Redis connection pool
    await close_redis_pool()


app_config: dict[str, Any] = {
    'title': APP_NAME,
    'lifespan': lifespan,
    'version': __version__,
    'description': APP_DESC,
    'docs_url': '/api/discovery/docs',
    'openapi_url': '/api/discovery/openapi.json',
    'swagger_ui_oauth2_redirect_url': '/api/discovery/docs/oauth2-redirect',
}

app_config = patch_swagger_config(app_config)


class _App(FastAPI):
    def openapi(self) -> dict[str, Any]:
        return custom_openapi(self, app_config)


app = _App(**app_config)

app.add_middleware(
    AuditContextMiddleware,
    service='gateway',
    gen_cor_id_if_missing=True,
    add_to_response=True,
)

app.add_middleware(
    AuthMiddleware,
    # Need add SETTINGS.app.base_url_root_path.rstrip('/') + uri in some cases
    excluded_paths=[uri for uri in [app.docs_url, app.openapi_url, app.swagger_ui_oauth2_redirect_url] if uri]
    + [rf'/api/{module}/(docs|openapi\.json|docs/oauth2-redirect)$' for module in SETTINGS.app.official_modules]
    + [r'/static/(.*)']
    + [r'/metrics']
    + [r'/api/discovery(?:/.*)?$']
    + [r'/api/core/system/[\w-]+/authorized_keys'],
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=SETTINGS.app.origins,
    allow_credentials=True,
    allow_methods=['*'],
    allow_headers=['*'],
)

app.add_middleware(ServerTimingMiddleware, service='fullproxy')


PrometheusExporter(app).expose_metrics()
app.add_exception_handler(SaltBoxBaseException, custom_http_handler)


app.include_router(settings_router)
app.include_router(permissions_router)
app.include_router(discovery_router)
app.include_router(proxy_router, include_in_schema=False)
app.include_router(static_proxy_router, include_in_schema=False)
app.include_router(ws_core_jobs_router, include_in_schema=False)
app.include_router(ws_core_tasks_router, include_in_schema=False)
app.include_router(ws_core_policies_router, include_in_schema=False)
