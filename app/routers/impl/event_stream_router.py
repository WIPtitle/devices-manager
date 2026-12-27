import asyncio
import json

from fastapi import Request
from fastapi.responses import StreamingResponse

from app.clients.auth_client import AuthClient
from app.config.bindings import inject
from app.exceptions.authentication_exception import AuthenticationException
from app.routers.router_wrapper import RouterWrapper
from app.services.device_group.device_group_service import DeviceGroupService
from app.services.sensor.sensor_service import SensorService
from app.utils.event_manager import event_manager

KEEP_ALIVE_SECONDS = 20.0


def _format(name: str, data: dict) -> str:
    return f"event: {name}\ndata: {json.dumps(data)}\n\n"


class EventStreamRouter(RouterWrapper):
    @inject
    def __init__(self, device_group_service: DeviceGroupService, sensor_service: SensorService,
                 auth_client: AuthClient):
        super().__init__(prefix="/events")
        self.device_group_service = device_group_service
        self.sensor_service = sensor_service
        self.auth_client = auth_client

    def _read_snapshot(self) -> list:
        events = [("device-group-status", {"id": group.id, "status": group.status.value})
                  for group in self.device_group_service.get_all_device_groups()]
        for sensor in self.sensor_service.get_all():
            try:
                status = self.sensor_service.get_status_by_id(sensor.id)
            except Exception as e:
                print(f"Snapshot: sensor {sensor.id} status unavailable: {e}")
                continue
            events.append(("sensor-status", {"id": sensor.id, "status": "HIGH" if status == 1 else "LOW"}))
        return events

    async def _stream(self):
        subscriber = event_manager.open_stream()
        subscriber.task = asyncio.current_task()
        try:
            for name, data in await asyncio.to_thread(self._read_snapshot):
                yield _format(name, data)
            while not subscriber.dropped:
                try:
                    name, data = await asyncio.wait_for(subscriber.queue.get(), timeout=KEEP_ALIVE_SECONDS)
                    yield _format(name, data)
                except asyncio.TimeoutError:
                    yield ": keep-alive\n\n"
        finally:
            event_manager.close_stream(subscriber)

    def _define_routes(self):
        @self.router.get("/stream")
        async def get_event_stream(request: Request) -> StreamingResponse:
            token = request.headers.get("Authorization")
            if not token and request.query_params.get("auth_token"):
                token = f"Bearer {request.query_params['auth_token']}"
            user = await self.auth_client.get_authenticated_user(token) if token else None
            if user is None:
                raise AuthenticationException("Not authenticated")
            return StreamingResponse(self._stream(), media_type="text/event-stream",
                                     headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})
