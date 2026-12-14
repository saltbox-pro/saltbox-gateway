from typing import Literal, cast

from saltbox_gateway.services.discovery import DiscoveryService
from saltbox_gateway.tmp_ws_proxy.schemas import JobModel
from saltbox_gateway.utils.httpx_client import HttpxClientSingletoneFactory
from saltbox_sdk.db.mongo.schemas_base import PyObjectId


class JobDao:
    def __init__(self, discovery: DiscoveryService) -> None:
        self._httpx_client = HttpxClientSingletoneFactory.get_instance()
        self._discovery = discovery

    async def get_job(self, job_id: str) -> JobModel | None:
        core_service = await self._discovery.get_service_by_name('core')
        instance = next(inst for inst in core_service.instances if inst.healthy)

        result = await self._httpx_client.get(
            f'http://{instance.host}:{instance.port}/jobs/{job_id}',
        )

        if result.status_code != 200:
            return None

        return JobModel(**cast(dict, result.json()))


class CoreObjectDao:
    def __init__(self, discovery: DiscoveryService) -> None:
        self._httpx_client = HttpxClientSingletoneFactory.get_instance()
        self._discovery = discovery

    async def exists(self, resource: Literal['tasks', 'policies'], obj_id: PyObjectId) -> bool:
        core_service = await self._discovery.get_service_by_name('core')
        instance = next(inst for inst in core_service.instances if inst.healthy)

        result = await self._httpx_client.get(f'http://{instance.host}:{instance.port}/{resource}/{obj_id}')
        return result.status_code == 200
