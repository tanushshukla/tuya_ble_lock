"""Persistent per-device BLE credential storage.

Each device (lock) has its own entry keyed by MAC address, storing
the BLE credentials needed for communication (login_key, virtual_id, etc.).
This is separate from the config entry which stores cloud account credentials.
"""

from __future__ import annotations

import asyncio
from copy import deepcopy
from hashlib import sha256
import json
import re
from uuid import uuid4

from homeassistant.core import HomeAssistant

from .const import DOMAIN, STORAGE_KEY_DEVICES
from .directory import DirectoryStore

_IDENTITY = ('uuid', 'virtual_id', 'product_id', 'device_id', 'tuya_entry_id', 'address',
             'category', 'login_key', 'auth_key')


class DeviceStore:
    def __init__(self, hass: HomeAssistant):
        self._store = DirectoryStore(hass, STORAGE_KEY_DEVICES)
        self._data: dict = {'devices': {}}
        self.inventory_missing = True
        # Config flows use a different DeviceStore from the running hub. Retire
        # stale in-memory registrations immediately, even before HA reloads.
        domain = hass.data.setdefault(DOMAIN, {})
        self._changes = domain.setdefault('registration_changes', {})
        self._lock = domain.setdefault('device_store_lock', asyncio.Lock())
        self._loaded = {}

    async def _read_inventory(self) -> dict | None:
        data = await self._store.async_load()
        if data is not None and (not isinstance(data.get('devices'), dict)
                                 or not isinstance(data.get('generations', {}), dict)):
            raise ValueError('Invalid device inventory')
        return data

    async def async_load(self) -> None:
        async with self._lock:
            data = await self._read_inventory()
            self.inventory_missing = data is None
            self._data = {'devices': {}} if data is None else data
            self._loaded = self._changes.copy()

    @property
    def devices(self) -> dict[str, dict]:
        return self._data['devices']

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
        await self._mutate(mac.upper(), deepcopy(device_data))

    async def async_update_device(self, mac: str, **kwargs) -> None:
        await self._mutate(mac.upper(), kwargs, update=True)

    async def async_remove_device(self, mac: str) -> None:
        await self._mutate(mac.upper(), None)

    async def _mutate(self, mac, record, *, update=False):
        """Compare this address against disk, merging unrelated writers under one HA lock."""
        async with self._lock:
            latest = await self._read_inventory()
            if latest is None:
                await self._store.async_check_new_inventory()
                latest = {'devices': {}}
            devices = latest['devices']
            generations = latest.setdefault('generations', {})
            previous = devices.get(mac)
            if (self._loaded.get(mac) is not self._changes.get(mac)
                    or previous != self.devices.get(mac)
                    or generations.get(mac) != self._data.get('generations', {}).get(mac)):
                raise ValueError('Stale device registration')
            if update:
                if previous is None:
                    return
                record = {**previous, **record}
            rotate = not update or any(previous.get(k) != record.get(k) for k in _IDENTITY)
            if record is None:
                devices.pop(mac, None)
                generations.pop(mac, None)
            else:
                devices[mac] = record
                if rotate:
                    generations[mac] = uuid4().hex
            if rotate:
                # Keep all loaded copies stale on uncertain write or cancellation.
                self._changes[mac] = object()
            await self._store.async_save(latest)
            self.inventory_missing = False
            # Preserve the exact record objects held by existing coordinators.
            if record is None:
                self.devices.pop(mac, None)
                self._data.get('generations', {}).pop(mac, None)
            else:
                if update:
                    self.devices[mac].update(record)
                else:
                    self.devices[mac] = record
                if rotate:
                    self._data.setdefault('generations', {})[mac] = generations[mac]
            if rotate:
                self._loaded[mac] = self._changes[mac]
