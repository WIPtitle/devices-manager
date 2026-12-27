import itertools

TS = 188
PMT_PID = 4096
VIDEO_PID = 256
AUDIO_PID = 257


def _pad(header, payload):
    return header + payload + b"\xff" * (TS - len(header) - len(payload))


def pat_packet(cc=0, pmt_pid=PMT_PID):
    section = bytes([0x00, 0xB0, 0x0D, 0x00, 0x01, 0xC1, 0x00, 0x00, 0x00, 0x01,
                     0xE0 | (pmt_pid >> 8), pmt_pid & 0xFF, 0, 0, 0, 0])
    return _pad(bytes([0x47, 0x40, 0x00, 0x10 | (cc & 15)]), b"\x00" + section)


def pmt_packet(cc=0, pmt_pid=PMT_PID, video_pid=VIDEO_PID, stream_type=0x1B, with_audio=False):
    streams = bytes([stream_type, 0xE0 | (video_pid >> 8), video_pid & 0xFF, 0xF0, 0x00])
    if with_audio:
        streams = bytes([0x0F, 0xE0 | (AUDIO_PID >> 8), AUDIO_PID & 0xFF, 0xF0, 0x00]) + streams
    length = 9 + len(streams) + 4
    section = bytes([0x02, 0xB0 | (length >> 8), length & 0xFF, 0x00, 0x01, 0xC1, 0x00, 0x00,
                     0xE0 | (video_pid >> 8), video_pid & 0xFF, 0xF0, 0x00]) + streams + b"\x00" * 4
    return _pad(bytes([0x47, 0x40 | (pmt_pid >> 8), pmt_pid & 0xFF, 0x10 | (cc & 15)]), b"\x00" + section)


def media_packet(pid=VIDEO_PID, cc=0, pusi=False, rai=False, fill=0xAA, adaptation_only=False):
    b1 = (0x40 if pusi else 0) | (pid >> 8)
    if adaptation_only:
        return bytes([0x47, b1, pid & 0xFF, 0x20 | (cc & 15), 183, 0x00]) + b"\xff" * 182
    if rai:
        header = bytes([0x47, b1, pid & 0xFF, 0x30 | (cc & 15), 1, 0x40])
    else:
        header = bytes([0x47, b1, pid & 0xFF, 0x10 | (cc & 15)])
    payload = b"\x00\x00\x01\xe0" + bytes([fill]) * (TS - len(header) - 4)
    return header + payload


class StreamBuilder:
    def __init__(self, with_psi=True):
        self._cc = {}
        self.with_psi = with_psi

    def cc(self, pid):
        v = self._cc.get(pid, 0)
        self._cc[pid] = (v + 1) & 15
        return v

    def psi(self):
        return [pat_packet(self.cc(0)), pmt_packet(self.cc(PMT_PID))]

    def frame(self, keyframe, packets=3, pid=VIDEO_PID):
        out = [media_packet(pid, self.cc(pid), pusi=True, rai=keyframe)]
        out += [media_packet(pid, self.cc(pid)) for _ in range(packets - 1)]
        return out

    def stream(self, frames, gop=5, packets_per_frame=3):
        pk = list(self.psi()) if self.with_psi else []
        for i in range(frames):
            pk += self.frame(i % gop == 0, packets_per_frame)
        return pk


def chunk(packets, per_datagram):
    it = iter(packets)
    while True:
        block = list(itertools.islice(it, per_datagram))
        if not block:
            return
        yield b"".join(block)


class FakeClock:
    def __init__(self, t=1000.0):
        self.t = t

    def __call__(self):
        return self.t

    def advance(self, dt):
        self.t += dt
