from app.services.streaming.live_hub import (CameraHub, GOP_MAX_BYTES, SUBSCRIBER_MAX_BYTES, Subscriber, TS_PACKET)
from ts_helpers import FakeClock, StreamBuilder, chunk, media_packet, VIDEO_PID


def make_hub():
    clock = FakeClock()
    return CameraHub("192.0.2.1", 0, clock), clock


def gop_stream(builder, frames=5, ppf=3):
    return b"".join(builder.stream(frames=frames, gop=frames, packets_per_frame=ppf))


def test_cold_start_subscriber_gets_psi_prefix_then_keyframe():
    hub, clock = make_hub()
    sub = hub.subscribe(lambda: None)
    b = StreamBuilder(with_psi=False)
    hub.feed("rec_a", b"".join(StreamBuilder().psi()), clock())
    assert sub.drain() == ([], None)
    hub.feed("rec_a", b"".join(b.psi()) + b"".join(b.frame(True)), clock())
    items, _ = sub.drain()
    st = hub.feeders["rec_a"]
    body = b"".join(items)
    assert body.startswith(st.pat + st.pmt)
    assert hub.counters["psi_prefixed"] == 1
    clock.advance(0.04)
    nxt = b"".join(b.frame(False))
    hub.feed("rec_a", nxt, clock())
    assert b"".join(sub.drain()[0]) == nxt


def test_mid_datagram_keyframe_starts_subscriber_at_keyframe_packet():
    hub, clock = make_hub()
    b = StreamBuilder()
    hub.feed("rec_a", b"".join(b.psi()) + b"".join(b.frame(True)), clock())
    clock.advance(0.04)
    sub = hub.subscribe(lambda: None)
    sub.drain()
    clock.advance(0.04)
    tail = b"".join(b.frame(False, 2))
    key = b"".join(b.frame(True, 2))
    hub.feed("rec_a", tail + key, clock())
    assert b"".join(sub.drain()[0]) == tail + key
    sub3 = hub.subscribe(lambda: None)
    body = b"".join(sub3.drain()[0])
    st = hub.feeders["rec_a"]
    assert body == st.pat + st.pmt + key


def test_gop_cache_starts_at_last_keyframe():
    hub, clock = make_hub()
    b = StreamBuilder()
    pk = b.stream(frames=12, gop=5)
    for d in chunk(pk, 4):
        hub.feed("rec_a", d, clock())
        clock.advance(0.01)
    sub = hub.subscribe(lambda: None)
    body = b"".join(sub.drain()[0])
    st = hub.feeders["rec_a"]
    assert body.startswith(st.pat + st.pmt)
    media = body[len(st.pat + st.pmt):]
    assert media[1] & 0x40 and media[5] & 0x40
    assert len(media) == 6 * TS_PACKET


