import pathlib

import pytest

from app.services.streaming.live_hub import (CameraHub, FeederState, SLOT_COUNT, SlotTable, first_keyframe_index,
                                              parse_ts_packet)
from ts_helpers import (FakeClock, StreamBuilder, chunk, media_packet, pat_packet, pmt_packet, PMT_PID, VIDEO_PID,
                        TS)

FIXTURE = pathlib.Path(__file__).parent / "fixtures" / "testsrc.ts"


def scan(packets):
    st = FeederState()
    for p in packets:
        pid, pusi, rai, off, cc, hp = parse_ts_packet(p, 0)
        if pid == 0 or pid == st.pmt_pid:
            st.scan_psi(p, 0, pid, pusi, off)
    return st


def test_pat_pmt_and_video_pid_are_stored():
    pat, pmt = pat_packet(), pmt_packet(with_audio=True)
    st = scan([pat, pmt])
    assert st.pmt_pid == PMT_PID
    assert st.video_pid == VIDEO_PID
    assert st.pat == pat and st.pmt == pmt
    assert st.psi_prefix() == pat + pmt


def test_hevc_video_pid():
    st = scan([pat_packet(), pmt_packet(stream_type=0x24, video_pid=300)])
    assert st.video_pid == 300


def test_pmt_before_pat_is_not_stored():
    st = scan([pmt_packet(), pat_packet()])
    assert st.video_pid is None and st.psi_prefix() is None


@pytest.mark.parametrize("pusi,rai,pid,expected", [
    (True, True, VIDEO_PID, True),
    (True, False, VIDEO_PID, False),
    (False, True, VIDEO_PID, False),
    (True, True, 257, False),
])
def test_keyframe_needs_pusi_rai_on_video_pid(pusi, rai, pid, expected):
    data = pat_packet() + pmt_packet() + media_packet(pid, 0, pusi=pusi, rai=rai)
    st = FeederState()
    assert (first_keyframe_index(st, data, 3) == 2) is expected


def test_fixture_keyframes():
    data = FIXTURE.read_bytes()
    n = len(data) // TS
    st = FeederState()
    assert first_keyframe_index(st, data, n) == 3
    assert st.video_pid == 256 and st.psi_prefix() is not None


def feed_all(hub, clock, datagrams, kind="rec_a", dt=0.04):
    for d in datagrams:
        hub.feed(kind, d, clock())
        clock.advance(dt)


@pytest.mark.parametrize("per_datagram", [7, 348])
def test_no_cc_errors_and_psi_stored_for_both_datagram_sizes(per_datagram):
    clock = FakeClock()
    hub = CameraHub("192.0.2.1", 0, clock)
    feed_all(hub, clock, chunk(StreamBuilder().stream(frames=200, gop=25, packets_per_frame=6), per_datagram))
    assert hub.counters["cc_errors"] == 0
    assert hub.active == "rec_a"
    assert hub.feeders["rec_a"].video_pid == VIDEO_PID
    assert hub.gop_valid and hub.gop[0][:1] == b"\x47"


@pytest.mark.parametrize("per_datagram", [7, 348])
def test_fixture_chunked_reaches_subscriber_from_keyframe(per_datagram):
    clock = FakeClock()
    hub = CameraHub("192.0.2.1", 0, clock)
    sub = hub.subscribe(lambda: None)
    feed_all(hub, clock, chunk([FIXTURE.read_bytes()[i:i + TS] for i in range(0, len(FIXTURE.read_bytes()), TS)],
                               per_datagram), dt=0.001)
    items, reason = sub.drain()
    body = b"".join(items)
    assert reason is None and hub.counters["cc_errors"] == 0
    st = hub.feeders["rec_a"]
    assert parse_ts_packet(body, 0)[0] == 0 and parse_ts_packet(body, TS)[0] == st.pmt_pid
    assert parse_ts_packet(body, 2 * TS)[1:3] == (True, True)


def test_cc_errors_counted_but_duplicates_tolerated():
    clock = FakeClock()
    hub = CameraHub("192.0.2.1", 0, clock)
    b = StreamBuilder()
    pk = b.stream(frames=2)
    hub.feed("rec_a", b"".join(pk), clock())
    assert hub.counters["cc_errors"] == 0
    dup = media_packet(VIDEO_PID, b._cc[VIDEO_PID] - 1 & 15)
    hub.feed("rec_a", dup, clock())
    assert hub.counters["cc_errors"] == 0
    skipped = media_packet(VIDEO_PID, (b._cc[VIDEO_PID] + 2) & 15)
    hub.feed("rec_a", skipped, clock())
    assert hub.counters["cc_errors"] == 1


def test_slot_table_is_stable_unique_and_bounded():
    t = SlotTable()
    slots = [t.slot_for("10.0.%d.%d" % (i // 250, i % 250)) for i in range(SLOT_COUNT)]
    assert slots == list(range(SLOT_COUNT))
    assert t.slot_for("10.0.0.0") == 0
    assert t.slot_for("203.0.113.1") is None
    assert t.slot_for("203.0.113.1") is None


def test_hub_ports_are_below_ephemeral_rtp_range_and_distinct():
    from app.services.streaming.live_hub import live_only_port, recorder_port
    ports = [recorder_port(s, v) for s in range(SLOT_COUNT) for v in (0, 1)]
    ports += [live_only_port(s) for s in range(SLOT_COUNT)]
    assert len(ports) == len(set(ports)) == 3 * SLOT_COUNT
    assert min(ports) > 1024 and max(ports) < 5000
