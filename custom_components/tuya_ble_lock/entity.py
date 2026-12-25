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