def test_gop_cache_is_bounded_and_invalidated_on_overflow():
    hub, clock = make_hub()
    b = StreamBuilder()
    hub.feed("rec_a", b"".join(b.psi()) + b"".join(b.frame(True)), clock())
    block = b"".join(media_packet(VIDEO_PID, b.cc(VIDEO_PID)) for _ in range(348))
    for _ in range(GOP_MAX_BYTES // len(block) + 2):
        clock.advance(0.01)
        hub.feed("rec_a", block, clock())
        assert hub.gop_bytes <= GOP_MAX_BYTES + len(block)
    assert not hub.gop_valid and hub.gop == []
    assert hub.counters["gop_overflows"] == 1
    late = hub.subscribe(lambda: None)
    assert late.drain() == ([], None)
    clock.advance(0.01)
    hub.feed("rec_a", b"".join(b.frame(True)), clock())
    assert late.drain()[0] != []
    assert hub.gop_valid


def test_stale_gop_not_served():
    hub, clock = make_hub()
    b = StreamBuilder()
    hub.feed("rec_a", b"".join(b.stream(5)), clock())
    clock.advance(2.0)
    sub = hub.subscribe(lambda: None)
    assert sub.drain() == ([], None)
    assert not hub.gop_valid


def test_feeder_switch_closes_started_subscribers_and_reconnect_starts_with_psi():
    hub, clock = make_hub()
    b = StreamBuilder()
    hub.feed("live", b"".join(b.stream(5)), clock())
    sub = hub.subscribe(lambda: None)
    sub.drain()
    clock.advance(3.0)
    b2 = StreamBuilder()
    hub.feed("rec_b", b"".join(b2.stream(5)), clock())
    items, reason = sub.drain()
    assert reason == "feeder_switch"
    assert hub.active == "rec_b"
    again = hub.subscribe(lambda: None)
    body = b"".join(again.drain()[0])
    st = hub.feeders["rec_b"]
    assert body.startswith(st.pat + st.pmt)


def test_overflow_drops_only_the_slow_subscriber_without_waiting():
    hub, clock = make_hub()
    b = StreamBuilder()
    hub.feed("rec_a", b"".join(b.stream(5)), clock())
    slow, fast = hub.subscribe(lambda: None), hub.subscribe(lambda: None)
    block = b"".join(media_packet(VIDEO_PID, b.cc(VIDEO_PID)) for _ in range(348))
    received = 0
    for _ in range(SUBSCRIBER_MAX_BYTES // len(block) + 3):
        clock.advance(0.01)
        hub.feed("rec_a", block, clock())
        received += sum(len(x) for x in fast.drain()[0])
    assert slow.close_reason == "overflow"
    assert slow not in hub.subs and fast in hub.subs
    assert fast.close_reason is None and received > SUBSCRIBER_MAX_BYTES
    assert hub.counters["subscriber_drops"] == 1
    assert slow.drain() == ([], "overflow")


def test_wakeups_are_coalesced():
    wakes = []
    sub = Subscriber(lambda: wakes.append(1))
    for _ in range(10):
        sub.push(b"x")
    assert len(wakes) == 1
    sub.drain()
    sub.push(b"y")
    assert len(wakes) == 2


def test_active_feeder_wins_while_fresh_and_stale_recorder_is_ignored():
    hub, clock = make_hub()
    b1, b2 = StreamBuilder(), StreamBuilder()
    hub.feed("rec_a", b"".join(b1.stream(5)), clock())
    sub = hub.subscribe(lambda: None)
    sub.drain()
    for _ in range(20):
        clock.advance(0.05)
        hub.feed("rec_b", b"".join(b2.stream(5)), clock())
        hub.feed("live", b"".join(b2.stream(5)), clock())
        hub.feed("rec_a", b"".join(b1.frame(False)), clock())
    assert hub.active == "rec_a"
    assert hub.counters["ignored_datagrams"] == 40
    assert sub.close_reason is None


def test_feeder_takes_over_after_active_goes_stale_only_on_keyframe():
    hub, clock = make_hub()
    b1, b2 = StreamBuilder(), StreamBuilder()
    hub.feed("rec_a", b"".join(b1.stream(5)), clock())
    clock.advance(1.6)
    hub.feed("live", b"".join(b2.frame(False)), clock())
    assert hub.active == "rec_a" and hub.counters["datagrams_waiting_keyframe"] == 1
    hub.feed("live", b"".join(b2.stream(5)), clock())
    assert hub.active == "live"
    assert hub.counters["feeder_switches"] == 2


def test_initial_gop_burst_does_not_count_against_the_subscriber_limit():
    hub, clock = make_hub()
    b = StreamBuilder()
    hub.feed("rec_a", b"".join(b.psi()) + b"".join(b.frame(True)), clock())
    block = b"".join(media_packet(VIDEO_PID, b.cc(VIDEO_PID)) for _ in range(348))
    for _ in range(3 * 1024 * 1024 // len(block) + 1):
        clock.advance(0.01)
        hub.feed("rec_a", block, clock())
    assert 2 * 1024 * 1024 < hub.gop_bytes <= GOP_MAX_BYTES and hub.gop_valid
    sub = hub.subscribe(lambda: None)
    items, reason = sub.drain()
    assert reason is None and sum(len(x) for x in items) > SUBSCRIBER_MAX_BYTES
    assert sub in hub.subs
    clock.advance(0.01)
    hub.feed("rec_a", block, clock())
    assert sub.close_reason is None


def test_concurrent_subscribe_unsubscribe_during_feeder_switches():
    import threading
    hub, clock = make_hub()
    b1, b2 = StreamBuilder(), StreamBuilder()
    stop = threading.Event()
    errors = []

    def feeder():
        t = 0.0
        try:
            for i in range(300):
                kind, b = ("rec_a", b1) if (i // 50) % 2 == 0 else ("rec_b", b2)
                t += 0.01 if i % 50 else 2.0
                hub.feed(kind, b"".join(b.stream(frames=5)), t)
        except Exception as e:
            errors.append(e)
        finally:
            stop.set()

    def churn():
        try:
            while not stop.is_set():
                s = hub.subscribe(lambda: None)
                s.drain()
                hub.unsubscribe(s)
        except Exception as e:
            errors.append(e)

    clock.t = 0.0
    threads = [threading.Thread(target=feeder)] + [threading.Thread(target=churn) for _ in range(4)]
    [t.start() for t in threads]
    [t.join(20) for t in threads]
    assert not errors and not any(t.is_alive() for t in threads)
    assert hub.counters["feeder_switches"] >= 5
    assert hub.subs == set()
