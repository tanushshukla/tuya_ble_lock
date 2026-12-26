"""Persistent per-device BLE credential storage.

Each device (lock) has its own entry keyed by MAC address, storing
the BLE credentials needed for communication (login_key, virtual_id, etc.).
This is separate from the config entry which stores cloud account credentials.
"""

from __future__ import annotations

from hashlib import sha256
import json
import re
from uuid import uuid4

from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store

from .const import DOMAIN, STORAGE_KEY_DEVICES, STORAGE_VERSION

_IDENTITY = ('uuid', 'virtual_id', 'product_id', 'device_id', 'tuya_entry_id', 'address',
             'category', 'login_key', 'auth_key')


class DeviceStore:
    def __init__(self, hass: HomeAssistant):
        self._store = Store(hass, STORAGE_VERSION, STORAGE_KEY_DEVICES)
        self._data: dict = {}
        # Config flows use a different DeviceStore from the running hub. Retire
        # stale in-memory registrations immediately, even before HA reloads.
        self._changes = hass.data.setdefault(DOMAIN, {}).setdefault('registration_changes', {})
        self._loaded = {}

    async def async_load(self) -> None:
        self._loaded = self._changes.copy()
        self._data = await self._store.async_load() or {"devices": {}}

    def _changed(self, mac):
        self._loaded[mac] = self._changes[mac] = object()

    async def async_save(self) -> None:
        await self._store.async_save(self._data)

    @property
    def devices(self) -> dict[str, dict]:
        return self._data.get("devices", {})

    def get_device(self, mac: str) -> dict | None:
        return self.devices.get(mac.upper())

    def registration(self, mac: str) -> str | None:
        """Private identity of this lifetime, including pre-generation registrations."""
        record = self.devices.get(mac)
        if self._loaded.get(mac) is not self._changes.get(mac):
            return None
        generations = self._data.get('generations', {})
        if not isinstance(record, dict) or not isinstance(generations, dict):
            return None
        generation = generations.get(mac)
        if mac in generations and (not isinstance(generation, str)
                                   or not re.fullmatch('[0-9a-f]{32}', generation)):
            return None
        if not all(isinstance(record.get(k), str) and record[k] for k in _IDENTITY[:3]):
            return None
        if any(other != mac and isinstance(row, dict) and (
                other.upper() == mac.upper() or row.get('uuid') == record['uuid']
                or row.get('virtual_id') == record['virtual_id']
                or record.get('device_id') and row.get('device_id') == record['device_id'])
               for other, row in self.devices.items()):
            return None
        identity = [mac, generation, {k: record[k] for k in _IDENTITY if k in record}]
        return sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()

    async def async_add_device(self, mac: str, device_data: dict) -> None:
        self._changed(mac.upper())
        self._data.setdefault('generations', {})[mac.upper()] = uuid4().hex
        self._data.setdefault("devices", {})[mac.upper()] = device_data
        await self.async_save()

    async def async_update_device(self, mac: str, **kwargs) -> None:
        dev = self.devices.get(mac.upper())
        if dev:
            if any(k in kwargs and kwargs[k] != dev.get(k) for k in _IDENTITY):
                self._changed(mac.upper())
                self._data.setdefault('generations', {})[mac.upper()] = uuid4().hex
            dev.update(kwargs)
            await self.async_save()

    async def async_remove_device(self, mac: str) -> None:
        self._changed(mac.upper())
        self._data.get('generations', {}).pop(mac.upper(), None)
        self._data.get("devices", {}).pop(mac.upper(), None)
        await self.async_save()
