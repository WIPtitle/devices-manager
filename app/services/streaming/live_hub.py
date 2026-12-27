import collections
import itertools
import logging
import os
import queue
import selectors
import signal
import socket
import subprocess
import threading
import time
from dataclasses import dataclass, field
from typing import Callable, Optional

from app.utils.redact import mask_credentials

logger = logging.getLogger("live_hub")

TS_PACKET = 188
UDP_PKT_SIZE = 348 * TS_PACKET
RECV_BYTES = 65536
RCVBUF_REQUEST = 212992
GOP_MAX_BYTES = 6 * 1024 * 1024
SUBSCRIBER_MAX_BYTES = 2 * 1024 * 1024
FEEDER_FRESH_S = 1.5
LINGER_S = 30.0
REVALIDATE_S = 5.0
MONITOR_TICK_S = 0.5
BACKOFF_MIN_S = 1.0
BACKOFF_MAX_S = 30.0
BACKOFF_RESET_UPTIME_S = 20.0
STOP_SIGINT_GRACE_S = 1.0
HANDOVER_SIGINT_GRACE_S = 0.8
STDERR_TAIL_LINES = 20
SPAWN_WAIT_S = 0.3

PORT_BASE = 3000
LIVE_PORT_BASE = 4000
SLOT_COUNT = 500
REC_KINDS = ("rec_a", "rec_b")
LIVE_KIND = "live"
VIDEO_STREAM_TYPES = (0x01, 0x02, 0x1B, 0x24)

STATES = ("IDLE", "REC", "REC_GAP", "LIVE_STARTING", "LIVE", "LIVE_LINGER")


class SlotTable:
    def __init__(self):
        self._slots = {}
        self._next = itertools.count()

    def slot_for(self, ip: str) -> Optional[int]:
        slot = self._slots.get(ip)
        if slot is not None:
            return slot
        candidate = next(self._next)
        if candidate >= SLOT_COUNT:
            return None
        return self._slots.setdefault(ip, candidate)


def recorder_port(slot: int, variant: int) -> int:
    return PORT_BASE + 2 * slot + (variant & 1)


def live_only_port(slot: int) -> int:
    return LIVE_PORT_BASE + slot


def live_output_args(port: int) -> list:
    return [
        "-map", "0:v:0", "-c:v", "copy",
        "-f", "mpegts", "-muxdelay", "0", "-muxpreload", "0", "-flush_packets", "1",
        f"udp://127.0.0.1:{port}?pkt_size={UDP_PKT_SIZE}",
    ]


def live_only_cmd(rtsp_url: str, port: int) -> list:
    return [
        "ffmpeg", "-nostdin", "-loglevel", "warning",
        "-rtsp_transport", "udp", "-timeout", "2000000",
        "-analyzeduration", "0", "-probesize", "32k",
        "-fflags", "+genpts+discardcorrupt", "-use_wallclock_as_timestamps", "1",
        "-i", rtsp_url,
    ] + live_output_args(port)


def live_hub_enabled(value: Optional[str]) -> bool:
    if value is None:
        return True
    return value.strip().lower() not in ("0", "false", "no", "off")


def log_live_hub_flag(value: Optional[str]) -> bool:
    enabled = live_hub_enabled(value)
    logger.info("live hub %s (LIVE_HUB_ENABLED=%s)", "enabled" if enabled else "disabled",
                "unset" if value is None else repr(value))
    return enabled


class RateLimitedLog:
    def __init__(self, interval_s: float = 10.0):
        self._interval = interval_s
        self._last = {}

    def __call__(self, key: str, message: str, *args):
        now = time.monotonic()
        if now - self._last.get(key, -1e9) >= self._interval:
            self._last[key] = now
            logger.warning(message, *args)


@dataclass
class CameraInfo:
    ip: str
    rtsp_url: str = field(repr=False)
    always_recording: bool


