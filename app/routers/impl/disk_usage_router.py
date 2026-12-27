import asyncio

from fastapi import Request

from app.clients.auth_client import AuthClient
from app.config.bindings import inject
from app.exceptions.authorization_exception import AuthorizationException
from app.models.disk_usage import DiskUsage
from app.models.recording import get_recordings_path
from app.routers.router_wrapper import RouterWrapper


class DiskUsageRouter(RouterWrapper):
    @inject
    def __init__(self, auth_client: AuthClient):
        super().__init__(prefix=f"/disk-usage")
        self.auth_client = auth_client

    def _define_routes(self):
        @self.router.get("/", operation_id="get_disk_usage_with_slash")
        @self.router.get("", operation_id="get_disk_usage_without_slash")
        async def get_usage(request: Request) -> DiskUsage:
            token = request.headers.get("Authorization")
            user = await self.auth_client.get_authenticated_user(token)
            if user is None:
                raise AuthorizationException("Not authorized")
            return await asyncio.to_thread(DiskUsage.from_path, get_recordings_path())
