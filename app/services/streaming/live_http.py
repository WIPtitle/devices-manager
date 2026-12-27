import asyncio
import logging

from fastapi import Request
from fastapi.responses import JSONResponse, Response

from app.exceptions.authorization_exception import AuthorizationException
from app.exceptions.not_found_exception import NotFoundException

logger = logging.getLogger("live_hub")

FIRST_DATA_TIMEOUT_S = 8.0
SEND_TIMEOUT_S = 8.0
IDLE_CLOSE_S = 10.0

_TS_HEADERS = [
    (b"content-type", b"video/mp2t"),
    (b"cache-control", b"no-store"),
    (b"x-accel-buffering", b"no"),
]


async def _send(send, message):
    await asyncio.wait_for(send(message), timeout=SEND_TIMEOUT_S)


async def _wait_disconnect(receive):
    while True:
        message = await receive()
        if message["type"] == "http.disconnect":
            return


class LiveTsResponse(Response):
    def __init__(self, live_hub, ip: str):
        super().__init__(media_type="video/mp2t")
        self.live_hub = live_hub
        self.ip = ip

    async def _unavailable(self, send):
        await _send(send, {"type": "http.response.start", "status": 503,
                           "headers": [(b"content-type", b"application/json"), (b"cache-control", b"no-store")]})
        await _send(send, {"type": "http.response.body", "body": b'{"message":"Camera live stream unavailable"}'})

    async def __call__(self, scope, receive, send):
        loop = asyncio.get_running_loop()
        wakeup = asyncio.Event()

        def wake():
            try:
                loop.call_soon_threadsafe(wakeup.set)
            except RuntimeError:
                pass

        sub = await asyncio.to_thread(self.live_hub.subscribe, self.ip, wake)
        if sub is None:
            try:
                await self._unavailable(send)
            except asyncio.TimeoutError:
                pass
            return
        disconnected = asyncio.ensure_future(_wait_disconnect(receive))
        deadline = loop.time() + FIRST_DATA_TIMEOUT_S
        started = False
        dropped = False
        last_data = loop.time()
        try:
            while True:
                wakeup.clear()
                items, reason = sub.drain()
                if items:
                    if not started:
                        await _send(send, {"type": "http.response.start", "status": 200, "headers": _TS_HEADERS})
                        started = True
                    await _send(send, {"type": "http.response.body", "body": b"".join(items), "more_body": True})
                    last_data = loop.time()
                if reason is not None:
                    if started:
                        await _send(send, {"type": "http.response.body", "body": b"", "more_body": False})
                    else:
                        await self._unavailable(send)
                    return
                if items:
                    continue
                if started:
                    timeout = last_data + IDLE_CLOSE_S - loop.time()
                    if timeout <= 0:
                        await _send(send, {"type": "http.response.body", "body": b"", "more_body": False})
                        return
                else:
                    timeout = deadline - loop.time()
                    if timeout <= 0:
                        await self._unavailable(send)
                        return
                waiter = asyncio.ensure_future(wakeup.wait())
                try:
                    await asyncio.wait({waiter, disconnected}, timeout=timeout,
                                       return_when=asyncio.FIRST_COMPLETED)
                finally:
                    waiter.cancel()
                if disconnected.done():
                    return
        except asyncio.TimeoutError:
            dropped = True
            logger.info("live %s: subscriber dropped (send timeout)", self.ip)
        finally:
            disconnected.cancel()
            self.live_hub.unsubscribe(self.ip, sub, dropped)


def register_live_routes(router, live_hub, auth_client_provider):
    async def authorize(request: Request):
        token = request.headers.get("Authorization")
        if token is None and request.query_params.get("auth_token") is not None:
            token = "Bearer " + request.query_params.get("auth_token")
        user = await auth_client_provider().get_authenticated_user(token)
        if user is None or "ACCESS_RECORDINGS" not in user.permissions:
            raise AuthorizationException("Not authorized")

    @router.get("/{ip}/live.ts")
    async def get_camera_live_ts(request: Request, ip: str):
        await authorize(request)
        if live_hub is None:
            return JSONResponse({"message": "Live hub disabled"}, status_code=503)
        if await asyncio.to_thread(live_hub.refresh_camera, ip) is None:
            raise NotFoundException("Camera was not found")
        return LiveTsResponse(live_hub, ip)

    @router.get("/{ip}/live/state")
    async def get_camera_live_state(request: Request, ip: str):
        await authorize(request)
        if live_hub is None:
            return {"enabled": False}
        info = await asyncio.to_thread(live_hub.refresh_camera, ip)
        if info is None:
            raise NotFoundException("Camera was not found")
        return live_hub.state(ip, info)