def parse_ts_packet(d, o):
    b1 = d[o + 1]
    b3 = d[o + 3]
    pid = ((b1 & 0x1F) << 8) | d[o + 2]
    afc = (b3 >> 4) & 3
    off = 4
    rai = False
    if afc & 2:
        aflen = d[o + 4]
        if aflen > 0:
            rai = bool(d[o + 5] & 0x40)
        off = 5 + aflen
    has_payload = bool(afc & 1) and off < TS_PACKET
    return pid, bool(b1 & 0x40), rai, off, b3 & 15, has_payload


def parse_pat(d, o, off):
    s = o + off + 1 + d[o + off]
    if d[s] != 0:
        return None
    end = s + 3 + (((d[s + 1] & 0x0F) << 8) | d[s + 2]) - 4
    i = s + 8
    while i + 4 <= end:
        if ((d[i] << 8) | d[i + 1]) != 0:
            return ((d[i + 2] & 0x1F) << 8) | d[i + 3]
        i += 4
    return None


def parse_pmt(d, o, off):
    s = o + off + 1 + d[o + off]
    if d[s] != 2:
        return None
    end = s + 3 + (((d[s + 1] & 0x0F) << 8) | d[s + 2]) - 4
    i = s + 12 + (((d[s + 10] & 0x0F) << 8) | d[s + 11])
    while i + 5 <= end:
        if d[i] in VIDEO_STREAM_TYPES:
            return ((d[i + 1] & 0x1F) << 8) | d[i + 2]
        i += 5 + (((d[i + 3] & 0x0F) << 8) | d[i + 4])
    return None


class FeederState:
    def __init__(self):
        self.pat = None
        self.pmt = None
        self.pmt_pid = None
        self.video_pid = None
        self.cc_last = {}

    def reset_continuity(self):
        self.cc_last = {}

    def scan_psi(self, d, o, pid, pusi, off):
        if not pusi:
            return
        try:
            if pid == 0:
                pmt_pid = parse_pat(d, o, off)
                if pmt_pid is not None:
                    self.pmt_pid = pmt_pid
                    self.pat = bytes(d[o:o + TS_PACKET])
            elif pid == self.pmt_pid:
                video_pid = parse_pmt(d, o, off)
                if video_pid is not None:
                    self.video_pid = video_pid
                    self.pmt = bytes(d[o:o + TS_PACKET])
        except IndexError:
            pass

    def psi_prefix(self):
        if self.pat is None or self.pmt is None:
            return None
        return self.pat + self.pmt


def first_keyframe_index(st: FeederState, d, n: int) -> int:
    for i in range(n):
        o = i * TS_PACKET
        if d[o] != 0x47:
            continue
        pid, pusi, rai, off, _, _ = parse_ts_packet(d, o)
        if pid == 0 or pid == st.pmt_pid:
            st.scan_psi(d, o, pid, pusi, off)
        elif pusi and rai and pid == st.video_pid:
            return i
    return -1


class RecorderToken:
    def __init__(self):
        self.alive = True


class RecorderTokens:
    def __init__(self):
        self._lock = threading.Lock()
        self._active = set()
        self._closed = collections.deque(maxlen=64)

    def register(self, token) -> bool:
        with self._lock:
            if token in self._closed or getattr(token, "alive", True) is False:
                return False
            self._active.add(token)
            return True

    def release(self, token):
        with self._lock:
            self._closed.append(token)
            self._active.discard(token)

    def prune(self) -> bool:
        with self._lock:
            dead = [t for t in self._active if getattr(t, "alive", True) is False]
            for t in dead:
                self._active.discard(t)
                self._closed.append(t)
            return bool(dead)

    def any(self) -> bool:
        return bool(self._active)


