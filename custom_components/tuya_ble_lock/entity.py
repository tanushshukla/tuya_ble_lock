"""Base entity class for Tuya BLE lock devices."""

from __future__ import annotations

import asyncio

from homeassistant.core import callback
from homeassistant.helpers import entity_platform
from homeassistant.helpers.device_registry import CONNECTION_BLUETOOTH
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.restore_state import ExtraStoredData, RestoreEntity
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN


def register_cloud_entities(entry, entities, factory):
    """Keep each platform's live cloud entities in sync without reloading BLE."""
    data = entry.runtime_data
    platform = entity_platform.async_get_current_platform()
    for mac in data.cloud_monitors:
        entities.extend(factory(data.coordinators[mac], entry))
    lock = asyncio.Lock()

    async def reconcile(mac):
        # Re-read desired membership after queued removes/adds, including rapid toggles.
        async with lock:
            coordinator = data.coordinators[mac]
            # HA may add only part of a group, even without raising. Always
            # retry from actual membership and use fresh instances for adds.
            for _ in range(3):
                group = {e.unique_id: e for e in factory(coordinator, entry)}
                live = {e.unique_id: e for e in platform.entities.values()
                        if e.unique_id in group and e.coordinator is coordinator}
                if mac in data.cloud_monitors:
                    missing = [e for key, e in group.items() if key not in live]
                    if coordinator._stopping or not missing:
                        return
                    try:
                        await platform.async_add_entities(missing)
                    except Exception:
                        continue
                else:
                    if not live:
                        return
                    for entity in live.values():
                        # Finish disabled removals even during unload: ordinary
                        # HA teardown would restore unavailable placeholders.
                        if mac in data.cloud_monitors:
                            break
                        try:
                            await entity.async_remove(force_remove=True)
                        except Exception:
                            continue

    data.cloud_platforms.append(reconcile)


class TuyaBLELockEntity(CoordinatorEntity):
    _attr_has_entity_name = True

    def __init__(self, coordinator, entry):
        super().__init__(coordinator)
        self._entry = entry
        self._mac = coordinator.mac

    @property
    def device_info(self) -> DeviceInfo:
        model = "BLE Smart Lock"
        profile = self.coordinator.profile
        if profile:
            model = profile.get("model", model)
        return DeviceInfo(
            identifiers={(DOMAIN, self._mac)},
            name=self.coordinator.device_name,
            manufacturer="Tuya",
            model=model,
            connections={(CONNECTION_BLUETOOTH, self._mac)},
            via_device=(DOMAIN, self._entry.entry_id),
        )

    @property
    def available(self) -> bool:
        return super().available


class _StoredSetting(ExtraStoredData):
    def __init__(self, value):
        self._value = value

    def as_dict(self) -> dict:
        return {'value': self._value}


class SettingEntity(TuyaBLELockEntity, RestoreEntity):
    """One lock setting. Its value is the last one the lock or Smart Life reported."""

    def __init__(self, coordinator, entry, key: str):
        super().__init__(coordinator, entry)
        self.setting = coordinator.settings[key]
        self._attr_translation_key = key
        self._attr_unique_id = f'{self._mac}_{key}'

    @property
    def value(self):
        return self.coordinator.setting_values.get(self.setting.key, (None, None))[0]

    @property
    def extra_state_attributes(self) -> dict:
        """Where the value came from: lock, smart_life or restored."""
        return {'source': self.coordinator.setting_values.get(self.setting.key, (None, None))[1]}

    @property
    def extra_restore_state_data(self) -> ExtraStoredData:
        return _StoredSetting(self.value)

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        key, coordinator = self.setting.key, self.coordinator
        if key not in coordinator.setting_values:
            stored = await self.async_get_last_extra_data()
            value = self.setting.valid(stored.as_dict().get('value')) if stored else None
            if value is not None:
                coordinator.accept_setting(key, value, 'restored')
            else:
                coordinator.accept_setting(key, coordinator.tuya_setting(key), 'smart_life')
        if device_id := coordinator.device_id:
            try:
                from homeassistant.components.tuya.const import TUYA_HA_SIGNAL_UPDATE_ENTITY
            except ImportError:
                return  # Bluetooth reports still work without the official integration.
            self.async_on_remove(async_dispatcher_connect(
                self.hass, f'{TUYA_HA_SIGNAL_UPDATE_ENTITY}_{device_id}', self._tuya_updated))

    @callback
    def _tuya_updated(self, properties=None, *_) -> None:
        """Smart Life relays a change it made. Its cache is old news for everything else."""
        if properties and self.setting.code in properties:
            self.coordinator.accept_setting(
                self.setting.key, self.coordinator.tuya_setting(self.setting.key), 'smart_life')


def setting_entities(data, entry, classes: dict) -> list:
    """Offer settings only for locks whose Bluetooth keys were imported."""
    return [classes[key](coordinator, entry, key)
            for coordinator in data.coordinators.values()
            if getattr(coordinator, 'settings', None) and coordinator._session.can_persist
            for key in coordinator.settings if key in classes]
