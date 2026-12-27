from abc import ABC, abstractmethod
from typing import Sequence
from app.models.camera import Camera
from app.models.device_group import DeviceGroup, DeviceGroupSensorDto, DeviceGroupSensorLinkInputDto
from app.models.sensor import Sensor


class DeviceGroupRepository(ABC):
    @abstractmethod
    def create_device_group(self, device_group: DeviceGroup) -> DeviceGroup:
        pass

    @abstractmethod
    def delete_device_group(self, group_id: int):
        pass

    @abstractmethod
    def update_device_group(self, group: DeviceGroup) -> DeviceGroup:
        pass

    @abstractmethod
    def find_device_group_by_id(self, device_group_id: int) -> DeviceGroup:
        pass

    @abstractmethod
    def find_device_group_sensors_by_id(self, device_group_id: int) -> Sequence[Sensor]:
        pass

    @abstractmethod
    def find_device_group_sensors_with_flags(self, device_group_id: int) -> Sequence[DeviceGroupSensorDto]:
        pass

    @abstractmethod
    def find_check_on_activation_sensors(self, device_group_id: int) -> Sequence[Sensor]:
        pass

    @abstractmethod
    def update_device_group_sensors_by_id(self, device_group_id: int,
                                          sensor_links: Sequence[DeviceGroupSensorLinkInputDto]) -> Sequence[DeviceGroupSensorDto]:
        pass

    @abstractmethod
    def find_device_group_cameras_by_id(self, device_group_id: int) -> Sequence[Camera]:
        pass

    @abstractmethod
    def update_device_group_cameras_by_id(self, device_group_id: int, camera_ips: Sequence[str]) -> Sequence[Camera]:
        pass

    @abstractmethod
    def find_all_devices_groups(self) -> Sequence[DeviceGroup]:
        pass

    @abstractmethod
    def update_device_groups_order(self, group_ids: Sequence[int]) -> Sequence[DeviceGroup]:
        pass

    @abstractmethod
    def find_listening_device_group(self) -> DeviceGroup:
        pass

    @abstractmethod
    def are_all_groups_idle(self) -> bool:
        pass