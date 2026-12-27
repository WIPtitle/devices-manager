import json
import pathlib
import threading
import time

import pytest

import app.jobs.recording.impl.recording_thread as rt
from app.models.camera import Camera
from app.models.recording import Recording
from app.services.streaming.live_hub import camera_slot, live_output_args, live_hub_enabled, recorder_port

GOLDEN = json.loads((pathlib.Path(__file__).parent / "golden" / "golden_argv.json").read_text())
IP = "192.0.2.10"


class FakeProc:
    stdout = None

    def poll(self):
        return 0

    def send_signal(self, sig):
        pass

    def wait(self, timeout=None):
        return 0


class Harness:
    def __init__(self, monkeypatch, tmp_path, always, hub=None, variant=0):
        self.dir = str(tmp_path)
        self.calls = []
        cam = Camera(ip=IP, port=554, username="user", password="pass", path="stream1", name="c",
                     always_recording=always)
        rec = Recording(id=1, camera_ip=IP, name=f"2026_01_01_00_00_00_{IP}.mkv", path=self.dir, type=None,
                        is_completed=False)
        self.thread = rt.RecordingThread(cam, rec, 180, None, live_hub=hub, live_variant=variant)
        self.spawned_at = None
        self.merged = False
        monkeypatch.setattr(rt.subprocess, "Popen", self._popen)
        monkeypatch.setattr(self.thread, "_merge_all_segments", self._merge)

    def _popen(self, cmd, **kw):
        self.spawned_at = time.monotonic()
        self.calls.append([a.replace(self.dir, "{dir}") for a in cmd])
        self.thread.running = False
        return FakeProc()

    def _merge(self):
        self.merged = True

    def run(self):
        t0 = time.monotonic()
        self.thread.run()
        return t0

    def argv(self):
        return self.calls[-1]


class OkHub:
    def __init__(self):
        self.started = []
        self.stopped = []

    def recorder_started(self, ip, token, variant):
        self.started.append((ip, variant))
        return recorder_port(camera_slot(ip), variant)

    def recorder_stopped(self, ip, token):
        self.stopped.append(ip)


class RaisingHub(OkHub):
    def recorder_started(self, ip, token, variant):
        raise RuntimeError("boom rtsp://u:p@h/x")

    def recorder_stopped(self, ip, token):
        raise RuntimeError("boom")


class HangingHub(OkHub):
    def __init__(self):
        super().__init__()
        self.release = threading.Event()

    def recorder_started(self, ip, token, variant):
        self.release.wait(30)

    def recorder_stopped(self, ip, token):
        self.release.wait(30)


class DeadlockedHub(OkHub):
    def __init__(self):
        super().__init__()
        self.lock = threading.Lock()
        self.lock.acquire()

    def recorder_started(self, ip, token, variant):
        with self.lock:
            return 1

    def recorder_stopped(self, ip, token):
        with self.lock:
            pass


@pytest.fixture
def release_hub():
    hubs = []
    yield hubs
    for h in hubs:
        if hasattr(h, "release"):
            h.release.set()
        if hasattr(h, "lock") and h.lock.locked():
            h.lock.release()


@pytest.mark.parametrize("name,always", [("always", True), ("alarm", False)])
def test_flag_off_argv_equals_today(monkeypatch, tmp_path, name, always):
    h = Harness(monkeypatch, tmp_path, always)
    h.run()
    assert h.argv() == GOLDEN[name]


@pytest.mark.parametrize("name,always", [("always", True), ("alarm", False)])
@pytest.mark.parametrize("variant", [0, 1])
def test_flag_on_appends_exactly_the_live_output(monkeypatch, tmp_path, name, always, variant):
    hub = OkHub()
    h = Harness(monkeypatch, tmp_path, always, hub, variant)
    h.run()
    port = 31000 + 2 * camera_slot(IP) + variant
    assert h.argv() == GOLDEN[name] + [
        "-map", "0:v:0", "-c:v", "copy", "-f", "mpegts", "-muxdelay", "0", "-muxpreload", "0",
        "-flush_packets", "1", f"udp://127.0.0.1:{port}?pkt_size=65424"]
    assert hub.started == [(IP, variant)] and hub.stopped == [IP]
    assert not any("localport" in a or "connect=" in a or "bitrate" in a for a in h.argv())


def test_live_output_args_is_pure_and_matches_port():
    assert live_output_args(31234)[-1] == "udp://127.0.0.1:31234?pkt_size=65424"


def test_hub_declining_means_no_live_output(monkeypatch, tmp_path):
    hub = OkHub()
    hub.recorder_started = lambda *a: None
    h = Harness(monkeypatch, tmp_path, True, hub)
    h.run()
    assert h.argv() == GOLDEN["always"]


@pytest.mark.parametrize("make", [RaisingHub, HangingHub, DeadlockedHub])
@pytest.mark.parametrize("name,always", [("always", True), ("alarm", False)])
def test_faulty_hub_never_blocks_or_alters_the_recorder(monkeypatch, tmp_path, release_hub, make, name, always):
    hub = make()
    release_hub.append(hub)
    h = Harness(monkeypatch, tmp_path, always, hub)
    t0 = h.run()
    assert h.spawned_at - t0 <= 1.3
    assert h.argv() == GOLDEN[name]
    assert h.merged
    assert time.monotonic() - t0 <= 1.3 + 0.5 + 0.3


def test_recorder_stopped_failure_does_not_prevent_merge(monkeypatch, tmp_path, release_hub):
    hub = HangingHub()
    release_hub.append(hub)
    hub.recorder_started = lambda *a: 31000
    h = Harness(monkeypatch, tmp_path, True, hub)
    t0 = h.run()
    assert h.merged and time.monotonic() - t0 <= 0.5 + 0.3


@pytest.mark.parametrize("value,expected", [
    (None, True), ("1", True), ("true", True), ("", True), ("0", False), ("false", False), ("No", False),
    ("OFF", False), (" off ", False)])
def test_env_flag(value, expected):
    assert live_hub_enabled(value) is expected
