from collections.abc import AsyncIterator
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI, Request, Response

from saltbox_gateway.config import SETTINGS
from saltbox_gateway.dao.service_dao import ServiceDAO
from saltbox_gateway.routers.proxy_router import router
from saltbox_gateway.services.proxy import ProxyService, get_proxy_service
from saltbox_gateway.utils.balancing_strategies import RandomBalancingStrategy
from saltbox_gateway.utils.opa_client import AsyncOpaClient
from saltbox_sdk.db.schemas_base import User
from saltbox_sdk.exceptions import SaltBoxBaseException
from saltbox_sdk.fastapi_utils.exception_handlers import custom_http_handler

pytestmark = pytest.mark.anyio


@pytest.fixture
def endpoint() -> dict:
    return {
        'method': 'POST',
        'path': '/files/{file_id}',
        'opa_config': {'policy': 'core.files', 'action': 'upload'},
        'request_body_stream': True,
    }


@pytest.fixture
def opa() -> AsyncMock:
    client = AsyncMock(spec=AsyncOpaClient)
    client.check_access.return_value = {'allow': True}
    return client


@pytest.fixture
def audit_publisher() -> AsyncMock:
    return AsyncMock()


@pytest.fixture
def upstream() -> FastAPI:
    return FastAPI()


@pytest.fixture
async def gateway(
    endpoint: dict, opa: AsyncMock, upstream: FastAPI, audit_publisher: AsyncMock
) -> AsyncIterator[httpx.AsyncClient]:
    dao = AsyncMock(spec=ServiceDAO)
    dao.get.return_value = {
        'data': {
            'name': 'core',
            'title': 'Core',
            'description': '',
            'type': 'official',
            'vendor': 'Salt.Box',
            'front_config': {'url': '/static/core'},
            'instances': [{'id': '1', 'host': 'core', 'port': 80, 'healthy': True, 'endpoints': [endpoint]}],
        },
    }
    app = FastAPI()
    app.include_router(router)
    app.add_exception_handler(SaltBoxBaseException, custom_http_handler)

    async def proxy(request: Request) -> ProxyService:
        request.state.user = User(sub='u1')
        return ProxyService(
            request=request,
            dao=dao,
            balancing_factory=lambda _: RandomBalancingStrategy(),
            opa_client=opa,
            audit_publisher=audit_publisher,
            httpx_client=http_client,
        )

    app.dependency_overrides[get_proxy_service] = proxy
    async with (
        httpx.AsyncClient(transport=httpx.ASGITransport(app=upstream)) as http_client,
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://gateway') as client,
    ):
        yield client


@pytest.mark.parametrize('method', ['GET', 'OPTIONS'])
async def test_skips_body_for_methods_without_uploads(
    gateway: httpx.AsyncClient, endpoint: dict, upstream: FastAPI, method: str, audit_publisher: AsyncMock
) -> None:
    endpoint['method'] = method

    @upstream.api_route('/files/42', methods=[method])
    async def read(request: Request) -> Response:
        assert 'content-length' not in request.headers
        assert 'content-type' not in request.headers
        assert await request.body() == b''
        return Response(status_code=204)

    response = await gateway.request(
        method, '/api/core/files/42', content=b'ignored', headers={'content-type': 'text/plain'}
    )

    assert response.status_code == 204
    audit_publisher.publish.assert_not_awaited()


@pytest.mark.parametrize(
    ('method', 'path', 'action', 'expected'),
    [('GET', '/events/schema', 'get_schema', []), ('POST', '/events/list', 'audit.view', [('audit.view', 'events')])],
)
async def test_audit_log_access(
    gateway: httpx.AsyncClient,
    endpoint: dict,
    upstream: FastAPI,
    opa: AsyncMock,
    audit_publisher: AsyncMock,
    method: str,
    path: str,
    action: str,
    expected: list[tuple[str, str]],
) -> None:
    endpoint.update(
        method=method,
        path=path,
        opa_config={'policy': 'audit.events.read', 'action': action},
        request_body_stream=False,
    )

    @upstream.api_route(path, methods=[method])
    async def read() -> list:
        return []

    response = await gateway.request(method, f'/api/audit{path}')

    assert response.status_code == 200
    opa.check_access.assert_awaited_once()
    events = [call.args[0] for call in audit_publisher.publish.await_args_list]
    assert [(event.action, event.resource_type) for event in events] == expected


