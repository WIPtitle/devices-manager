import logging
from typing import Sequence

from app.exceptions.bad_request_exception import BadRequestException
from app.models.camera import Camera
from app.models.recording import RecordingInputDto, Recording
from app.repositories.camera.camera_repository import CameraRepository
from app.services.camera.camera_service import CameraService
from app.services.recording.recording_service import RecordingService
from app.utils.redact import mask_credentials

logger = logging.getLogger(__name__)


class CameraServiceImpl(CameraService):
    def __init__(self, camera_repository: CameraRepository, recording_service: RecordingService):
        self.camera_repository = camera_repository
        self.recording_service = recording_service
        self._start_initial_recordings()

    def _start_initial_recordings(self):
        logger.info("Starting initial recordings for always-on cameras...")
        cameras = self.camera_repository.find_all()
        started_count = 0

        for camera in cameras:
            if camera.always_recording:
                try:
                    if not self.recording_service.is_recording(camera.ip):
                        self.recording_service.create_and_start_recording(
                            Recording.from_dto(RecordingInputDto(
                                camera_ip=camera.ip,
                                always_recording=True
                            ))
                        )
                        started_count += 1
                        logger.info(f"Started recording for camera {camera.ip}")
                    else:
                        logger.info(f"Camera {camera.ip} already recording")
                except Exception as e:
                    logger.error(f"Failed to start recording for camera {camera.ip}: {mask_credentials(str(e))}")

        logger.info(f"Initial recording startup complete. Started {started_count} recordings.")

    def get_by_ip(self, ip: str) -> Camera:
        return self.camera_repository.find_by_ip(ip)

    @staticmethod
    def _normalize_host(host: str) -> str:
        if host in ("localhost", "127.0.0.1"):
            return "host.docker.internal"
        return host

    def create(self, camera: Camera) -> Camera:
        camera.ip = self._normalize_host(camera.ip)
        if not camera.is_reachable():
            raise BadRequestException("Camera is not reachable")

        if camera.detection_mode is not None:
            if camera.detection_mode not in ("motion", "motion+person"):
                raise BadRequestException("detection_mode must be 'motion', 'motion+person', or null")
            if not camera.always_recording:
                raise BadRequestException("detection_mode requires always_recording to be enabled")

        camera = self.camera_repository.create(camera)

        if camera.always_recording:
            try:
                self.recording_service.create_and_start_recording(
                    Recording.from_dto(RecordingInputDto(
                        camera_ip=camera.ip,
                        always_recording=True
                    ))
                )
                logger.info(f"Started recording for new camera {camera.ip}")
            except Exception as e:
                logger.error(f"Failed to start recording for new camera {camera.ip}: {mask_credentials(str(e))}")

        return camera

    def update(self, camera: Camera) -> Camera:
        updated_camera = self.camera_repository.update(camera)
        logger.info(f"Updated camera {camera.ip}")
        return updated_camera

    def delete_by_ip(self, ip: str) -> Camera:
        camera = self.camera_repository.delete_by_ip(ip)
        try:
            self.recording_service.stop_by_camera_ip(ip)
        except Exception as e:
            logger.error(f"Error stopping recording for deleted camera {ip}: {mask_credentials(str(e))}")
        return camera

    def get_all(self) -> Sequence[Camera]:
        return self.camera_repository.find_all()