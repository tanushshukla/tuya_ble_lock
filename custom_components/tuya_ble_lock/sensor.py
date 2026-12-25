"""Sensor platform for Tuya BLE lock."""

from __future__ import annotations

from homeassistant.components.sensor import SensorEntity, SensorDeviceClass, SensorStateClass
from homeassistant.const import PERCENTAGE
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.restore_state import RestoreEntity

from .entity import TuyaBLELockEntity
from .models import TuyaBLELockData
from .observations import REPORT_TIMES

_CLOUD_KEYS = ('cloud_status', 'cloud_coverage', 'cloud_last_sync', 'cloud_method',
               'cloud_method_time', 'cloud_alarm_time', *REPORT_TIMES.values())


async def async_setup_entry(hass, entry, async_add_entities):
    data: TuyaBLELockData = entry.runtime_data
    entities = []
    for mac, coordinator in data.coordinators.items():
        profile = coordinator.profile or {}
        entities_cfg = profile.get("entities", {})
        if "battery_sensor" in entities_cfg:
            entities.append(TuyaBLEBatterySensor(coordinator, entry))
        if profile.get('monitor_only'):
            entities.append(MotorReport(coordinator, entry))
            for key in getattr(coordinator, 'diagnostic_keys', ()):
                entities.append(MonitorDiagnostic(coordinator, entry, key))
            if mac in getattr(data, 'cloud_monitors', {}):
                entities.extend(MonitorDiagnostic(coordinator, entry, key) for key in _CLOUD_KEYS)
                entities.append(CloudActivity(coordinator, entry, 'cloud_activity'))
    if entities:
        async_add_entities(entities)


BATTERY_STATE_TO_PERCENT = {
    "high": 100,
    "medium": 50,
    "low": 25,
    "exhausted": 5,
}


class TuyaBLEBatterySensor(TuyaBLELockEntity, SensorEntity, RestoreEntity):
    _attr_name = "Battery"
    _attr_device_class = SensorDeviceClass.BATTERY
    _attr_native_unit_of_measurement = PERCENTAGE
    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(self, coordinator, entry):
        super().__init__(coordinator, entry)
        if coordinator.profile.get('monitor_only'):
            self._attr_name = 'Last battery report'
            self._attr_entity_category = EntityCategory.DIAGNOSTIC

    @property
    def unique_id(self):
        return f"{self._mac}_battery"

    @property
    def native_value(self) -> int | None:
        pct = self.coordinator.state.get("battery_percent")
        if pct is not None:
            return pct
        state = self.coordinator.state.get("battery_state")
        if state:
            return BATTERY_STATE_TO_PERCENT.get(state)
        return None

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        if self.coordinator.profile.get('monitor_only'):
            return
        if self.coordinator.state.get("battery_percent") is None:
            last = await self.async_get_last_state()
            if last and last.state not in (None, "unknown", "unavailable"):
                try:
                    self.coordinator.state["battery_percent"] = int(float(last.state))
                except (ValueError, TypeError):
                    pass


class MotorReport(TuyaBLELockEntity, SensorEntity):
    _attr_name = 'Last motor report (raw)'
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    @property
    def unique_id(self):
        return f'{self._mac}_motor_report'

    @property
    def native_value(self):
        return self.coordinator.state.get('motor_report')


class MonitorDiagnostic(TuyaBLELockEntity, SensorEntity):
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator, entry, key: str):
        super().__init__(coordinator, entry)
        self._attr_unique_id = f'{self._mac}_{key}'
        self._attr_translation_key = key
        if key in ('last_contact', 'cloud_last_sync') or key.endswith('_time'):
            self._attr_device_class = SensorDeviceClass.TIMESTAMP

    @property
    def native_value(self):
        return self.coordinator.state[self._attr_translation_key]


class CloudActivity(MonitorDiagnostic):
    _unrecorded_attributes = frozenset({'rows'})

    @property
    def native_value(self):
        state = self.coordinator.state
        if not state['cloud_activity'] and state['cloud_coverage'] == 'unavailable':
            return None
        return min(20, len(state['cloud_activity']))

    @property
    def extra_state_attributes(self):
        return {'rows': self.coordinator.state['cloud_activity'][:20]}