async def test_denied_audit_view(
    gateway: httpx.AsyncClient, endpoint: dict, opa: AsyncMock, audit_publisher: AsyncMock
) -> None:
    endpoint.update(
        path='/events/list',
        opa_config={'policy': 'audit.events.read', 'action': 'audit.view'},
        request_body_stream=False,
    )
    opa.check_access.return_value = {'allow': False}

    response = await gateway.post('/api/audit/events/list', json={})

    assert response.status_code == 403
    audit_publisher.publish.assert_awaited_once()
    event = audit_publisher.publish.await_args.args[0]
    assert event.action == 'audit.view'
    assert event.resource_type == 'events'
    assert event.category == 'authorization'
    assert event.status == 'denied'
    assert event.severity == 'high'
    assert event.details == {
        'policy': 'audit.events.read',
        'policy_action': 'audit.view',
        'decision': 'denied',
        'query_filter': None,
        'filter_applied': False,
        'http_method': 'POST',
        'service_name': 'audit',
    }


@pytest.mark.parametrize(
    ('code', 'status'), [(200, 'success'), (401, 'denied'), (403, 'denied'), (500, 'failure'), (307, None)]
)
async def test_service_response_audit(
    gateway: httpx.AsyncClient,
    endpoint: dict,
    upstream: FastAPI,
    audit_publisher: AsyncMock,
    code: int,
    status: str | None,
) -> None:
    endpoint['opa_config'] = {'policy': 'inventory.files', 'action': 'upload'}

    @upstream.post('/files/42')
    async def upload(response: Response) -> dict:
        response.status_code = code
        return {'detail': 'Service response'}

    response = await gateway.post('/api/inventory/files/42')

    assert response.status_code == code
    assert response.json()['detail'] == 'Service response'
    if status is None:
        audit_publisher.publish.assert_not_awaited()
        return

    audit_publisher.publish.assert_awaited_once()
    event = audit_publisher.publish.await_args.args[0]
    assert event.category == 'data_access'
    assert event.action == 'upload'
    assert event.resource_type == 'files'
    assert event.status == status
    if status == 'denied':
        assert event.severity == 'high'
    assert event.details['status_code'] == code


@pytest.mark.parametrize('method', ['POST', 'PUT', 'PATCH', 'DELETE'])
@pytest.mark.parametrize('known_length', [True, False])
async def test_streams_upload_as_it_arrives(
    gateway: httpx.AsyncClient, endpoint: dict, upstream: FastAPI, opa: AsyncMock, method: str, known_length: bool
) -> None:
    endpoint['method'] = method
    first = (
        b'--abc\r\nContent-Disposition: form-data; name="folder"\r\n\r\nimages\r\n'
        b'--abc\r\nContent-Disposition: form-data; name="file"; filename="a.bin"\r\n\r\n\x00'
    )
    last = b'\xff\r\n--abc--\r\n'
    headers = {'content-type': 'multipart/form-data; boundary=abc'}
    if known_length:
        headers['content-length'] = str(len(first) + len(last))
    else:
        headers['trailer'] = 'X-Checksum'
    received = bytearray()

    async def upload() -> AsyncIterator[bytes]:
        yield first
        assert received == first
        yield last

    @upstream.api_route('/files/42', methods=[method])
    async def save(request: Request) -> Response:
        assert request.headers['content-type'] == headers['content-type']
        assert request.headers.get('content-length') == headers.get('content-length')
        assert request.headers.get('transfer-encoding') == (None if known_length else 'chunked')
        assert 'trailer' not in request.headers
        assert request.headers['x-user-id'] == 'u1'
        assert request.query_params.getlist('tag') == ['a', 'b']
        async for chunk in request.stream():
            received.extend(chunk)
        return Response(b'saved', status_code=201)

    response = await gateway.request(method, '/api/core/files/42?tag=a&tag=b', headers=headers, content=upload())

    assert response.status_code == 201
    assert response.content == b'saved'
    assert received == first + last
    assert opa.check_access.await_args.kwargs['input']['resource']['body'] is None


