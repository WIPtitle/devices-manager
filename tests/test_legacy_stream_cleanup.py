import pytest

pytestmark = pytest.mark.filterwarnings("ignore::pytest.PytestUnraisableExceptionWarning")

import asyncio
import sys

import app.services.streaming.ffmpeg_streamer as fs
from app.models.camera import Camera

CHILD = ("import signal,sys\nsignal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
         "while True:\n sys.stdout.buffer.write(b'x'*65536); sys.stdout.buffer.flush()\n")


def make(monkeypatch):
    procs = []
    real = asyncio.create_subprocess_exec

    async def fake_exec(*cmd, **kw):
        p = await real(sys.executable, "-c", CHILD, **kw)
        procs.append(p)
        return p

    monkeypatch.setattr(fs.asyncio, "create_subprocess_exec", fake_exec)
    monkeypatch.setattr(fs, "KILL_GRACE_S", 0.3)
    return procs


def camera():
    return Camera(ip="192.0.2.10", port=554, username="u", password="p", path="s", name="c", always_recording=False)


def test_client_disconnect_kills_sigterm_ignoring_ffmpeg_and_reaps(monkeypatch):
    procs = make(monkeypatch)

    async def main():
        s = fs.FFmpegStreamer(camera())
        gen = s.generate_stream()
        await gen.__anext__()
        await gen.aclose()
        return procs[0].returncode

    assert asyncio.run(main()) == -9


def test_second_viewer_replaces_first_and_first_process_dies(monkeypatch):
    procs = make(monkeypatch)

    async def main():
        m = fs.FFmpegStreamManager()
        g1 = m.get_stream(camera())
        await g1.__anext__()
        g2 = m.get_stream(camera())
        await g2.__anext__()
        await asyncio.sleep(0.8)
        first = procs[0].returncode
        await g2.aclose()
        await g1.aclose()
        return first, procs[1].returncode

    first, second = asyncio.run(main())
    assert first == -9 and second == -9
