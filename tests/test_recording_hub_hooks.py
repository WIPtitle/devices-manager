import json
import pathlib
import threading
import time

import pytest

import app.jobs.recording.impl.recording_thread as rt
from app.models.camera import Camera
from app.models.recording import Recording
from app.services.streaming.live_hub import live_hub_enabled, live_output_args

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


SLOT = 7


class OkHub:
    def __init__(self):
        self.started = []
        self.stopped = []

    def recorder_port(self, ip, variant):
        return 3000 + 2 * SLOT + variant

    def recorder_started(self, ip, token, variant):
        self.started.append((ip, variant))

    def recorder_stopped(self, ip, token):
        self.stopped.append(ip)


class RaisingHub(OkHub):
    def recorder_started(self, ip, token, variant):
        raise RuntimeError("boom rtsp://u:p@h/x")

    def recorder_stopped(self, ip, token):
        raise RuntimeError("boom")


class BaseExceptionHub(OkHub):
    def recorder_started(self, ip, token, variant):
        raise KeyboardInterrupt

    def recorder_stopped(self, ip, token):
        raise SystemExit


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


@pytest.fixture(autouse=True)
def fresh_hook_worker(monkeypatch):
    monkeypatch.setattr(rt, "_hub_hooks", rt.HubHookWorker())


@pytest.fixture
def release_hub():
    hubs = []
    yield hubs
    for h in hubs:
        if hasattr(h, "release"):
            h.release.set()
        if hasattr(h, "lock") and h.lock.locked():
            h.lock.release()


def live_tail(variant=0):
    return ["-map", "0:v:0", "-c:v", "copy", "-f", "mpegts", "-muxdelay", "0", "-muxpreload", "0",
            "-flush_packets", "1", f"udp://127.0.0.1:{3000 + 2 * SLOT + variant}?pkt_size=65424"]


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
    assert h.argv() == GOLDEN[name] + live_tail(variant)
    assert hub.started == [(IP, variant)] and hub.stopped == [IP]
    assert not any("localport" in a or "connect=" in a or "bitrate" in a for a in h.argv())


def test_live_output_args_is_pure_and_matches_port():
    assert live_output_args(31234)[-1] == "udp://127.0.0.1:31234?pkt_size=65424"


def test_no_port_means_today_argv(monkeypatch, tmp_path):
    hub = OkHub()
    hub.recorder_port = lambda *a: None
    h = Harness(monkeypatch, tmp_path, True, hub)
    h.run()
    assert h.argv() == GOLDEN["always"]


def test_port_lookup_failure_means_today_argv(monkeypatch, tmp_path):
    hub = OkHub()

    def boom(*a):
        raise RuntimeError

    hub.recorder_port = boom
    h = Harness(monkeypatch, tmp_path, True, hub)
    h.run()
    assert h.argv() == GOLDEN["always"] and h.merged


@pytest.mark.parametrize("make", [RaisingHub, BaseExceptionHub, HangingHub, DeadlockedHub])
@pytest.mark.parametrize("name,always", [("always", True), ("alarm", False)])
def test_faulty_hub_never_blocks_the_recorder_and_output_is_still_appended(
        monkeypatch, tmp_path, release_hub, make, name, always):
    hub = make()
    release_hub.append(hub)
    h = Harness(monkeypatch, tmp_path, always, hub)
    t0 = h.run()
    assert h.spawned_at - t0 <= 1.3
    assert h.argv() == GOLDEN[name] + live_tail()
    assert h.merged
    assert time.monotonic() - t0 <= 1.3 + 0.3


def test_recorder_stopped_hang_does_not_prevent_merge(monkeypatch, tmp_path, release_hub):
    hub = HangingHub()
    release_hub.append(hub)
    hub.recorder_started = lambda *a: None
    h = Harness(monkeypatch, tmp_path, True, hub)
    t0 = h.run()
    assert h.merged and time.monotonic() - t0 <= 0.5 + 0.3


def test_hook_worker_start_failure_still_records_and_merges(monkeypatch, tmp_path):
    original = threading.Thread.start

    def start(self):
        if self.name == "live-hub-hooks":
            raise RuntimeError("can't start new thread")
        return original(self)

    monkeypatch.setattr(threading.Thread, "start", start)
    hub = OkHub()
    h = Harness(monkeypatch, tmp_path, True, hub)
    t0 = h.run()
    assert h.argv() == GOLDEN["always"] + live_tail()
    assert h.merged and time.monotonic() - t0 < 1.0


def test_call_hub_bounded_never_raises(monkeypatch):
    monkeypatch.setattr(rt._hub_hooks, "call", lambda *a: (_ for _ in ()).throw(KeyboardInterrupt()))
    assert rt.call_hub_bounded(lambda: 1, 0.1, "x", IP) is None


