import os
import signal
import subprocess
import sys
import threading
import time

import pytest

from app.services.streaming.live_hub import (BACKOFF_MAX_S, CameraInfo, LiveHub, ManagedProcess, live_only_port,
                                              recorder_port)
from app.utils.redact import mask_credentials
from ts_helpers import FakeClock, StreamBuilder

IP = "192.0.2.10"


class FakeProcess:
    def __init__(self, clock):
        self.clock = clock
        self.exit_code = None
        self.stops = []
        self.log = ""

    def alive(self):
        return self.exit_code is None

    @property
    def returncode(self):
        return self.exit_code

    def stop(self, grace=1.0):
        self.stops.append((self.clock(), grace))
        if self.exit_code is None:
            self.exit_code = -2

    def log_tail(self, lines=5):
        return self.log


class NullIngest:
    def __init__(self, hub):
        self.hub = hub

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


class Env:
    def __init__(self, always=False):
        self.clock = FakeClock()
        self.info = CameraInfo(IP, "rtsp://u:p@192.0.2.10:554/s", always)
        self.procs = []
        self.lookups = 0
        self.fail_spawn = False
        self.pump = None
        self.hub = LiveHub(self.lookup, clock=self.clock, process_factory=self.spawn, ingest_factory=NullIngest,
                           run_async=lambda fn, *a: fn(*a))

    def lookup(self, ip):
        self.lookups += 1
        return self.info

    def spawn(self, ip, url, port):
        if self.fail_spawn:
            raise OSError("boom")
        assert port == live_only_port(self.hub.slots.slot_for(IP))
        p = FakeProcess(self.clock)
        self.procs.append(p)
        return p

    def state(self):
        return self.hub.state(IP, self.info or CameraInfo(IP, "", False))["state"]

    def feed(self, kind, builder=None):
        hub = self.hub.get_hub(IP)
        b = builder or StreamBuilder()
        hub.feed(kind, b"".join(b.stream(5)), self.clock())
        self.pump = (kind, b)
        return b

    def sub(self):
        return self.hub.subscribe(IP, lambda: None)

    def tick(self, dt=0.5):
        self.clock.advance(dt)
        if self.pump:
            self.hub.get_hub(IP).feed(self.pump[0], b"".join(self.pump[1].frame(False)), self.clock())
        self.hub.tick()


def test_idle_to_live_to_linger_to_idle_with_single_idempotent_stop():
    e = Env()
    assert e.state() == "IDLE"
    sub = e.sub()
    assert e.state() == "LIVE_STARTING" and len(e.procs) == 1
    e.feed("live")
    assert e.state() == "LIVE"
    e.hub.unsubscribe(IP, sub)
    assert e.state() == "LIVE_LINGER"
    for _ in range(58):
        e.tick()
    assert e.procs[0].stops == [] and e.state() == "LIVE_LINGER"
    e.tick(2.0)
    assert len(e.procs[0].stops) == 1
    e.tick()
    assert len(e.procs[0].stops) == 1 and len(e.procs) == 1
    e.clock.advance(2)
    assert e.state() == "IDLE"


def test_resubscribe_during_linger_reuses_process():
    e = Env()
    s1 = e.sub()
    e.feed("live")
    e.hub.unsubscribe(IP, s1)
    for _ in range(20):
        e.tick()
    s2 = e.sub()
    assert len(e.procs) == 1 and e.state() == "LIVE"
    assert b"".join(s2.drain()[0])


def test_always_recording_never_spawns_even_in_gaps_and_backoff():
    e = Env(always=True)
    e.sub()
    assert e.procs == [] and e.state() == "REC_GAP"
    token = object()
    e.hub.recorder_started(IP, token, 0)
    assert e.hub.recorder_port(IP, 0) == recorder_port(e.hub.slots.slot_for(IP), 0)
    e.feed("rec_a")
    assert e.state() == "REC"
    e.clock.advance(1.6)
    assert e.state() == "REC_GAP"
    e.hub.recorder_stopped(IP, token)
    for _ in range(80):
        e.tick()
    assert e.procs == [] and e.state() == "REC_GAP"


def test_backoff_grows_from_1s_to_30s_while_viewers_wait():
    e = Env()
    e.sub()
    gaps = []
    for _ in range(9):
        p = e.procs[-1]
        p.exit_code = 1
        t0 = e.clock()
        e.tick(0.5)
        assert e.state() == "LIVE_STARTING"
        n = len(e.procs)
        while len(e.procs) == n:
            e.tick(0.5)
            assert e.clock() - t0 < 40
        gaps.append(e.clock() - t0)
    assert gaps[0] == pytest.approx(1.0, abs=0.5)
    assert gaps[1] == pytest.approx(2.0, abs=0.5)
    assert gaps[2] == pytest.approx(4.0, abs=0.5)
    assert max(gaps) <= BACKOFF_MAX_S + 0.5 and gaps[-1] == pytest.approx(BACKOFF_MAX_S, abs=0.5)


