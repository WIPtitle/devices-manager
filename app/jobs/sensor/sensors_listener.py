from abc import abstractmethod
from typing import List
from app.models.sensor import Sensor


class SensorsListener:
    @abstractmethod
    def stop(self):
        pass

    @abstractmethod
    def add_sensor(self, sensor: Sensor):
        pass

    @abstractmethod
    def update_sensor(self, sensor: Sensor):
        pass

    @abstractmethod
    def remove_sensor(self, sensor: Sensor):
        pass

    @abstractmethod
    def get_status_by_sensor(self, sensor: Sensor) -> int:
        """Returns 0 for LOW, 1 for HIGH"""
        pass

    @abstractmethod
    def get_cached_status_by_sensor(self, sensor: Sensor) -> int | None:
        """Returns the last known state without any network access, or None"""
        pass

    @abstractmethod
    def get_available_servers(self) -> List[str]:
        """Get list of available GPIO monitor servers"""
        pass