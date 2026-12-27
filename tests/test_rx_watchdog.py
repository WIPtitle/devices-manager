import socket

import pytest
import time

from app.services.streaming.live_hub import CameraInfo, LiveHub, camera_slot, live_only_port
from ts_helpers import StreamBuilder

IP = "192.0.2.77"


def wait_for(cond, timeout=5.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(0.02)
    return False


@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")
def test_monitor_restarts_dead_rx_thread_and_subscribers_resume():
    hub = LiveHub(lambda ip: CameraInfo(ip, "rtsp://x", True))
    try:
        ch = hub.get_hub(IP)
        assert ch is not None
        sender = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        target = ("127.0.0.1", live_only_port(camera_slot(IP)))
        real_feed = ch.feed

        def dying_feed(*a):
            raise SystemExit

        ch.feed = dying_feed
        sender.sendto(b"\x47" + b"\x00" * 187, target)
        assert wait_for(lambda: not ch.ingest.alive())
        ch.feed = real_feed

        sub = hub.subscribe(IP, lambda: None)
        hub.tick()
        assert ch.ingest.alive()
        assert ch.counters["rx_restarts"] == 1
        assert hub.state(IP, CameraInfo(IP, "", True))["counters"]["rx_restarts"] == 1

        b = StreamBuilder()
        sender.sendto(b"".join(b.stream(5)), target)
        assert wait_for(lambda: sub.drain()[0] or ch.active == "live")
        assert ch.active == "live"
        assert ch.counters["datagrams"] == 1
        sender.close()
    finally:
        hub.stop()