def test_exit_after_long_uptime_resets_backoff_and_no_respawn_without_viewers():
    e = Env()
    s = e.sub()
    e.feed("live")
    e.clock.advance(60)
    e.procs[0].exit_code = 1
    e.tick()
    e.tick(1.0)
    assert len(e.procs) == 2
    e.hub.unsubscribe(IP, s)
    e.procs[1].exit_code = 1
    for _ in range(10):
        e.tick()
    assert len(e.procs) == 2 and e.state() == "IDLE"


def test_spawn_failure_backs_off():
    e = Env()
    e.fail_spawn = True
    e.sub()
    assert e.procs == [] and e.state() == "LIVE_STARTING"
    e.fail_spawn = False
    e.tick(0.5)
    assert e.procs == []
    e.tick(1.0)
    assert len(e.procs) == 1


def test_handover_stops_live_only_before_recorder_and_never_respawns_during_recording():
    e = Env()
    e.sub()
    e.feed("live")
    t0 = e.clock()
    e.hub.recorder_started(IP, "tok", 1)
    assert e.procs[0].stops == [(t0, 0.8)]
    e.pump = None
    e.clock.advance(2)
    assert e.state() == "REC_GAP"
    for _ in range(20):
        e.tick()
    assert len(e.procs) == 1
    e.feed("rec_b")
    assert e.state() == "REC"


def test_recorder_stopped_on_alarm_only_camera_with_viewers_starts_live_only():
    e = Env()
    s = e.sub()
    assert len(e.procs) == 1
    e.hub.recorder_started(IP, "tok", 0)
    assert len(e.procs[0].stops) == 1
    e.feed("rec_a")
    e.pump = None
    e.clock.advance(2)
    e.hub.recorder_stopped(IP, "tok")
    assert len(e.procs) == 2 and e.state() == "LIVE_STARTING"
    e.hub.unsubscribe(IP, s)


def test_recorder_stopped_before_late_started_is_ignored():
    e = Env()
    e.hub.get_hub(IP)
    e.hub.recorder_stopped(IP, "tok")
    e.hub.recorder_started(IP, "tok", 0)
    assert e.state() == "IDLE"


def test_camera_deleted_closes_subscribers_and_stops_live_only():
    e = Env()
    sub = e.sub()
    e.feed("live")
    e.info = None
    e.tick(6)
    assert sub.close_reason == "camera_gone"
    assert len(e.procs[0].stops) == 1
    assert e.hub.state(IP, CameraInfo(IP, "", False))["subscribers"] == 0


def test_camera_deleted_notification():
    e = Env()
    sub = e.sub()
    e.hub.camera_deleted(IP)
    assert sub.close_reason == "camera_deleted" and len(e.procs[0].stops) == 1


def test_camera_became_always_recording_stops_live_only_and_waits_for_recorder():
    e = Env()
    sub = e.sub()
    e.feed("live")
    e.info = CameraInfo(IP, "rtsp://u:p@192.0.2.10:554/s", True)
    e.tick(6)
    assert len(e.procs[0].stops) == 1
    assert sub.close_reason is None
    for _ in range(30):
        e.tick()
    assert len(e.procs) == 1 and e.state() == "REC_GAP"
    st = e.hub.state(IP, e.info)
    assert st["always_recording"] is True


def test_revalidation_runs_about_every_5s_only_with_viewers_or_process():
    e = Env()
    e.hub.get_hub(IP)
    for _ in range(40):
        e.tick()
    assert e.lookups == 0
    e.sub()
    n = e.lookups
    for _ in range(20):
        e.tick()
    assert 1 <= e.lookups - n <= 3


def test_state_contract_keys():
    e = Env()
    st = e.hub.state(IP, e.info)
    assert set(st) == {"enabled", "state", "feeder", "always_recording", "subscribers", "last_rx_age_s", "counters"}
    assert st["feeder"] == "none" and st["last_rx_age_s"] is None
    e.sub()
    e.feed("live")
    st = e.hub.state(IP, e.info)
    assert st["feeder"] == "live" and st["subscribers"] == 1 and st["last_rx_age_s"] == 0
    assert st["counters"]["liveonly_starts"] == 1 and st["counters"]["psi_prefixed"] == 1


def python_child(ignore_sigint):
    code = ("import signal,time\n" +
            ("signal.signal(signal.SIGINT, signal.SIG_IGN)\n" if ignore_sigint else "") +
            "print('up', flush=True)\ntime.sleep(60)\n")
    p = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, start_new_session=True)
    p.stdout.readline()
    return p


def test_real_process_handover_stop_is_bounded_and_reaped():
    mp = ManagedProcess(python_child(ignore_sigint=True))
    t = time.monotonic()
    mp.stop(0.8)
    assert time.monotonic() - t <= 1.1
    assert mp.proc.returncode == -signal.SIGKILL


