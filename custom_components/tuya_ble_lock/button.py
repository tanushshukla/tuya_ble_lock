"""Button platform for Tuya BLE lock."""

from __future__ import annotations

from homeassistant.components.button import ButtonEntity
from homeassistant.const import EntityCategory

from .entity import TuyaBLELockEntity, register_cloud_entities
from .models import TuyaBLELockData


async def async_setup_entry(hass, entry, async_add_entities):
    data: TuyaBLELockData = entry.runtime_data
    entities = []
    for mac, coordinator in data.coordinators.items():
        entities.append(TuyaBLERefreshButton(coordinator, entry))
    if hasattr(data, 'cloud_platforms'):
        register_cloud_entities(entry, entities, lambda c, e: [CloudRefresh(c, e)])
    if entities:
        async_add_entities(entities)


class TuyaBLERefreshButton(TuyaBLELockEntity, ButtonEntity):
    _attr_name = "Refresh status"
    _attr_icon = "mdi:refresh"
    _attr_entity_category = EntityCategory.CONFIG

    @property
    def unique_id(self):
        return f"{self._mac}_refresh"

    async def async_press(self) -> None:
        await self.coordinator.async_request_refresh()


class CloudRefresh(TuyaBLELockEntity, ButtonEntity):
    _attr_translation_key = 'cloud_refresh'
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_icon = 'mdi:cloud-refresh'

    @property
    def unique_id(self):
        return f'{self._mac}_cloud_refresh'

    async def async_press(self) -> None:
        if monitor := self._entry.runtime_data.cloud_monitors.get(self._mac):
            await monitor.async_refresh()
