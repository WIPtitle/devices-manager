import asyncio
import contextlib
import logging
from typing import AsyncGenerator

from app.utils.redact import mask_credentials

logger = logging.getLogger(__name__)

KILL_GRACE_S = 2.0


class FFmpegStreamer:
    def __init__(self, camera):
        self.camera = camera
        self.process = None
        self.running = False

    async def generate_stream(self) -> AsyncGenerator[bytes, None]:
        rtsp_url = self.camera.rtsp_url()

        cmd = [
            "ffmpeg",
            "-rtsp_transport", "tcp",
            "-i", rtsp_url,
            "-c:v", "copy",
            "-f", "mp4",
            "-movflags", "frag_keyframe+empty_moov+default_base_moof",
            "-frag_duration", "1000000",
            "-"
        ]

        self.process = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL
        )

        process = self.process
        self.running = True

        try:
            while self.running:
                chunk = await process.stdout.read(65536)
                if not chunk:
                    break
                yield chunk

        except Exception as e:
            logger.error(f"Stream error for {self.camera.ip}: {mask_credentials(str(e))}")
        finally:
            self.cleanup()
            await self._reap(process)

    def cleanup(self):
        self.running = False
        process = self.process
        if process is None or process.returncode is not None:
            return
        try:
            process.terminate()
        except ProcessLookupError:
            return
        try:
            asyncio.get_running_loop().call_later(KILL_GRACE_S, self._kill, process)
        except RuntimeError:
            self._kill(process)

    @staticmethod
    def _kill(process):
        if process.returncode is None:
            try:
                process.kill()
            except ProcessLookupError:
                pass

    async def _reap(self, process):
        try:
            await asyncio.wait_for(process.wait(), KILL_GRACE_S)
        except asyncio.TimeoutError:
            self._kill(process)
            await process.wait()
        if self.process is process:
            self.process = None


class FFmpegStreamManager:
    def __init__(self):
        self.streamers = {}

    async def get_stream(self, camera) -> AsyncGenerator[bytes, None]:
        stream_key = camera.ip

        if stream_key in self.streamers:
            self.streamers[stream_key].cleanup()

        streamer = FFmpegStreamer(camera)
        self.streamers[stream_key] = streamer

        try:
            async with contextlib.aclosing(streamer.generate_stream()) as chunks:
                async for chunk in chunks:
                    yield chunk
        finally:
            if stream_key in self.streamers and self.streamers[stream_key] == streamer:
                del self.streamers[stream_key]

    def cleanup_stream(self, camera_ip: str):
        if camera_ip in self.streamers:
            self.streamers[camera_ip].cleanup()
            del self.streamers[camera_ip]

    def cleanup_all(self):
        for streamer in self.streamers.values():
            streamer.cleanup()
        self.streamers.clear()