class DaemonPool:
    def __init__(self, workers: int = 3):
        self._queue = queue.SimpleQueue()
        for i in range(workers):
            threading.Thread(target=self._run, daemon=True, name="live-worker-%d" % i).start()

    def submit(self, fn, *args):
        self._queue.put((fn, args))

    def _run(self):
        while True:
            fn, args = self._queue.get()
            try:
                fn(*args)
            except Exception as e:
                logger.warning("live hub worker error: %s", type(e).__name__)


class Subscriber:
    def __init__(self, wake: Callable[[], None], max_bytes: int = SUBSCRIBER_MAX_BYTES):
        self._wake = wake
        self._max_bytes = max_bytes
        self._lock = threading.Lock()
        self._queue = collections.deque()
        self._bytes = 0
        self._wake_pending = False
        self.started = False
        self.close_reason = None

    def push_initial(self, chunks):
        with self._lock:
            if self.close_reason is not None:
                return
            self._queue.extend(chunks)
            notify = not self._wake_pending
            self._wake_pending = True
        if notify:
            self._wake()

    def push(self, data: bytes) -> bool:
        with self._lock:
            if self.close_reason is not None:
                return False
            self._queue.append(data)
            self._bytes += len(data)
            if self._bytes > self._max_bytes:
                self.close_reason = "overflow"
                self._queue.clear()
                self._bytes = 0
            ok = self.close_reason is None
            notify = not self._wake_pending
            self._wake_pending = True
        if notify:
            self._wake()
        return ok

    def close(self, reason: str):
        with self._lock:
            if self.close_reason is None:
                self.close_reason = reason
            notify = not self._wake_pending
            self._wake_pending = True
        if notify:
            self._wake()

    def drain(self):
        with self._lock:
            items = list(self._queue)
            self._queue.clear()
            self._bytes = 0
            self._wake_pending = False
            return items, self.close_reason


class ManagedProcess:
    def __init__(self, proc: subprocess.Popen):
        self.proc = proc
        self._stop_lock = threading.Lock()
        self._stop_started = False
        self._stop_done = threading.Event()
        self._tail = collections.deque(maxlen=STDERR_TAIL_LINES)
        if proc.stderr is not None:
            threading.Thread(target=self._drain_stderr, daemon=True, name="live-stderr").start()

    def _drain_stderr(self):
        try:
            for raw in iter(self.proc.stderr.readline, b""):
                self._tail.append(mask_credentials(raw.decode("utf-8", "replace").rstrip()))
        except Exception:
            pass

    def alive(self) -> bool:
        return self.proc.poll() is None

    @property
    def returncode(self):
        return self.proc.poll()

    def stop(self, sigint_grace: float = STOP_SIGINT_GRACE_S):
        with self._stop_lock:
            first = not self._stop_started
            self._stop_started = True
        if not first:
            self._stop_done.wait(sigint_grace + 2.0)
            return
        try:
            if self.proc.poll() is None:
                try:
                    self.proc.send_signal(signal.SIGINT)
                except ProcessLookupError:
                    pass
                try:
                    self.proc.wait(timeout=sigint_grace)
                except subprocess.TimeoutExpired:
                    try:
                        os.killpg(self.proc.pid, signal.SIGKILL)
                    except (ProcessLookupError, PermissionError):
                        self.proc.kill()
                    self.proc.wait(timeout=2.0)
        except Exception as e:
            logger.warning("live-only stop failed: %s", type(e).__name__)
        finally:
            self._stop_done.set()

    def log_tail(self, lines: int = 5) -> str:
        return "\n".join(list(self._tail)[-lines:])


def spawn_live_only_ffmpeg(ip: str, rtsp_url: str, port: int) -> ManagedProcess:
    proc = subprocess.Popen(
        live_only_cmd(rtsp_url, port),
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
        start_new_session=True,
    )
    return ManagedProcess(proc)


