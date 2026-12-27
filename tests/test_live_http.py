import asyncio

import pytest
from fastapi import APIRouter, FastAPI
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

import app.services.streaming.live_http as live_http
from app.exceptions.authorization_exception import AuthorizationException
from app.exceptions.not_found_exception import NotFoundException
from app.services.streaming.live_hub import CameraInfo, LiveHub
from test_state_machine import NullIngest
from ts_helpers import FakeClock, StreamBuilder

IP = "192.0.2.10"


def make_hub(always=False):
    clock = FakeClock()
    info = CameraInfo(IP, "rtsp://u:p@h/s", always)
    hub = LiveHub(lambda ip: info if ip == IP else None, clock=clock, ingest_factory=NullIngest,
                  process_factory=lambda *a: pytest.fail("no spawn expected"), run_async=lambda fn, *a: fn(*a))
    return hub, clock


class Asgi:
    def __init__(self):
        self.sent = []
        self.disconnect = asyncio.Event()
        self.block_send = False

    async def receive(self):
        await self.disconnect.wait()
        return {"type": "http.disconnect"}

    async def send(self, msg):
        if self.block_send:
            await asyncio.sleep(60)
        self.sent.append(msg)


def run_response(hub, io, steps):
    async def main():
        task = asyncio.ensure_future(live_http.LiveTsResponse(hub, IP)({"type": "http"}, io.receive, io.send))
        await steps(task)
        if not task.done():
            io.disconnect.set()
        await asyncio.wait_for(task, 5)
    asyncio.run(main())


def test_streams_psi_then_data_and_ends_on_feeder_switch():
    hub, clock = make_hub(always=True)
    ch = hub.get_hub(IP)
    b = StreamBuilder()
    ch.feed("rec_a", b"".join(b.stream(5)), clock())
    io = Asgi()

    async def steps(task):
        await asyncio.sleep(0.1)
        ch.feed("rec_a", b"".join(b.frame(False)), clock())
        await asyncio.sleep(0.1)
        clock.advance(3)
        ch.feed("rec_b", b"".join(StreamBuilder().stream(5)), clock())
        await asyncio.wait_for(task, 2)

    run_response(hub, io, steps)
    start = io.sent[0]
    assert start["status"] == 200
    assert dict(start["headers"]) == {b"content-type": b"video/mp2t", b"cache-control": b"no-store",
                                      b"x-accel-buffering": b"no"}
    assert io.sent[1]["body"][0] == 0x47 and io.sent[1]["body"][1] == 0x40
    assert io.sent[-1] == {"type": "http.response.body", "body": b"", "more_body": False}
    assert ch.subs == set()


def test_503_when_no_keyframe_within_timeout(monkeypatch):
    monkeypatch.setattr(live_http, "FIRST_DATA_TIMEOUT_S", 0.3)
    hub, _ = make_hub(always=True)
    io = Asgi()
    run_response(hub, io, lambda task: asyncio.wait_for(task, 3))
    assert io.sent[0]["status"] == 503
    assert hub.get_hub(IP).subs == set()


def test_disconnect_while_waiting_unsubscribes_immediately():
    hub, _ = make_hub(always=True)
    io = Asgi()

    async def steps(task):
        await asyncio.sleep(0.2)
        assert len(hub.get_hub(IP).subs) == 1
        io.disconnect.set()
        await asyncio.wait_for(task, 1)

    run_response(hub, io, steps)
    assert io.sent == [] and hub.get_hub(IP).subs == set()
    assert hub.get_hub(IP).counters["subscriber_drops"] == 0


def test_stuck_client_is_dropped_after_send_timeout(monkeypatch):
    monkeypatch.setattr(live_http, "SEND_TIMEOUT_S", 0.3)
    hub, clock = make_hub(always=True)
    ch = hub.get_hub(IP)
    ch.feed("rec_a", b"".join(StreamBuilder().stream(5)), clock())
    io = Asgi()
    io.block_send = True
    run_response(hub, io, lambda task: asyncio.wait_for(task, 3))
    assert ch.subs == set()
    assert ch.counters["subscriber_drops"] == 1


