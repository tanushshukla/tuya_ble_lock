"""Base entity class for Tuya BLE lock devices."""

from __future__ import annotations

import asyncio

from homeassistant.helpers import entity_platform
from homeassistant.helpers.device_registry import CONNECTION_BLUETOOTH
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN


def register_cloud_entities(entry, entities, factory):
    """Keep each platform's live cloud entities in sync without reloading BLE."""
    data = entry.runtime_data
    platform = entity_platform.async_get_current_platform()
    active = {mac: factory(data.coordinators[mac], entry) for mac in data.cloud_monitors}
    for group in active.values():
        entities.extend(group)
    lock = asyncio.Lock()

    async def reconcile(mac):
        # Re-read desired membership after queued removes/adds, including rapid toggles.
        async with lock:
            if mac in data.cloud_monitors:
                if mac not in active:
                    group = factory(data.coordinators[mac], entry)
                    await platform.async_add_entities(group)
                    active[mac] = group
            else:
                for entity in active.pop(mac, ()):
                    if platform.entities.get(entity.entity_id) is entity:
                        await entity.async_remove(force_remove=True)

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
