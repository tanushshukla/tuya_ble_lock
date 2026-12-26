"""Sensor platform for Tuya BLE lock."""

from __future__ import annotations

from homeassistant.components.sensor import SensorEntity, SensorDeviceClass, SensorStateClass
from homeassistant.const import PERCENTAGE
from homeassistant.core import callback
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.restore_state import RestoreEntity
from homeassistant.util.dt import utcnow

from .cloud_monitor import call_later
from .entity import SettingEntity, TuyaBLELockEntity, register_cloud_entities, setting_entities
from .models import TuyaBLELockData
from .observations import REPORT_TIMES

_CLOUD_KEYS = ('cloud_status', 'cloud_coverage', 'cloud_last_sync', *REPORT_TIMES.values())


def _cloud_entities(coordinator, entry):
    return [*(MonitorDiagnostic(coordinator, entry, key) for key in _CLOUD_KEYS),
            CloudActivity(coordinator, entry, 'cloud_activity'),
            ReportedLockState(coordinator, entry, 'last_reported_lock_state'),
            MotorRecency(coordinator, entry, 'motor_report_recency')]


async def async_setup_entry(hass, entry, async_add_entities):
    data: TuyaBLELockData = entry.runtime_data
    entities = setting_entities(data, entry, {'unlock_mode': UnlockMode})
    for mac, coordinator in data.coordinators.items():
        profile = coordinator.profile or {}
        entities_cfg = profile.get("entities", {})
        if "battery_sensor" in entities_cfg:
            entities.append(TuyaBLEBatterySensor(coordinator, entry))
        if profile.get('monitor_only'):
            entities.append(MotorReport(coordinator, entry))
            for key in getattr(coordinator, 'diagnostic_keys', ()):
                entities.append(MonitorDiagnostic(coordinator, entry, key))
    if hasattr(data, 'cloud_platforms'):
        register_cloud_entities(entry, entities, _cloud_entities)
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


class UnlockMode(SettingEntity, SensorEntity):
    """Read-only: requiring two credentials from here could lock someone out."""

    _attr_device_class = SensorDeviceClass.ENUM
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    @property
    def options(self) -> list[str]:
        return list(self.setting.options)

    @property
    def native_value(self) -> str | None:
        return self.value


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
        if key in ('last_contact', 'cloud_last_sync') or key.endswith(('_time', '_received')):
            self._attr_device_class = SensorDeviceClass.TIMESTAMP
        elif key == 'ble_battery_percent':
            self._attr_native_unit_of_measurement = PERCENTAGE

    @property
    def native_value(self):
        return self.coordinator.state[self._attr_translation_key]


class ReportedLockState(MonitorDiagnostic):
    """Only the dated, reconciled outside-handle report."""

    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = ['locked', 'unlocked']

    @property
    def native_value(self):
        state = self.coordinator.state
        if state.get('motor_report_time') is not None:
            return {0: 'locked', 1: 'unlocked'}.get(state.get('motor_report'))
        return None


class MotorRecency(MonitorDiagnostic):
    """Age band only. A single local timer follows the observed time."""

    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = ['recent', 'older']
    _timer = None

    async def async_added_to_hass(self):
        await super().async_added_to_hass()
        self.async_on_remove(self._cancel)
        self._update_age()

    @callback
    def _cancel(self):
        if self._timer:
            self._timer.cancel()
            self._timer = None

    def _update_age(self):
        self._cancel()
        state = self.coordinator.state
        seen = state.get('motor_report_time')
        self._attr_native_value = None
        if seen is None or state.get('motor_report') is None:
            return
        remaining = 15 * 60 - (utcnow() - seen).total_seconds()
        self._attr_native_value = 'older'
        if remaining > 0:
            self._attr_native_value = 'recent'
            self._timer = call_later(remaining, self._handle_coordinator_update)

    @callback
    def _handle_coordinator_update(self):
        self._update_age()
        self.async_write_ha_state()

    @property
    def native_value(self):
        return self._attr_native_value


class CloudActivity(MonitorDiagnostic):
    """Core debug logs include state attributes. Publish only the count."""

    @property
    def native_value(self):
        state = self.coordinator.state
        if not state['cloud_activity'] and state['cloud_coverage'] == 'unavailable':
            return None
        return state['cloud_activity']