class UdpIngest:
    def __init__(self, hub: "CameraHub"):
        self.hub = hub
        self.socks = {}
        self.effective_rcvbuf = None
        self._stop = threading.Event()
        self._thread = None
        self._rl = RateLimitedLog()

    def bind(self) -> bool:
        try:
            for kind, port in self.hub.ports.items():
                s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                self.socks[kind] = s
                s.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, RCVBUF_REQUEST)
                self.effective_rcvbuf = s.getsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF)
                s.bind(("127.0.0.1", port))
                s.setblocking(False)
        except OSError as e:
            logger.warning("live hub %s: cannot bind loopback port: %s", self.hub.ip, e)
            self.close()
            return False
        logger.info("live hub %s: ports %s, effective SO_RCVBUF %s",
                    self.hub.ip, self.hub.ports, self.effective_rcvbuf)
        return True

    def start(self):
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, daemon=True, name="live-rx-" + self.hub.ip)
        self._thread.start()

    def alive(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def restart_if_dead(self) -> bool:
        if self._stop.is_set() or self.alive():
            return False
        self.start()
        return True

    def close(self):
        self._stop.set()
        for s in self.socks.values():
            try:
                s.close()
            except OSError:
                pass
        self.socks = {}

    def _run(self):
        sel = selectors.DefaultSelector()
        try:
            for kind, s in self.socks.items():
                sel.register(s, selectors.EVENT_READ, kind)
            buf = bytearray(RECV_BYTES)
            view = memoryview(buf)
            while not self._stop.is_set():
                try:
                    for key, _ in sel.select(0.5):
                        for _ in range(64):
                            try:
                                n = key.fileobj.recv_into(buf, RECV_BYTES)
                            except (BlockingIOError, InterruptedError):
                                break
                            self.hub.feed(key.data, bytes(view[:n]), self.hub.clock())
                except Exception as e:
                    self.hub.counters["errors"] += 1
                    self._rl("rx-" + self.hub.ip, "live hub %s: rx error: %s", self.hub.ip, type(e).__name__)
                    time.sleep(0.05)
        finally:
            sel.close()


class CameraHub:
    def __init__(self, ip: str, slot: int, clock: Callable[[], float], tokens: Optional[RecorderTokens] = None):
        self.ip = ip
        self.slot = slot
        self.clock = clock
        self.tokens = tokens if tokens is not None else RecorderTokens()
        self.ports = {
            "rec_a": recorder_port(slot, 0),
            "rec_b": recorder_port(slot, 1),
            LIVE_KIND: live_only_port(slot),
        }
        self.lock = threading.Lock()
        self.counters = collections.Counter()
        self.ingest = None
        self.subs = set()
        self.feeders = {kind: FeederState() for kind in self.ports}
        self.active = None
        self.last_active_rx = None
        self.last_rec_seen = None
        self.gop = []
        self.gop_bytes = 0
        self.gop_valid = False
        self.lo = None
        self.lo_started_at = None
        self.spawning = False
        self.released = False
        self.stopping = []
        self.backoff = None
        self.next_try = 0.0
        self.last_sub_gone = clock()
        self.always_recording = None
        self.cam_checked_at = -1e9
        self.decision_pending = False

    def feeding(self, now: float) -> bool:
        return self.active is not None and now - self.last_active_rx <= FEEDER_FRESH_S

    def rec_feeding(self, now: float) -> bool:
        return self.feeding(now) and self.active in REC_KINDS

    def feed(self, kind: str, data: bytes, now: float):
        n = len(data) // TS_PACKET
        with self.lock:
            self.counters["datagrams"] += 1
            if n == 0:
                return
            st = self.feeders.get(kind)
            if st is None:
                return
            if kind in REC_KINDS:
                self.last_rec_seen = now
            if self.feeding(now):
                if kind != self.active:
                    self.counters["ignored_datagrams"] += 1
                    return
                start = 0
                self.last_active_rx = now
            else:
                kf = first_keyframe_index(st, data, n)
                if kf < 0 or st.psi_prefix() is None:
                    self.counters["datagrams_waiting_keyframe"] += 1
                    return
                self._activate(kind, st, now)
                start = kf
            self._distribute(st, data, start, n)

    def _activate(self, kind, st, now):
        self.counters["feeder_switches"] += 1
        for s in list(self.subs):
            if s.started:
                s.close("feeder_switch")
                self.subs.discard(s)
                self.last_sub_gone = now
        self._invalidate_gop()
        st.reset_continuity()
        self.active = kind
        self.last_active_rx = now

    def _invalidate_gop(self):
        self.gop = []
        self.gop_bytes = 0
        self.gop_valid = False

    def _distribute(self, st, data, start, n):
        first_kf = last_kf = -1
        for i in range(start, n):
            o = i * TS_PACKET
            if data[o] != 0x47:
                self.counters["bad_sync"] += 1
                continue
            pid, pusi, rai, off, cc, has_payload = parse_ts_packet(data, o)
            if pid == 0 or pid == st.pmt_pid:
                st.scan_psi(data, o, pid, pusi, off)
                continue
            if has_payload and pid != 0x1FFF:
                last = st.cc_last.get(pid)
                if last is not None and cc != last and cc != ((last + 1) & 15):
                    self.counters["cc_errors"] += 1
                st.cc_last[pid] = cc
            if pusi and rai and pid == st.video_pid:
                if first_kf < 0:
                    first_kf = i
                last_kf = i
        chunk = data[start * TS_PACKET:n * TS_PACKET]
        prefix = st.psi_prefix()
        for s in list(self.subs):
            if s.started:
                ok = s.push(chunk)
            elif first_kf >= 0 and prefix is not None:
                s.started = True
                self.counters["psi_prefixed"] += 1
                ok = s.push(prefix + data[first_kf * TS_PACKET:n * TS_PACKET])
            else:
                continue
            if not ok:
                self.subs.discard(s)
                self.counters["subscriber_drops"] += 1
                self.last_sub_gone = self.clock()
        if last_kf >= 0:
            self.gop = [data[last_kf * TS_PACKET:n * TS_PACKET]]
            self.gop_bytes = len(self.gop[0])
            self.gop_valid = True
        elif self.gop_valid:
            self.gop.append(chunk)
            self.gop_bytes += len(chunk)
            if self.gop_bytes > GOP_MAX_BYTES:
                self._invalidate_gop()
                self.counters["gop_overflows"] += 1

    def subscribe(self, wake: Callable[[], None]) -> Subscriber:
        sub = Subscriber(wake)
        with self.lock:
            now = self.clock()
            if self.gop_valid and not self.feeding(now):
                self._invalidate_gop()
            if self.gop_valid:
                prefix = self.feeders[self.active].psi_prefix()
                if prefix is not None:
                    sub.started = True
                    self.counters["psi_prefixed"] += 1
                    sub.push_initial([prefix] + self.gop)
            self.subs.add(sub)
        return sub

    def unsubscribe(self, sub: Subscriber):
        with self.lock:
            self.subs.discard(sub)
            self.last_sub_gone = self.clock()
        sub.close("unsubscribed")

    def close_all(self, reason: str):
        with self.lock:
            for s in list(self.subs):
                s.close(reason)
            self.subs.clear()
            self._invalidate_gop()

    def compute_state(self, now: float) -> str:
        if self.rec_feeding(now):
            return "REC"
        if self.tokens.any():
            return "REC_GAP"
        if self.lo is not None or self.spawning:
            if self.feeding(now) and self.active == LIVE_KIND:
                return "LIVE" if self.subs else "LIVE_LINGER"
            return "LIVE_STARTING"
        if self.always_recording:
            return "REC_GAP"
        if self.subs and self.always_recording is not True:
            return "LIVE_STARTING"
        return "IDLE"

    def state_dict(self, now: float, always_recording: bool) -> dict:
        with self.lock:
            feeder = "none"
            if self.feeding(now):
                feeder = "live" if self.active == LIVE_KIND else "rec"
            c = self.counters
            return {
                "enabled": True,
                "state": self.compute_state(now),
                "feeder": feeder,
                "always_recording": bool(always_recording),
                "subscribers": len(self.subs),
                "last_rx_age_s": None if self.last_active_rx is None else round(now - self.last_active_rx, 2),
                "counters": {
                    "datagrams": c["datagrams"],
                    "cc_errors": c["cc_errors"],
                    "psi_prefixed": c["psi_prefixed"],
                    "subscriber_drops": c["subscriber_drops"],
                    "liveonly_starts": c["liveonly_starts"],
                    "rx_restarts": c["rx_restarts"],
                },
            }


def idle_state_dict(always_recording: bool) -> dict:
    return {
        "enabled": True, "state": "REC_GAP" if always_recording else "IDLE", "feeder": "none",
        "always_recording": bool(always_recording), "subscribers": 0, "last_rx_age_s": None,
        "counters": {"datagrams": 0, "cc_errors": 0, "psi_prefixed": 0, "subscriber_drops": 0,
                     "liveonly_starts": 0, "rx_restarts": 0},
    }


class LiveHub:
    def __init__(self, camera_lookup: Callable[[str], Optional[CameraInfo]],
                 clock: Callable[[], float] = time.monotonic,
                 process_factory=spawn_live_only_ffmpeg,
                 ingest_factory=UdpIngest,
                 run_async=None):
        self.lookup = camera_lookup
        self.clock = clock
        self.process_factory = process_factory
        self.ingest_factory = ingest_factory
        self.slots = SlotTable()
        self._run_async = run_async if run_async is not None else DaemonPool().submit
        self._lock = threading.Lock()
        self._hubs = {}
        self._creating = {}
        self._tokens = {}
        self._monitor = None
        self._rl = RateLimitedLog()

    def start(self):
        self._monitor = threading.Thread(target=self._monitor_loop, daemon=True, name="live-monitor")
        self._monitor.start()

    def recorder_port(self, ip: str, variant: int) -> Optional[int]:
        slot = self.slots.slot_for(ip)
        return None if slot is None else recorder_port(slot, variant)

    def _tokens_for(self, ip: str) -> RecorderTokens:
        tokens = self._tokens.get(ip)
        if tokens is None:
            tokens = self._tokens.setdefault(ip, RecorderTokens())
        return tokens

    def get_hub(self, ip: str) -> Optional[CameraHub]:
        hub = self._hubs.get(ip)
        if hub is not None:
            return hub
        slot = self.slots.slot_for(ip)
        if slot is None:
            self._rl("slots", "live hub: camera port slots exhausted, live disabled for %s", ip)
            return None
        with self._lock:
            creation = self._creating.setdefault(ip, threading.Lock())
        with creation:
            hub = self._hubs.get(ip)
            if hub is not None:
                return hub
            hub = CameraHub(ip, slot, self.clock, self._tokens_for(ip))
            ingest = self.ingest_factory(hub)
            if not ingest.bind():
                return None
            hub.ingest = ingest
            ingest.start()
            with self._lock:
                self._hubs[ip] = hub
            return hub

    def refresh_camera(self, ip: str) -> Optional[CameraInfo]:
        info = self.lookup(ip)
        hub = self._hubs.get(ip)
        if hub is not None:
            with hub.lock:
                hub.always_recording = None if info is None else info.always_recording
                hub.cam_checked_at = self.clock()
        return info

    def state(self, ip: str, info: CameraInfo) -> dict:
        hub = self._hubs.get(ip)
        if hub is None:
            return idle_state_dict(info.always_recording)
        return hub.state_dict(self.clock(), info.always_recording)

    def subscribe(self, ip: str, wake: Callable[[], None]) -> Optional[Subscriber]:
        hub = self.get_hub(ip)
        if hub is None:
            return None
        sub = hub.subscribe(wake)
        self._submit_decision(hub)
        return sub

    def unsubscribe(self, ip: str, sub: Subscriber, dropped: bool = False):
        hub = self._hubs.get(ip)
        if hub is not None:
            if dropped:
                with hub.lock:
                    hub.counters["subscriber_drops"] += 1
            hub.unsubscribe(sub)

    def camera_deleted(self, ip: str):
        hub = self._hubs.get(ip)
        if hub is not None:
            self._release_hub(hub, "camera_deleted")

    def _release_hub(self, hub: CameraHub, reason: str):
        with self._lock:
            if self._hubs.get(hub.ip) is hub:
                del self._hubs[hub.ip]
        hub.close_all(reason)
        with hub.lock:
            hub.released = True
            lo, hub.lo = hub.lo, None
            if lo is not None:
                hub.stopping.append(lo)
        if hub.ingest is not None:
            hub.ingest.close()
        if lo is not None:
            self._run_async(self._stop_and_forget, hub, lo, STOP_SIGINT_GRACE_S)

    def recorder_started(self, ip: str, token, variant: int):
        if not self._tokens_for(ip).register(token):
            return
        hub = self.get_hub(ip)
        if hub is None:
            return
        deadline = time.monotonic() + SPAWN_WAIT_S
        while hub.spawning and time.monotonic() < deadline:
            time.sleep(0.005)
        with hub.lock:
            procs = ([hub.lo] if hub.lo is not None else []) + list(hub.stopping)
            if hub.lo is not None:
                hub.stopping.append(hub.lo)
                hub.lo = None
        for p in procs:
            self._stop_and_forget(hub, p, HANDOVER_SIGINT_GRACE_S)

    def recorder_stopped(self, ip: str, token):
        self._tokens_for(ip).release(token)
        hub = self._hubs.get(ip)
        if hub is not None and hub.subs:
            self._submit_decision(hub)

    def _submit_decision(self, hub: CameraHub):
        with hub.lock:
            if hub.decision_pending or hub.released:
                return
            hub.decision_pending = True
        try:
            self._run_async(self._decide, hub)
        except Exception:
            with hub.lock:
                hub.decision_pending = False

    def _decide(self, hub: CameraHub):
        try:
            try:
                info = self.lookup(hub.ip)
            except Exception as e:
                self._rl("lookup-" + hub.ip, "live hub %s: camera lookup failed: %s", hub.ip, type(e).__name__)
                with hub.lock:
                    hub.next_try = max(hub.next_try, self.clock() + BACKOFF_MIN_S)
                return
            now = self.clock()
            with hub.lock:
                hub.cam_checked_at = now
                hub.always_recording = None if info is None else info.always_recording
            if info is None:
                self._release_hub(hub, "camera_gone")
            elif info.always_recording:
                self._detach_and_stop(hub)
            else:
                self._spawn_if_wanted(hub, info, now)
        except Exception as e:
            self._rl("decide-" + hub.ip, "live hub %s: decision failed: %s", hub.ip, type(e).__name__)
        finally:
            with hub.lock:
                hub.decision_pending = False

    def _spawn_if_wanted(self, hub: CameraHub, info: CameraInfo, now: float):
        with hub.lock:
            if (not hub.subs or hub.tokens.any() or hub.rec_feeding(now) or hub.lo is not None
                    or hub.spawning or hub.stopping or hub.released or now < hub.next_try):
                return
            hub.spawning = True
        proc = None
        error = None
        try:
            proc = self.process_factory(hub.ip, info.rtsp_url, hub.ports[LIVE_KIND])
        except Exception as e:
            error = type(e).__name__
        doomed = None
        with hub.lock:
            hub.spawning = False
            if proc is None:
                self._schedule_retry(hub, now, BACKOFF_RESET_UPTIME_S - 1)
            else:
                hub.counters["liveonly_starts"] += 1
                hub.lo_started_at = now
                hub.last_sub_gone = max(hub.last_sub_gone, now)
                if hub.tokens.any() or hub.released:
                    hub.stopping.append(proc)
                    doomed = proc
                else:
                    hub.lo = proc
        if error is not None:
            self._rl("spawn-" + hub.ip, "live hub %s: live-only spawn failed: %s", hub.ip, error)
        if doomed is not None:
            self._stop_and_forget(hub, doomed, HANDOVER_SIGINT_GRACE_S)

    def _schedule_retry(self, hub: CameraHub, now: float, uptime: float):
        if uptime > BACKOFF_RESET_UPTIME_S or hub.backoff is None:
            hub.backoff = BACKOFF_MIN_S
        else:
            hub.backoff = min(hub.backoff * 2, BACKOFF_MAX_S)
        hub.next_try = now + hub.backoff

    def _detach_and_stop(self, hub: CameraHub):
        with hub.lock:
            lo, hub.lo = hub.lo, None
            if lo is not None:
                hub.stopping.append(lo)
        if lo is not None:
            self._stop_and_forget(hub, lo, STOP_SIGINT_GRACE_S)

    def _stop_and_forget(self, hub: CameraHub, proc, grace: float):
        try:
            proc.stop(grace)
        finally:
            with hub.lock:
                hub.stopping = [p for p in hub.stopping if p is not proc]

    def _monitor_loop(self):
        while True:
            time.sleep(MONITOR_TICK_S)
            try:
                self.tick()
            except Exception as e:
                self._rl("monitor", "live hub monitor error: %s", type(e).__name__)

    def tick(self):
        for ip, tokens in list(self._tokens.items()):
            if tokens.prune():
                hub = self._hubs.get(ip)
                if hub is not None and hub.subs:
                    self._submit_decision(hub)
        for hub in list(self._hubs.values()):
            try:
                self._tick_hub(hub, self.clock())
            except Exception as e:
                self._rl("tick-" + hub.ip, "live hub %s: monitor error: %s", hub.ip, type(e).__name__)

    def _tick_hub(self, hub: CameraHub, now: float):
        if hub.ingest is not None and hub.ingest.restart_if_dead():
            with hub.lock:
                hub.counters["rx_restarts"] += 1
            self._rl("rx-dead-" + hub.ip, "live hub %s: rx thread was dead, restarted", hub.ip)

        exited = None
        to_stop = None
        with hub.lock:
            if hub.gop_valid and not hub.feeding(now):
                hub._invalidate_gop()
            lo = hub.lo
            if lo is not None and not lo.alive():
                exited = lo
                hub.lo = None
                self._schedule_retry(hub, now, now - (hub.lo_started_at or now))
            elif lo is not None and (
                    (not hub.subs and now - hub.last_sub_gone >= LINGER_S)
                    or (hub.last_rec_seen is not None and now - hub.last_rec_seen < FEEDER_FRESH_S)):
                to_stop = lo
                hub.stopping.append(lo)
                hub.lo = None
            needs_check = ((bool(hub.subs) or hub.lo is not None)
                           and now - hub.cam_checked_at >= REVALIDATE_S)
            needs_spawn = (bool(hub.subs) and not hub.tokens.any() and hub.lo is None and not hub.stopping
                           and not hub.spawning and now >= hub.next_try and hub.always_recording is not True)
        if exited is not None:
            rc = exited.returncode
            if rc != 0:
                logger.warning("live hub %s: live-only ffmpeg exited rc=%s: %s", hub.ip, rc,
                               exited.log_tail().replace("\n", " | "))
        if to_stop is not None:
            self._run_async(self._stop_and_forget, hub, to_stop, STOP_SIGINT_GRACE_S)
        if needs_check or needs_spawn:
            self._submit_decision(hub)