async def test_opa_denial_prevents_reading_and_forwarding_upload(
    gateway: httpx.AsyncClient, upstream: FastAPI, opa: AsyncMock, audit_publisher: AsyncMock
) -> None:
    opa.check_access.return_value = {'allow': False}
    body_read = False

    async def upload() -> AsyncIterator[bytes]:
        nonlocal body_read
        body_read = True
        yield b'file'

    @upstream.post('/files/42')
    async def save() -> None:
        pytest.fail('Unauthorized upload reached the service')

    response = await gateway.post('/api/core/files/42', content=upload())

    assert response.status_code == 403
    audit_publisher.publish.assert_awaited_once()
    event = audit_publisher.publish.await_args.args[0]
    assert event.action == 'upload'
    assert event.resource_type == 'files'
    assert event.status == 'denied'
    assert event.severity == 'high'
    assert not body_read
    assert opa.check_access.await_args.kwargs['input']['resource']['body'] is None


async def test_stream_targets_registered_trailing_slash_without_redirect(
    gateway: httpx.AsyncClient, endpoint: dict, upstream: FastAPI
) -> None:
    endpoint['path'] = '/files/{file_id}/'

    @upstream.post('/files/42/')
    async def save(request: Request) -> Response:
        return Response(await request.body())

    response = await gateway.post('/api/core/files/42/', content=b'file')

    assert response.status_code == 200
    assert response.content == b'file'


@pytest.mark.parametrize('stream_flag', [False, None])
async def test_buffered_json_preserves_opa_input_and_can_retry(
    gateway: httpx.AsyncClient,
    endpoint: dict,
    upstream: FastAPI,
    opa: AsyncMock,
    monkeypatch: pytest.MonkeyPatch,
    stream_flag: bool | None,
) -> None:
    if stream_flag is None:
        del endpoint['request_body_stream']
    else:
        endpoint['request_body_stream'] = stream_flag
    monkeypatch.setattr(SETTINGS.app, 'proxy_retry_idempotent_methods', ['POST'])
    monkeypatch.setattr(SETTINGS.app, 'proxy_retry_backoff_base', 0)
    bodies = []

    @upstream.post('/files/42')
    async def save(request: Request) -> Response:
        bodies.append(await request.body())
        return Response(status_code=503 if len(bodies) == 1 else 204)

    body = b'{ "name": "file.bin" }'
    response = await gateway.post('/api/core/files/42', content=body, headers={'content-type': 'application/json'})

    assert response.status_code == 204
    assert bodies == [body, body]
    assert opa.check_access.await_args.kwargs['input']['resource']['body'] == {'name': 'file.bin'}


@pytest.mark.parametrize('status', [307, 503, 504])
async def test_stream_is_never_replayed(
    gateway: httpx.AsyncClient,
    endpoint: dict,
    upstream: FastAPI,
    opa: AsyncMock,
    monkeypatch: pytest.MonkeyPatch,
    status: int,
) -> None:
    endpoint['opa_config']['policy'] = 'public'
    monkeypatch.setattr(SETTINGS.app, 'proxy_retry_idempotent_methods', ['POST'])
    monkeypatch.setattr(SETTINGS.app, 'proxy_retry_backoff_base', 0)
    attempts = []

    @upstream.post('/files/{file_id}')
    async def save(request: Request) -> Response:
        attempts.append(request.url.path)
        await request.body()
        if status == 504:
            raise httpx.ReadTimeout('Timed out')
        return Response(status_code=status, headers={'location': '/files/43'})

    response = await gateway.post('/api/core/files/42', content=b'file')

    assert attempts == ['/files/42']
    assert response.status_code == status
    opa.check_access.assert_not_awaited()
