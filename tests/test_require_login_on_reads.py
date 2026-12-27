import sys
import types

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.config.handlers import get_exception_handlers
from app.models.device_group import DeviceGroup
from app.models.enums.device_group_status import DeviceGroupStatus
from app.models.sensor import Sensor
from app.routers.router_wrapper import RouterWrapper

_real_bindings = sys.modules.get("app.config.bindings")
_fake_bindings = types.ModuleType("app.config.bindings")
_fake_bindings.inject = lambda f: f
sys.modules["app.config.bindings"] = _fake_bindings
try:
    from app.routers.impl.device_group_router import DeviceGroupRouter
    from app.routers.impl.sensor_router import SensorRouter
    from app.routers.impl.system_config_router import SystemConfigRouter
finally:
    if _real_bindings is None:
        del sys.modules["app.config.bindings"]
    else:
        sys.modules["app.config.bindings"] = _real_bindings


class User:
    permissions = []


class StubAuth:
    async def get_authenticated_user(self, token):
        return User() if token == "Bearer good" else None


class Stub:
    def __getattr__(self, name):
        def call(*args, **kwargs):
            if name == "get_device_group_by_id":
                return DeviceGroup(id=1, name="g", status=DeviceGroupStatus.IDLE)
            if name == "get_by_id":
                return Sensor(gpio_pin_number=1, gpio_server_url="u", name="s", listening=False)
            if name == "get_status_by_id":
                return 1
            if name.endswith("stream_by_id"):
                return iter([b"data: x\n\n"])
            if name == "get_all_config":
                return {}
            return []
        return call


def build(cls, prefix, service_attr):
    r = object.__new__(cls)
    setattr(r, service_attr, Stub())
    r.auth_client = StubAuth()
    RouterWrapper.__init__(r, prefix=prefix)
    return r.get_fastapi_router()


@pytest.fixture(scope="module")
def client():
    app = FastAPI()
    for exc, handler in get_exception_handlers():
        app.add_exception_handler(exc, handler)
    app.include_router(build(DeviceGroupRouter, "/device-group", "device_group_service"))
    app.include_router(build(SensorRouter, "/sensor", "sensor_service"))
    app.include_router(build(SystemConfigRouter, "/config", "system_config_service"))
    return TestClient(app)


PROTECTED = [
    "/device-group/1", "/device-group/1/status", "/device-group/1/sensors", "/device-group/1/cameras",
    "/device-group/", "/device-group", "/sensor/servers", "/sensor/", "/sensor/abc", "/sensor/abc/status",
    "/config/",
]
STREAMS = ["/device-group/1/status/stream", "/sensor/abc/status/stream"]
INTERNAL_OPEN = ["/config/gpio-servers", "/config/mp3-servers"]
GOOD = {"Authorization": "Bearer good"}
BAD = {"Authorization": "Bearer bad"}
VIA_NGINX = {"X-Forwarded-For": "203.0.113.9"}


@pytest.mark.parametrize("path", PROTECTED + INTERNAL_OPEN)
def test_no_token_through_proxy_is_403(client, path):
    assert client.get(path, headers=VIA_NGINX).status_code == 403
    assert client.get(path, headers={**VIA_NGINX, **BAD}).status_code == 403


@pytest.mark.parametrize("path", PROTECTED)
def test_no_token_is_403(client, path):
    assert client.get(path).status_code == 403


@pytest.mark.parametrize("path", PROTECTED + INTERNAL_OPEN)
def test_valid_token_is_200(client, path):
    assert client.get(path, headers={**GOOD, **VIA_NGINX}).status_code == 200


@pytest.mark.parametrize("path", STREAMS)
def test_streams_need_token_header_or_query(client, path):
    assert client.get(path).status_code == 401
    assert client.get(path + "?auth_token=bad").status_code == 401
    assert client.get(path, headers=GOOD).status_code == 200
    assert client.get(path + "?auth_token=good").status_code == 200


@pytest.mark.parametrize("path", INTERNAL_OPEN)
def test_internal_callers_without_proxy_header_stay_open(client, path):
    assert client.get(path).status_code == 200


def test_active_groups_stays_open(client):
    r = client.get("/device-group/active-groups", headers=VIA_NGINX)
    assert r.status_code in (204, 400)
