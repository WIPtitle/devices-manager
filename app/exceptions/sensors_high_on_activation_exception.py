from typing import Any, Dict, List


class SensorsHighOnActivationException(Exception):
    def __init__(self, sensors: List[Dict[str, Any]]):
        self.sensors = sensors
        self.message = "Cannot activate: some check-on-activation sensors are open (HIGH)"
        super().__init__(self.message)
