from typing import Sequence
from sqlalchemy import func, update
from sqlmodel import select

from app.exceptions.bad_request_exception import BadRequestException
from app.exceptions.not_found_exception import NotFoundException
from app.models.camera import Camera
from app.models.device_group import (
    DeviceGroup,
    DeviceGroupSensorDto,
    DeviceGroupSensorLink,
    DeviceGroupSensorLinkInputDto,
)
from app.models.enums.device_group_status import DeviceGroupStatus
from app.models.sensor import Sensor
from app.repositories.device_group.device_group_repository import DeviceGroupRepository


class DeviceGroupRepositoryImpl(DeviceGroupRepository):
    def __init__(self, database_connector):
        self.database_connector = database_connector

    def create_device_group(self, device_group: DeviceGroup):
        session = self.database_connector.get_new_session()
        max_position = session.exec(select(func.max(DeviceGroup.position))).first()
        device_group.position = 0 if max_position is None else max_position + 1
        session.add(device_group)
        session.commit()
        session.refresh(device_group)
        session.close()
        return device_group

    def update_device_group(self, group: DeviceGroup):
        statement = select(DeviceGroup).where(DeviceGroup.id == group.id)
        session = self.database_connector.get_new_session()
        device_group = session.exec(statement).unique().first()
        if device_group is None:
            raise NotFoundException("Device group was not found")

        device_group.status = group.status
        device_group.name = group.name
        device_group.wait_to_start_alarm = group.wait_to_start_alarm
        device_group.wait_to_fire_alarm = group.wait_to_fire_alarm
        device_group.arming_session_id = group.arming_session_id

        session.commit()
        session.refresh(device_group)
        session.close()
        return device_group

    def delete_device_group(self, group_id: int):
        statement = select(DeviceGroup).where(DeviceGroup.id == group_id)
        session = self.database_connector.get_new_session()
        device_group = session.exec(statement).unique().first()
        if device_group is None:
            raise NotFoundException("Device group was not found")

        session.delete(device_group)
        session.commit()
        session.close()
        return device_group

    def find_device_group_by_id(self, device_group_id: int) -> DeviceGroup:
        statement = select(DeviceGroup).where(DeviceGroup.id == device_group_id)
        session = self.database_connector.get_new_session()
        device_group = session.exec(statement).unique().first()
        session.close()
        if device_group is None:
            raise NotFoundException("Device group was not found")
        return device_group

    def find_device_group_sensors_by_id(self, device_group_id: int) -> Sequence[Sensor]:
        statement = select(DeviceGroup).where(DeviceGroup.id == device_group_id)
        session = self.database_connector.get_new_session()
        device_group = session.exec(statement).first()
        if device_group is None:
            raise NotFoundException("Device group was not found")
        sensors = device_group.sensors
        session.close()
        return sensors

    def find_device_group_sensors_with_flags(self, device_group_id: int) -> Sequence[DeviceGroupSensorDto]:
        session = self.database_connector.get_new_session()
        group_exists = session.exec(select(DeviceGroup.id).where(DeviceGroup.id == device_group_id)).first()
        if group_exists is None:
            session.close()
            raise NotFoundException("Device group was not found")

        statement = (
            select(Sensor, DeviceGroupSensorLink.check_on_activation)
            .join(DeviceGroupSensorLink, DeviceGroupSensorLink.sensor_id == Sensor.id)
            .where(DeviceGroupSensorLink.device_group_id == device_group_id)
        )
        rows = session.exec(statement).all()
        result = [DeviceGroupSensorDto.from_sensor(sensor, check_on_activation) for sensor, check_on_activation in rows]
        session.close()
        return result

    def find_check_on_activation_sensors(self, device_group_id: int) -> Sequence[Sensor]:
        session = self.database_connector.get_new_session()
        statement = (
            select(Sensor)
            .join(DeviceGroupSensorLink, DeviceGroupSensorLink.sensor_id == Sensor.id)
            .where(
                DeviceGroupSensorLink.device_group_id == device_group_id,
                DeviceGroupSensorLink.check_on_activation == True,  # noqa: E712 (SQL boolean predicate)
            )
        )
        sensors = session.exec(statement).unique().all()
        session.close()
        return sensors

    def update_device_group_sensors_by_id(self, device_group_id: int,
                                          sensor_links: Sequence[DeviceGroupSensorLinkInputDto]) -> Sequence[DeviceGroupSensorDto]:
        session = self.database_connector.get_new_session()
        group_exists = session.exec(select(DeviceGroup.id).where(DeviceGroup.id == device_group_id)).first()
        if group_exists is None:
            session.close()
            raise NotFoundException("Device group was not found")

        # Deduplicate incoming links by sensor_id (last one wins) to avoid PK collisions.
        wanted: dict[str, bool] = {}
        for link in sensor_links:
            wanted[link.sensor_id] = bool(link.check_on_activation)

        # Only keep links to sensors that actually exist.
        if wanted:
            existing_sensor_ids = set(
                session.exec(select(Sensor.id).where(Sensor.id.in_(list(wanted.keys())))).all()
            )
        else:
            existing_sensor_ids = set()

        # Replace all existing links for this group.
        current_links = session.exec(
            select(DeviceGroupSensorLink).where(DeviceGroupSensorLink.device_group_id == device_group_id)
        ).all()
        for current in current_links:
            session.delete(current)
        session.flush()

        for sensor_id, check_on_activation in wanted.items():
            if sensor_id not in existing_sensor_ids:
                continue
            session.add(DeviceGroupSensorLink(
                device_group_id=device_group_id,
                sensor_id=sensor_id,
                check_on_activation=check_on_activation,
            ))

        session.commit()
        session.close()
        return self.find_device_group_sensors_with_flags(device_group_id)

    def find_device_group_cameras_by_id(self, device_group_id: int) -> Sequence[Camera]:
        statement = select(DeviceGroup).where(DeviceGroup.id == device_group_id)
        session = self.database_connector.get_new_session()
        device_group = session.exec(statement).first()
        if device_group is None:
            raise NotFoundException("Device group was not found")
        cameras = device_group.cameras
        session.close()
        return cameras

    def update_device_group_cameras_by_id(self, device_group_id: int, camera_ips: Sequence[str]) -> Sequence[Camera]:
        statement = select(DeviceGroup).where(DeviceGroup.id == device_group_id)
        session = self.database_connector.get_new_session()
        device_group = session.exec(statement).unique().first()
        if device_group is None:
            raise NotFoundException("Device group was not found")

        statement = select(Camera).where(Camera.ip.in_(camera_ips))
        new_cameras = session.exec(statement).unique().all()

        device_group.cameras = new_cameras

        session.commit()
        session.refresh(device_group)
        cameras = device_group.cameras
        session.close()
        return cameras

    def find_all_devices_groups(self) -> Sequence[DeviceGroup]:
        statement = select(DeviceGroup).order_by(DeviceGroup.position, DeviceGroup.id)
        session = self.database_connector.get_new_session()
        device_groups = session.exec(statement).unique().all()
        session.close()
        return device_groups

    def update_device_groups_order(self, group_ids: Sequence[int]) -> Sequence[DeviceGroup]:
        session = self.database_connector.get_new_session()
        try:
            existing = session.exec(
                select(DeviceGroup.id).order_by(DeviceGroup.position, DeviceGroup.id)
            ).all()
            if len(set(group_ids)) != len(group_ids):
                raise BadRequestException("Duplicate group ids in order")
            unknown = set(group_ids) - set(existing)
            if unknown:
                raise BadRequestException(f"Unknown group ids: {sorted(unknown)}")
            listed = set(group_ids)
            final_order = list(group_ids) + [group_id for group_id in existing if group_id not in listed]
            for group_id, position in sorted((group_id, position) for position, group_id in enumerate(final_order)):
                session.execute(update(DeviceGroup).where(DeviceGroup.id == group_id).values(position=position))
            session.commit()
        finally:
            session.close()
        return self.find_all_devices_groups()

    def find_listening_device_group(self) -> DeviceGroup:
        statement = select(DeviceGroup).where(DeviceGroup.status == DeviceGroupStatus.LISTENING)
        session = self.database_connector.get_new_session()
        device_group = session.exec(statement).unique().first()
        session.close()
        if device_group is None:
            raise NotFoundException("Active device group was not found")
        return device_group

    def are_all_groups_idle(self) -> bool:
        statement = select(DeviceGroup).where(DeviceGroup.status != DeviceGroupStatus.IDLE)
        session = self.database_connector.get_new_session()
        device_group = session.exec(statement).unique().first()
        session.close()
        return device_group is None