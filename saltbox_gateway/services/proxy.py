import asyncio
import base64
import json
import re
import time
from collections import defaultdict
from collections.abc import AsyncIterator, Callable, Mapping
from typing import Annotated
from urllib.parse import quote

import httpx
from fastapi import Depends, Request, Response, UploadFile
from fastapi.responses import StreamingResponse
from redis.asyncio import Redis

from saltbox_gateway.config import SETTINGS, logger
from saltbox_gateway.dao.service_dao import ServiceDAO, get_service_dao
from saltbox_gateway.exceptions import (
    ApiProxyRequestException,
    ApiProxyRequestTimeoutException,
    NotEnoughPermissionsException,
    ProxyStaticFileException,
    ServiceDisabledException,
    ServiceEndpointNotFoundException,
    ServiceHasNoEndpointsException,
    ServiceHasNoHealthyInstancesException,
    ServiceHasNoInstancesException,
)
from saltbox_gateway.schemas import ProxyRequestData
from saltbox_gateway.utils.balancing_strategies import BalancingStrategy, balancing_strategy_factory
from saltbox_gateway.utils.httpx_client import HttpxClientSingletoneFactory
from saltbox_gateway.utils.opa_client import AsyncOpaClient
from saltbox_gateway.utils.redis_cache import BaseCache, CustomRedisCache
from saltbox_gateway.utils.redis_config import get_redis
from saltbox_sdk.discovery_client.schemas import OPAConfig, ServiceEndpoint, ServiceInstance, ServiceSchema
from saltbox_sdk.event_bus.schemas import AuditCategory, AuditResourceType, AuditSeverity, AuditStatus
from saltbox_sdk.fastapi_utils.dependencies import get_audit_publisher
from saltbox_sdk.fastapi_utils.middlewares import get_audit_ctx
from saltbox_sdk.utilities.audit import AuditEventPublisher, build_audit_event

REQUEST_BODY_METHODS = {'POST', 'PUT', 'PATCH', 'DELETE'}

HOP_BY_HOP_HEADERS = {
    'connection',
    'keep-alive',
    'proxy-authenticate',
    'proxy-authorization',
    'te',
    'trailers',
    'transfer-encoding',
    'upgrade',
}


def _filter_headers(headers: Mapping[str, str], excluded: set[str]) -> dict[str, str]:
    return {key: value for key, value in headers.items() if key.lower() not in excluded}


async def _iter_raw_and_close(response: httpx.Response) -> AsyncIterator[bytes]:
    try:
        async for chunk in response.aiter_raw():
            yield chunk
    finally:
        await response.aclose()


def build_client_response(response: httpx.Response) -> Response:
    if response.is_stream_consumed:
        return Response(
            content=response.content,
            status_code=response.status_code,
            headers=_filter_headers(response.headers, HOP_BY_HOP_HEADERS | {'content-length', 'content-encoding'}),
        )

    return StreamingResponse(
        _iter_raw_and_close(response),
        status_code=response.status_code,
        headers=_filter_headers(response.headers, HOP_BY_HOP_HEADERS),
    )