def test_real_process_stops_on_sigint_and_stop_is_idempotent():
    mp = ManagedProcess(python_child(ignore_sigint=False))
    threads = [threading.Thread(target=mp.stop) for _ in range(3)]
    t = time.monotonic()
    [x.start() for x in threads]
    [x.join(5) for x in threads]
    assert time.monotonic() - t < 1.0
    assert mp.proc.returncode is not None
    mp.stop()


def test_stderr_tail_is_masked_bounded_and_never_on_disk():
    code = ("import sys\nfor i in range(50):\n sys.stderr.write('line %d\\n' % i)\n"
            "sys.stderr.write('Error opening rtsp://user:p/a@ss@192.0.2.10:554/s: refused\\n')\n")
    p = subprocess.Popen([sys.executable, "-c", code], stderr=subprocess.PIPE, start_new_session=True)
    mp = ManagedProcess(p)
    p.wait(5)
    for _ in range(100):
        if "refused" in mp.log_tail(1):
            break
        time.sleep(0.02)
    tail = mp.log_tail(5)
    assert "user" not in tail and "p/a" not in tail and "rtsp://***@192.0.2.10" in tail
    assert len(mp._tail) == 20


def test_mask_credentials_handles_slash_and_at_in_password():
    assert mask_credentials("x rtsp://a:b@h/p y") == "x rtsp://***@h/p y"
    assert mask_credentials("rtsp://u:pa/ss@wo@rd@192.0.2.1:554/s1 fail") == "rtsp://***@192.0.2.1:554/s1 fail"
    assert mask_credentials("rtsp://192.0.2.1/s1 mail me@x.com") == "rtsp://192.0.2.1/s1 mail me@x.com"


def test_real_handover_via_hub_within_one_second():
    e = Env()
    child = ManagedProcess(python_child(ignore_sigint=True))
    e.spawn = lambda ip, url, port: child
    e.hub.process_factory = e.spawn
    e.sub()
    t = time.monotonic()
    e.hub.recorder_started(IP, "tok", 0)
    assert time.monotonic() - t <= 1.1 and child.proc.poll() is not None


def test_counters_key_set_is_exactly_the_contract():
    e = Env()
    st = e.hub.state(IP, e.info)
    assert set(st["counters"]) == {"datagrams", "cc_errors", "psi_prefixed", "subscriber_drops",
                                   "liveonly_starts", "rx_restarts"}
    e.sub()
    assert set(e.hub.state(IP, e.info)["counters"]) == set(st["counters"])


def test_flapping_live_only_with_keyframes_keeps_growing_backoff_to_the_cap():
    e = Env()
    e.sub()
    spawn_times = [e.clock()]
    for _ in range(9):
        e.feed("live")
        e.sub()
        e.clock.advance(3.0)
        e.procs[-1].exit_code = 1
        e.pump = None
        n = len(e.procs)
        while len(e.procs) == n:
            e.tick(0.5)
            assert e.clock() - spawn_times[-1] < 80
        spawn_times.append(e.clock())
    gaps = [b - a for a, b in zip(spawn_times, spawn_times[1:])]
    assert gaps == sorted(gaps)
    assert gaps[-1] >= BACKOFF_MAX_S


def test_live_only_is_spawned_without_holding_the_hub_lock():
    e = Env()
    held = []
    inner = e.spawn

    def spawn(ip, url, port):
        held.append(e.hub.get_hub(IP).lock.locked())
        return inner(ip, url, port)

    e.hub.process_factory = spawn
    e.sub()
    assert held == [False]


def test_rec_data_without_registration_is_recorder_feed_and_stops_live_only():
    e = Env()
    e.sub()
    e.feed("live")
    e.pump = None
    e.clock.advance(2.0)
    e.feed("rec_a")
    assert e.state() == "REC"
    e.tick()
    assert len(e.procs[0].stops) == 1
    for _ in range(10):
        e.tick()
    assert len(e.procs) == 1


def test_dead_recorder_token_is_pruned_and_live_only_resumes():
    from app.services.streaming.live_hub import RecorderToken
    e = Env()
    s = e.sub()
    token = RecorderToken()
    e.hub.recorder_started(IP, token, 0)
    assert e.state() == "REC_GAP"
    token.alive = False
    e.tick()
    assert len(e.procs) == 2 and e.state() == "LIVE_STARTING"
    e.hub.unsubscribe(IP, s)


def test_deleted_camera_releases_hub_but_not_the_slot():
    e = Env()
    sub = e.sub()
    slot = e.hub.slots.slot_for(IP)
    closed = []
    ch = e.hub.get_hub(IP)
    ch.ingest.close = lambda: closed.append(1)
    e.hub.camera_deleted(IP)
    assert sub.close_reason == "camera_deleted" and closed == [1]
    assert e.hub._hubs.get(IP) is None and ch.released
    assert len(e.procs[0].stops) == 1
    assert e.hub.slots.slot_for(IP) == slot
    assert e.hub.slots.slot_for("192.0.2.99") == slot + 1
    assert e.hub.get_hub(IP) is not ch