def app_with_routes(live_hub, permissions=("ACCESS_RECORDINGS",)):
    class User:
        pass

    user = User()
    user.permissions = list(permissions)

    class Auth:
        async def get_authenticated_user(self, token):
            return user if token else None

    router = APIRouter(prefix="/camera")
    live_http.register_live_routes(router, live_hub, lambda: Auth())
    app = FastAPI()
    app.include_router(router)

    @app.exception_handler(AuthorizationException)
    async def _a(request, exc):
        return JSONResponse({"message": exc.message}, status_code=403)

    @app.exception_handler(NotFoundException)
    async def _n(request, exc):
        return JSONResponse({"message": exc.message}, status_code=404)

    return TestClient(app)


def test_routes_disabled_hub():
    c = app_with_routes(None)
    assert c.get(f"/camera/{IP}/live/state", headers={"Authorization": "Bearer t"}).json() == {"enabled": False}
    assert c.get(f"/camera/{IP}/live.ts", headers={"Authorization": "Bearer t"}).status_code == 503


def test_routes_auth_and_unknown_camera_and_state():
    hub, _ = make_hub(always=True)
    c = app_with_routes(hub)
    assert c.get(f"/camera/{IP}/live/state").status_code == 403
    assert app_with_routes(hub, ()).get(f"/camera/{IP}/live.ts?auth_token=t").status_code == 403
    assert c.get("/camera/192.0.2.99/live.ts?auth_token=t").status_code == 404
    assert c.get("/camera/192.0.2.99/live/state?auth_token=t").status_code == 404
    r = c.get(f"/camera/{IP}/live/state?auth_token=t")
    assert r.status_code == 200
    body = r.json()
    assert body["enabled"] is True and body["state"] == "REC_GAP" and body["feeder"] == "none"
    assert body["always_recording"] is True and body["last_rx_age_s"] is None


def test_started_subscriber_without_data_is_closed_cleanly_after_idle_window(monkeypatch):
    monkeypatch.setattr(live_http, "IDLE_CLOSE_S", 0.4)
    hub, clock = make_hub(always=True)
    ch = hub.get_hub(IP)
    ch.feed("rec_a", b"".join(StreamBuilder().stream(5)), clock())
    io = Asgi()
    run_response(hub, io, lambda task: asyncio.wait_for(task, 3))
    assert io.sent[0]["status"] == 200
    assert io.sent[-1] == {"type": "http.response.body", "body": b"", "more_body": False}
    assert ch.subs == set()
    assert ch.counters["subscriber_drops"] == 0


def test_data_within_the_idle_window_keeps_the_response_open(monkeypatch):
    monkeypatch.setattr(live_http, "IDLE_CLOSE_S", 0.5)
    hub, clock = make_hub(always=True)
    ch = hub.get_hub(IP)
    b = StreamBuilder()
    ch.feed("rec_a", b"".join(b.stream(5)), clock())
    io = Asgi()

    async def steps(task):
        for _ in range(6):
            await asyncio.sleep(0.2)
            ch.feed("rec_a", b"".join(b.frame(False)), clock())
        assert not task.done()
        await asyncio.wait_for(task, 3)

    run_response(hub, io, steps)
    assert len(io.sent) >= 7 and io.sent[-1]["more_body"] is False


def test_idle_close_of_last_subscriber_stops_live_only_respawns(monkeypatch):
    monkeypatch.setattr(live_http, "IDLE_CLOSE_S", 0.3)
    monkeypatch.setattr(live_http, "FIRST_DATA_TIMEOUT_S", 0.3)
    clock = FakeClock()
    spawned = []

    class Dead:
        returncode = 1

        def alive(self):
            return False

        def stop(self, grace=1.0):
            pass

        def log_tail(self, lines=5):
            return ""

    def factory(*a):
        spawned.append(clock())
        return Dead()

    info = CameraInfo(IP, "rtsp://u:p@h/s", False)
    hub = LiveHub(lambda ip: info, clock=clock, ingest_factory=NullIngest, process_factory=factory,
                  run_async=lambda fn, *a: fn(*a))
    io = Asgi()
    run_response(hub, io, lambda task: asyncio.wait_for(task, 3))
    assert io.sent[0]["status"] == 503
    assert hub.get_hub(IP).subs == set()
    for _ in range(200):
        clock.advance(0.5)
        hub.tick()
    after_close = len(spawned)
    for _ in range(200):
        clock.advance(0.5)
        hub.tick()
    assert len(spawned) == after_close <= 2