class ProxyService:
    def __init__(
        self,
        request: Request,
        dao: ServiceDAO,
        balancing_factory: Callable[[str], BalancingStrategy],
        opa_client: AsyncOpaClient,
        httpx_client: httpx.AsyncClient | None = None,
        cache: BaseCache | None = None,
        audit_publisher: AuditEventPublisher | None = None,
    ) -> None:
        self._request = request
        self._request_data = self._build_request_data(request)
        self._dao = dao
        self._balancing_factory = balancing_factory
        self._httpx_client = httpx_client or httpx.AsyncClient(timeout=SETTINGS.app.proxy_request_timeout)
        self._opa_client = opa_client
        self._cache = cache
        self._server_timing: dict[str, float] = {}
        self._audit_publisher = audit_publisher

    @staticmethod
    def _build_request_data(request: Request) -> ProxyRequestData:
        """Defer body consumption until the registered endpoint is known."""
        headers = dict(request.headers)
        if request.method not in REQUEST_BODY_METHODS:
            headers.pop('content-type', None)
            headers.pop('content-length', None)

        # Prepare query params with multiple values support
        vals_by_key: dict[str, list[str]] = defaultdict(list)
        for k, v in request.query_params.multi_items():
            vals_by_key[k].append(v)
        query_params = {k: vs[0] if len(vs) == 1 else vs for k, vs in vals_by_key.items()}

        return ProxyRequestData(
            method=request.method.upper(),
            path=request.url.path.strip('/'),
            query_params=query_params,
            headers=headers,
            user=request.state.user,
        )

    async def _prepare_request_body(self, endpoint: ServiceEndpoint) -> AsyncIterator[bytes] | None:
        request = self._request
        if request.method not in REQUEST_BODY_METHODS:
            return None
        data = self._request_data
        if endpoint.request_body_stream:
            # HTTPX frames the decoded ASGI chunks using Content-Length when available.
            data.headers = _filter_headers(data.headers, HOP_BY_HOP_HEADERS | {'trailer'})
            return request.stream()

        data.raw_body = await request.body()
        content_type = request.headers.get('content-type', '')
        if content_type.startswith('application/json'):
            try:
                data.body = json.loads(data.raw_body)
            except (ValueError, RecursionError):
                data.body = None
        elif content_type.startswith(('multipart/form-data', 'application/x-www-form-urlencoded')):
            try:
                form_data = await request.form()
                if content_type.startswith('multipart/form-data'):
                    data.body = {
                        'fields': {k: v for k, v in form_data.items() if not isinstance(v, UploadFile)},
                        'files': [
                            {'filename': file.filename, 'content_type': file.content_type, 'size': file.size}
                            for file in form_data.values()
                            if isinstance(file, UploadFile)
                        ],
                    }
                else:
                    data.body = dict(form_data.items())
            except Exception as e:
                logger.error('Error parsing form data: %s', e)
        return None

    @staticmethod
    def _build_service_url(instance: ServiceInstance, endpoint: ServiceEndpoint, path: str) -> str:
        full_path = path.strip('/')
        # Match the registered route without a redirect that would replay the upload.
        if full_path and endpoint.request_body_stream and endpoint.path.endswith('/'):
            full_path += '/'
        if instance.base_route:
            full_path = f'{instance.base_route.strip("/")}/{full_path}'
        return f'http://{instance.host}:{instance.port}/{full_path}'

    async def api_proxy(self, service_name: str, path: str) -> httpx.Response:
        endpoint: ServiceEndpoint | None
        service = await self._get_service(service_name)
        service_instance = await self._choose_healthy_instance(service)
        if not service_instance.endpoints:
            raise ServiceHasNoEndpointsException(service.name)

        if self._is_swagger_path(path, service_instance):
            endpoint = ServiceEndpoint(
                path=path,
                method=self._request_data.method,
                opa_config=OPAConfig(
                    action='swagger',
                    policy='public',
                ),
                cache_ttl=0,  # Disable caching for docs
            )
        else:
            endpoint = await self._get_endpoint(service_instance.endpoints, path)

        if not endpoint:
            raise ServiceEndpointNotFoundException(service.name, path)

        # TODO: refactor cache conditions
        if endpoint.cache_ttl > 0:
            cached_response = await self._get_response_from_cache()
            if cached_response:
                await self._publish_data_access_event(
                    response=cached_response,
                    service_name=service_name,
                    path=path,
                    endpoint_config=endpoint,
                    cache_hit=True,
                )
                return cached_response

        body_stream = await self._prepare_request_body(endpoint)
        await self._authorize_request(
            path=path,
            service_name=service_name,
            opa_config=endpoint.opa_config,
        )
        url = self._build_service_url(service_instance, endpoint, path)
        service_response = await self._get_response_from_service(url, body_stream)

        await self._publish_data_access_event(
            response=service_response,
            service_name=service_name,
            path=path,
            endpoint_config=endpoint,
            cache_hit=False,
        )

        if endpoint.cache_ttl > 0:
            await service_response.aread()
            if self._is_response_cachable(service_response):
                await self._add_response_to_cache(service_response, endpoint.cache_ttl)

        if self._server_timing:
            # TODO: refactor to use Server-Timing consistently across the app
            service_response.headers['Server-Timing'] = ', '.join(
                f'{k + "_" + service_name if k == "service" else k};dur={v}' for k, v in self._server_timing.items()
            )
        return service_response

    def _add_query_param(self, key: str, value: str) -> None:
        """Adds a query parameter, preserving multi-values."""
        qp = self._request_data.query_params
        if key in qp:
            if isinstance(qp[key], list):
                qp[key].append(value)
            else:
                qp[key] = [qp[key], value]
        else:
            qp[key] = value

    @staticmethod
    def _get_resource_type(policy: str) -> str:
        return policy.split('.')[1] if '.' in policy else AuditResourceType.UNKNOWN

    async def _publish_data_access_event(
        self,
        response: httpx.Response,
        service_name: str,
        path: str,
        endpoint_config: ServiceEndpoint,
        cache_hit: bool,
    ) -> None:
        if not self._audit_publisher:
            return
        if endpoint_config.opa_config.action == 'swagger':
            return

        status_code = response.status_code
        if status_code in (401, 403):
            status = AuditStatus.DENIED
        elif status_code >= 400:
            status = AuditStatus.FAILURE
        else:
            status = AuditStatus.SUCCESS
        # Temporary resource type definition with opa_config.policy like "core.collections.read" - collections
        opa_resource_type = (
            endpoint_config.opa_config.policy.split('.')[1]
            if '.' in endpoint_config.opa_config.policy
            else AuditResourceType.UNKNOWN
        )
        resource_type = [
            static_type for static_type in AuditResourceType if static_type.name.lower() == opa_resource_type
        ]
        logger.debug(f'OPA resource type: {opa_resource_type}, matched resource type: {resource_type}')

        event = build_audit_event(
            category=AuditCategory.DATA_ACCESS,
            action=endpoint_config.opa_config.action,
            status=status,
            resource_type=resource_type[0] if resource_type else AuditResourceType.UNKNOWN,
            resource_path=path,
            details={
                'http_method': self._request_data.method,
                'service_name': service_name,
                'status_code': status_code,
                'cache_hit': cache_hit,
            },
        )
        await self._audit_publisher.publish(event)

    async def _authorize_request(self, path: str, service_name: str, opa_config: OPAConfig) -> None:
        if not opa_config.policy or opa_config.policy == 'public':
            return

        opa_response_timer_start = time.perf_counter()
        input_data = await self._prepare_input_for_opa(service_name, path, action_name=opa_config.action)

        if opa_config.is_partial:
            opa_response = await self._opa_client.check_access(
                package=opa_config.policy,
                input=input_data,
                is_partial=True,
                unknowns=opa_config.unknowns or [],
                partial_query=opa_config.partial_query or 'allow == true',
                query_filter_format=opa_config.query_filter_format,
            )
        else:
            opa_response = await self._opa_client.check_access(
                package=opa_config.policy,
                input=input_data,
                is_partial=False,
            )

        if not opa_response.get('allow', False):
            if self._audit_publisher:
                event = build_audit_event(
                    category=AuditCategory.AUTHZ,
                    action=opa_config.action,
                    status=AuditStatus.DENIED,
                    resource_type=self._get_resource_type(opa_config.policy),
                    resource_path=path,
                    details={
                        'policy': opa_config.policy,
                        'policy_action': opa_config.action,
                        'decision': 'denied',
                        'query_filter': opa_response.get('query'),
                        'filter_applied': opa_response.get('query') is not None,
                        'http_method': self._request_data.method,
                        'service_name': service_name,
                    },
                )
                event.severity = AuditSeverity.HIGH
                await self._audit_publisher.publish(event)

            raise NotEnoughPermissionsException(service_name=service_name, path=path, action=opa_config.action)

        if opa_response.get('query') is not None:
            self._add_query_param('opa_query', json.dumps(opa_response['query']))

        opa_response_timer_end = time.perf_counter()
        self._server_timing['opa'] = round((opa_response_timer_end - opa_response_timer_start) * 1000, 2)

    def _is_swagger_path(self, path: str, instance: ServiceInstance) -> bool:
        """Check if the path is a Swagger or OpenAPI documentation path."""
        current_path = path.strip('/')
        if instance.docs_path and current_path.startswith(instance.docs_path.strip('/')):
            return True
        if instance.openapi_path and current_path.startswith(instance.openapi_path.strip('/')):
            return True
        return False

    async def _prepare_input_for_opa(self, service_name: str, path: str, action_name: str) -> dict:
        data = {
            'subject': self._request_data.user.model_dump(),
            'action': {
                'method': self._request_data.method,
                'name': action_name,
            },
            'resource': {
                'service_name': service_name,
                'path': path.strip('/').split('/'),
                'query_params': self._request_data.query_params,
                'body': self._request_data.body,
            },
        }
        return data

    def _is_response_cachable(self, response: httpx.Response) -> bool:
        if not self._request_data.is_cachable:
            return False
        if not response or not response.content:
            return False
        if response.status_code != 200:
            return False
        if 'Cache-Control' in response.headers and 'no-store' in response.headers['Cache-Control']:
            return False
        return True

    async def _add_response_to_cache(self, response: httpx.Response, ttl: int) -> None:
        if not self._cache:
            logger.warning('Cache is not configured, skipping caching response')
            return
        cache_data = {
            'status_code': response.status_code,
            'headers': dict(response.headers),
            'content': base64.b64encode(response.content).decode('ascii'),
        }
        await self._cache.set(self._request_data.cache_key, cache_data, ttl=ttl)

    async def _get_response_from_cache(self) -> httpx.Response | None:
        if not self._cache:
            logger.warning('Cache is not configured, skipping cache lookup')
            return None
        if not self._request_data.is_cachable:
            return None
        cached_response = await self._cache.get(self._request_data.cache_key)
        if cached_response:
            if isinstance(cached_response, (bytes, str)):
                if isinstance(cached_response, bytes):
                    cached_response = cached_response.decode('utf-8')
                try:
                    cached_response = json.loads(cached_response)
                except Exception as e:
                    logger.warning(f'Error parsing cached response: {e}')
                    return None
            raw_headers = (cached_response.get('headers') or {}) if isinstance(cached_response, dict) else {}
            headers = {k: v for k, v in raw_headers.items() if k.lower() not in HOP_BY_HOP_HEADERS | {'content-length'}}

            content_b64 = (cached_response or {}).get('content')
            try:
                content = base64.b64decode(content_b64) if content_b64 is not None else b''
            except Exception as e:
                logger.warning(f'Error decoding cached content: {e}')
                return None

            status_code = int((cached_response or {}).get('status_code', 200))
            return httpx.Response(
                status_code=status_code,
                headers=headers,
                content=content,
            )
        return None

    def _build_proxy_headers(self) -> dict:
        headers = self._request_data.headers.copy()
        user = self._request_data.user
        headers['X-User-Id'] = str(user.sub)
        headers['X-User-Name'] = quote(user.name)
        headers['X-User-Email'] = user.email
        headers['X-User-Email-Verified'] = str(user.email_verified)
        headers['X-User-Roles'] = ','.join(user.roles)
        headers['Via'] = self.append_via_header(headers.get('via'))

        audit_ctx = get_audit_ctx()
        correlation_id = audit_ctx.correlation_id if audit_ctx else None
        source_ip = audit_ctx.source_ip if audit_ctx else 'unknown'
        headers['X-User-Ip'] = source_ip if source_ip else 'unknown'
        if correlation_id:
            headers['X-Request-ID'] = correlation_id

        # TODO: Maybe we should send it through a header, not query param, to avoid issues with URL length?
        # Should be base64-encoded JSON
        # headers['X-OPA-Filter'] = json.dumps({'query': opa_response.get('query')})

        return headers

    async def _get_response_from_service(self, url: str, body_stream: AsyncIterator[bytes] | None) -> httpx.Response:
        service_response_timer_start = time.perf_counter()
        headers = self._build_proxy_headers()
        # An incoming ASGI stream cannot be replayed on retry or redirect.
        replayable = body_stream is None
        retries = (
            SETTINGS.app.proxy_retries
            if replayable and self._request_data.method in SETTINGS.app.proxy_retry_idempotent_methods
            else 0
        )
        backoff = SETTINGS.app.proxy_retry_backoff_base
        for attempt in range(retries + 1):
            request = self._httpx_client.build_request(
                self._request_data.method,
                url,
                headers=headers,
                params=self._request_data.query_params,
                content=body_stream if body_stream is not None else self._request_data.raw_body,
            )
            try:
                response = await self._httpx_client.send(request, stream=True, follow_redirects=replayable)
            except Exception as e:
                if attempt < retries:
                    await asyncio.sleep(backoff)
                    backoff *= 2
                    continue

                if isinstance(e, httpx.TimeoutException):
                    raise ApiProxyRequestTimeoutException(detail=str(e)) from e

                raise ApiProxyRequestException(detail=str(e)) from e

            if response.status_code in SETTINGS.app.proxy_retry_on_status and attempt < retries:
                await response.aclose()
                await asyncio.sleep(backoff)
                backoff *= 2
                continue
            break

        service_response_timer_end = time.perf_counter()
        self._server_timing['service'] = round((service_response_timer_end - service_response_timer_start) * 1000, 2)

        if not response.is_success:
            await response.aread()
            detail = 'Unknown error occurred while processing the request.'
            if response.content and response.headers.get('content-type', '').startswith('application/json'):
                try:
                    detail = response.json().get('detail', detail)
                except Exception as e:
                    logger.warning(f'Ошибка парсинга JSON из ответа сервиса: {e}')
            raise ApiProxyRequestException(
                detail=detail,
                status_code=response.status_code,
            )

        return response

    async def proxy_static_file(self, service_name: str, path: str) -> httpx.Response:
        service = await self._get_service(service_name)
        if not service.front_config.static_host:
            msg = f'Static host is not configured for service `{service.name}`.'
            raise ProxyStaticFileException(msg)
        url = f'{service.front_config.static_host}/{path.lstrip("/")}'

        logger.debug(f'Fetching static file from {url}')

        hdrs = {
            **self._request_data.headers,
            'via': self.append_via_header(self._request_data.headers.get('via')),
        }

        static_response = await self._httpx_client.get(
            url,
            headers=hdrs,
            params=self._request_data.query_params,
        )

        if static_response.is_error:
            raise ProxyStaticFileException(
                detail=f'Failed to fetch static file from `{url}`. Status code: {static_response.status_code}'
            )

        return static_response

    async def _get_service(self, service_name: str) -> ServiceSchema:
        service_data = await self._dao.get(service_name)

        service = ServiceSchema(**service_data.get('data', {}))

        if not service.enabled:
            raise ServiceDisabledException(service.name)

        if not service.instances:
            raise ServiceHasNoInstancesException(service.name)

        return service

    async def _choose_healthy_instance(self, service: ServiceSchema) -> ServiceInstance:
        healthy_instances = [inst for inst in service.instances if inst.healthy]

        if not healthy_instances:
            raise ServiceHasNoHealthyInstancesException(service.name)

        strategy = self._balancing_factory(service.load_balancing_strategy)

        return await strategy.choose(service.name, healthy_instances)

    @staticmethod
    def _path_to_regex(endpoint_path: str) -> re.Pattern:
        regex = re.sub(r'{[^/]+}', r'[^/]+', endpoint_path.strip('/'))
        return re.compile(f'^{regex}/?$')

    async def _get_endpoint(self, endpoints: list[ServiceEndpoint], path: str) -> ServiceEndpoint | None:
        request_path = path.strip('/')
        for endpoint in endpoints:
            if endpoint.method.lower() == self._request_data.method.lower():
                pattern = self._path_to_regex(endpoint.path)
                if pattern.match(request_path):
                    return endpoint

        return None

    async def check_resources_permissions(self, service_name: str, paths: list[str]) -> dict:
        result = {}
        for path in paths:
            endpoint = None
            service = await self._get_service(service_name)
            service_instance = await self._choose_healthy_instance(service)
            if not service_instance.endpoints:
                raise ServiceHasNoEndpointsException(service.name)

            endpoint = await self._get_endpoint(service_instance.endpoints, path)

            if not endpoint:
                raise ServiceEndpointNotFoundException(service.name, path)

            opa_config = endpoint.opa_config
            input_data = await self._prepare_input_for_opa(service_name, path, action_name=opa_config.action)
            opa_response = await self._opa_client.check_access(
                package=opa_config.policy,
                input=input_data,
                is_partial=False,
            )
            result[path] = opa_response

        return result

    @staticmethod
    def append_via_header(via: str | None) -> str:
        """
        Append Gateway to VIA header

        VIA HTTP header describes porxies chain in form of list:
        '[proto/]proto_ver host, [proto/]proto_ver host...'
        """
        new_val = '1.1 gateway'  # Proto version MUST be changed with client proto version
        if not via:
            return new_val
        return f'{via}, {new_val}'


async def get_proxy_service(
    request: Request,
    dao: Annotated[ServiceDAO, Depends(get_service_dao)],
    redis_client: Annotated[Redis, Depends(get_redis)],
    audit_publisher: Annotated[AuditEventPublisher | None, Depends(get_audit_publisher)],
) -> ProxyService:
    httpx_client = HttpxClientSingletoneFactory.get_instance()
    balancing_factory = balancing_strategy_factory(redis_client)
    cache = CustomRedisCache(redis_client=redis_client, namespace='gate_cache')
    opa_client = AsyncOpaClient(url=SETTINGS.app.opa_url, client=httpx_client)
    return ProxyService(
        request=request,
        dao=dao,
        balancing_factory=balancing_factory,
        httpx_client=httpx_client,
        opa_client=opa_client,
        cache=cache,
        audit_publisher=audit_publisher,
    )
