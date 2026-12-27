import asyncio
from typing import Sequence

from fastapi import Response, Request
from fastapi.responses import StreamingResponse

from app.clients.auth_client import AuthClient
from app.config.bindings import inject
from app.exceptions.authentication_exception import AuthenticationException
from app.exceptions.authorization_exception import AuthorizationException
from app.exceptions.bad_request_exception import BadRequestException
from app.models.camera import Camera
from app.models.device_group import (
    DeviceGroup,
    DeviceGroupInputDto,
    DeviceGroupOrderDto,
    DeviceGroupSensorDto,
    DeviceGroupSensorLinkInputDto,
)
from app.models.enums.device_group_status import DeviceGroupStatus
from app.routers.auth_guard import require_login, require_login_stream
from app.routers.router_wrapper import RouterWrapper
from app.services.device_group.device_group_service import DeviceGroupService


class DeviceGroupRouter(RouterWrapper):
    @inject
    def __init__(self, device_group_service: DeviceGroupService, auth_client: AuthClient):
        super().__init__(prefix=f"/device-group")
        self.device_group_service = device_group_service
        self.auth_client = auth_client

    def _define_routes(self):
        @self.router.get("/active-groups", response_class=Response)
        def get_if_group_active():
            device_groups = self.device_group_service.get_all_device_groups()
            if any(group.status != DeviceGroupStatus.IDLE for group in device_groups):
                return Response(status_code=204)
            else:
                raise BadRequestException("No active groups")

        @self.router.post("/")
        @self.router.post("", operation_id="post_device_group_without_slash")
        async def create_device_group(request: Request, device_group_dto: DeviceGroupInputDto) -> DeviceGroup:
            token = request.headers.get("Authorization")
            user = await self.auth_client.get_authenticated_user(token)
            if user is None or "MODIFY_DEVICES" not in user.permissions:
                raise AuthorizationException("Not authorized")
            device_group = DeviceGroup.from_dto(device_group_dto)
            return await asyncio.to_thread(self.device_group_service.create_device_group, device_group)

        @self.router.put("/order")
        async def update_device_groups_order(request: Request, order: DeviceGroupOrderDto) -> Sequence[DeviceGroup]:
            token = request.headers.get("Authorization")
            user = await self.auth_client.get_authenticated_user(token)
            if user is None:
                raise AuthorizationException("Not authorized")
            return await asyncio.to_thread(self.device_group_service.update_device_groups_order, order.group_ids)

        @self.router.get("/{group_id}")
        async def get_device_group(request: Request, group_id: int) -> DeviceGroup:
            await require_login(self.auth_client, request)
            return await asyncio.to_thread(self.device_group_service.get_device_group_by_id, group_id)

        @self.router.get("/{group_id}/status")
        async def get_device_group_status(request: Request, group_id: int) -> DeviceGroupStatus:
            await require_login(self.auth_client, request)
            group = await asyncio.to_thread(self.device_group_service.get_device_group_by_id, group_id)
            return group.status

        @self.router.get("/{group_id}/status/stream")
        async def get_device_group_status_stream(request: Request, group_id: int) -> StreamingResponse:
            await require_login_stream(self.auth_client, request)
            return StreamingResponse(self.device_group_service.get_device_group_status_stream_by_id(group_id),
                                   media_type="text/event-stream")

        @self.router.get("/{group_id}/sensors")
        async def get_device_group_sensors(request: Request, group_id: int) -> Sequence[DeviceGroupSensorDto]:
            await require_login(self.auth_client, request)
            return await asyncio.to_thread(self.device_group_service.get_device_group_sensors_by_id, group_id)

        @self.router.put("/{group_id}/sensors")
        async def update_device_group_sensors(request: Request, group_id: int,
                                              sensor_links: Sequence[DeviceGroupSensorLinkInputDto]) -> Sequence[DeviceGroupSensorDto]:
            token = request.headers.get("Authorization")
            user = await self.auth_client.get_authenticated_user(token)
            if user is None or "MODIFY_DEVICES" not in user.permissions:
                raise AuthorizationException("Not authorized")
            return await asyncio.to_thread(
                self.device_group_service.update_device_group_sensors_by_id, group_id, sensor_links
            )

        @self.router.get("/{group_id}/cameras")
        async def get_device_group_cameras(request: Request, group_id: int) -> Sequence[Camera]:
            await require_login(self.auth_client, request)
            return await asyncio.to_thread(self.device_group_service.get_device_group_cameras_by_id, group_id)

        @self.router.put("/{group_id}/cameras")
        async def update_device_group_cameras(request: Request, group_id: int, camera_ips: Sequence[str]) -> Sequence[Camera]:
            token = request.headers.get("Authorization")
            user = await self.auth_client.get_authenticated_user(token)
            if user is None or "MODIFY_DEVICES" not in user.permissions:
                raise AuthorizationException("Not authorized")
            return await asyncio.to_thread(
                self.device_group_service.update_device_group_cameras_by_id, group_id, camera_ips
            )

        @self.router.delete("/{group_id}")
        async def delete_device_group(request: Request, group_id: int) -> DeviceGroup:
            token = request.headers.get("Authorization")
            user = await self.auth_client.get_authenticated_user(token)
            if user is None or "MODIFY_DEVICES" not in user.permissions:
                raise AuthorizationException("Not authorized")
            return await asyncio.to_thread(self.device_group_service.delete_device_group, group_id)

        @self.router.put("/{group_id}")
        async def update_device_group(request: Request, group_id: int, group: DeviceGroup) -> DeviceGroup:
            token = request.headers.get("Authorization")
            user = await self.auth_client.get_authenticated_user(token)
            if user is None or "MODIFY_DEVICES" not in user.permissions:
                raise AuthorizationException("Not authorized")
            return await asyncio.to_thread(self.device_group_service.update_device_group, group_id, group)

        @self.router.get("/")
        @self.router.get("", operation_id="get_all_device_groups_without_slash")
        async def get_all_device_groups(request: Request) -> Sequence[DeviceGroup]:
            await require_login(self.auth_client, request)
            return await asyncio.to_thread(self.device_group_service.get_all_device_groups)

        @self.router.post("/{group_id}/start-listening")
        async def start_listening(request: Request, group_id: int):
            token = request.headers.get("Authorization")
            user = await self.auth_client.get_authenticated_user(token)
            if user is None or "START_ALARM" not in user.permissions:
                raise AuthorizationException("Not authorized")
            body = await request.json()
            pin = body.get("pin")
            if not await self.auth_client.check_pin(token=token, pin=pin):
                raise AuthenticationException("Incorrect PIN")
            return await asyncio.to_thread(self.device_group_service.start_listening, group_id)

        @self.router.post("/{group_id}/stop-listening")
        async def stop_listening(request: Request, group_id: int):
            token = request.headers.get("Authorization")
            user = await self.auth_client.get_authenticated_user(token)
            if user is None or "STOP_ALARM" not in user.permissions:
                raise AuthorizationException("Not authorized")
            body = await request.json()
            pin = body.get("pin")
            if not await self.auth_client.check_pin(token=token, pin=pin):
                raise AuthenticationException("Incorrect PIN")
            return await asyncio.to_thread(self.device_group_service.stop_listening, group_id)