def test_wedged_hub_does_not_leak_threads(monkeypatch, tmp_path, release_hub):
    hub = HangingHub()
    release_hub.append(hub)
    before = threading.active_count()
    for i in range(6):
        h = Harness(monkeypatch, tmp_path, True, hub)
        h.run()
        assert h.argv() == GOLDEN["always"] + live_tail()
    assert threading.active_count() <= before + 1


class SlowStopProcess:
    def __init__(self):
        self.stops = 0

    def alive(self):
        return True

    @property
    def returncode(self):
        return None

    def stop(self, grace=1.0):
        self.stops += 1
        time.sleep(2.0)

    def log_tail(self, lines=5):
        return ""


class NullIngest:
    def __init__(self, hub):
        pass

    def bind(self):
        return True

    def start(self):
        pass

    def alive(self):
        return True

    def restart_if_dead(self):
        return False

    def close(self):
        pass


def test_real_hub_under_contention_recorder_still_starts_with_live_output(monkeypatch, tmp_path):
    from app.services.streaming.live_hub import CameraInfo, LiveHub

    lo = SlowStopProcess()
    hub = LiveHub(lambda ip: CameraInfo(ip, "rtsp://x", False), ingest_factory=NullIngest,
                  process_factory=lambda *a: lo, run_async=lambda fn, *a: fn(*a))
    sub = hub.subscribe(IP, lambda: None)
    ch = hub.get_hub(IP)
    assert ch.lo is lo
    holder_ready, release = threading.Event(), threading.Event()

    def hold():
        with ch.lock:
            holder_ready.set()
            release.wait(10)

    holder = threading.Thread(target=hold, daemon=True)
    holder.start()
    holder_ready.wait(2)
    h = Harness(monkeypatch, tmp_path, False, hub)
    t0 = h.run()
    assert h.spawned_at - t0 <= 1.3
    assert h.argv() == GOLDEN["alarm"] + [
        "-map", "0:v:0", "-c:v", "copy", "-f", "mpegts", "-muxdelay", "0", "-muxpreload", "0",
        "-flush_packets", "1", f"udp://127.0.0.1:{hub.recorder_port(IP, 0)}?pkt_size=65424"]
    assert h.merged
    release.set()
    holder.join(2)
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and (ch.lo is not None or ch.stopping):
        time.sleep(0.05)
    assert lo.stops == 1 and ch.lo is None and ch.stopping == []
    hub.tick()
    assert not ch.tokens.any()
    assert ch.compute_state(hub.clock()) == "LIVE_STARTING"
    hub.unsubscribe(IP, sub)


@pytest.mark.parametrize("value,expected", [
    (None, True), ("1", True), ("true", True), ("", True), ("0", False), ("false", False), ("No", False),
    ("OFF", False), (" off ", False)])
def test_env_flag(value, expected):
    assert live_hub_enabled(value) is expected


@pytest.mark.parametrize("branch", ["stopped", "exited"])
def test_ffmpeg_stderr_tail_is_masked_before_cut(monkeypatch, tmp_path, capsys, branch):
    h = Harness(monkeypatch, tmp_path, True)
    after_cut = "ecret@192.0.2.10:554/stream1"
    noise = "x" * (500 - len(after_cut) - 1)
    text = f"{'y' * 300}\nError opening input rtsp://user:s{after_cut} {noise}"

    def popen(cmd, **kw):
        kw["stderr"].write(text)
        kw["stderr"].flush()
        proc = FakeProc()
        if branch == "stopped":
            h.thread.running = False
        else:
            proc.poll = lambda: setattr(h.thread, "running", False) or 1
        return proc

    monkeypatch.setattr(rt.subprocess, "Popen", popen)
    h.run()
    out = capsys.readouterr().out
    assert "FFmpeg" in out and "***@192.0.2.10" in out
    for fragment in ("secret", "ecret", "user:"):
        assert fragment not in out



@pytest.mark.parametrize("value,expected,shown", [
    (None, True, "unset"), ("", True, "''"), ("typo", True, "'typo'"), ("0", False, "'0'"), ("off", False, "'off'")])
def test_flag_value_is_logged_once(caplog, value, expected, shown):
    from app.services.streaming.live_hub import log_live_hub_flag
    with caplog.at_level("INFO", logger="live_hub"):
        assert log_live_hub_flag(value) is expected
    assert [r.getMessage() for r in caplog.records] == [
        f"live hub {'enabled' if expected else 'disabled'} (LIVE_HUB_ENABLED={shown})"]
