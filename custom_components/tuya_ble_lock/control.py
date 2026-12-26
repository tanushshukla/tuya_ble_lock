"""Lock and Unlock over the authenticated Bluetooth session.

Lock is DP46 (Boolean, fixed true). Unlock is DP71, which the lock only accepts
with the identifiers Tuya assigned to the phone app when the lock was paired:

    app -> lock   central(2) peripheral(2) code(8) action(1) time(4) method(1) info(1)
    lock -> app   peripheral(2) central(2) code(8) action(1) time(4) method(1) result(1)

The app relays each DP71 reply to the owner's Tuya cloud, so the last successful
Smart Life unlock provides the peripheral number and code. Both change whenever
the lock is paired again.
"""

import base64
from dataclasses import dataclass, field
import logging
import struct

from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.storage import Store

from .cloud_api import CloudAPI, CloudError
from .cloud_identity import valid_device_id
from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)

DP_LOCK = 46
DP_MOTOR = 47
DP_UNLOCK = 71
PHONE = 0xFFFF
_REPLY = struct.Struct('>HH8sBIBB')

# DP71 results. The first group means the stored code is out of date.
STALE_KEY_RESULTS = (2, 3, 4)
REFUSALS = {5: 'The lock rejected the request format', 6: 'The electronic double lock is on'}


class StaleControlKey(Exception):
    """The lock refused the identifiers, so nothing moved."""


class Refused(Exception):
    """The lock answered with an explicit failure."""


@dataclass(frozen=True)
class ControlKey:
    peripheral: int
    code: bytes = field(repr=False)

    def __post_init__(self):
        if (type(self.peripheral) is not int or not 0 <= self.peripheral <= 10000
                or type(self.code) is not bytes or len(self.code) != 8 or not any(self.code)):
            raise ValueError('control key')

    @classmethod
    def from_reply(cls, raw: bytes) -> 'ControlKey':
        """Take the identifiers from an unlock the lock itself reported as successful."""
        if type(raw) is not bytes or len(raw) != _REPLY.size:
            raise ValueError('control key')
        peripheral, central, code, action, _, _, result = _REPLY.unpack(raw)
        if central != PHONE or action != 1 or result != 0:
            raise ValueError('control key')
        return cls(peripheral, code)

    def unlock_payload(self, timestamp: int) -> bytes:
        return _REPLY.pack(PHONE, self.peripheral, self.code, 1, timestamp, 0, 0)

    def unlock_result(self, raw: bytes, timestamp: int) -> int | None:
        """Result of this exact request, or None for any other report."""
        if len(raw) != _REPLY.size:
            return None
        peripheral, central, _, action, stamp, _, result = _REPLY.unpack(raw)
        if (action, stamp) != (1, timestamp):
            return None
        if result == 0 and (peripheral, central) != (self.peripheral, PHONE):
            return None
        return result


def _shadow_key(shadow: dict) -> ControlKey:
    rows = shadow.get('properties')
    for row in rows if isinstance(rows, list) else ():
        if isinstance(row, dict) and row.get('dp_id') == DP_UNLOCK and isinstance(row.get('value'), str):
            return ControlKey.from_reply(base64.b64decode(row['value'], validate=True))
    raise ValueError('control key')


class ControlKeys:
    """Private per-lock cache, so Unlock keeps working while the internet is down."""

    def __init__(self, hass, entry):
        self._hass = hass
        self._entry = entry
        self._store = Store(hass, 1, f'{DOMAIN}.control.{entry.entry_id}', private=True)
        self._rows: dict = {}

    async def async_load(self) -> None:
        """Drop codes of locks that are no longer bound. Every binding change reloads the hub."""
        rows = await self._store.async_load()
        rows = rows if isinstance(rows, dict) else {}
        self._rows = {mac: row for mac, row in rows.items()
                      if isinstance(row, dict) and self._bound(mac, row.get('device_id'))}
        if self._rows != rows:
            await self._store.async_save(self._rows)

    async def async_remove(self) -> None:
        self._rows = {}
        await self._store.async_remove()

    def _bound(self, mac: str, device_id: str | None) -> bool:
        binding = self._entry.data.get('ble_bindings', {}).get(mac)
        return isinstance(binding, dict) and bool(device_id) and binding.get('device_id') == device_id

    @property
    def _project(self) -> dict | None:
        config = self._entry.data.get('cloud_monitor')
        return config if isinstance(config, dict) and config.get('client_id') and config.get('secret') else None

    def available(self, mac: str, device_id: str | None) -> bool:
        return self.get(mac, device_id) is not None or self._project is not None

    def get(self, mac: str, device_id: str | None) -> ControlKey | None:
        row = self._rows.get(mac)
        if not device_id or not isinstance(row, dict) or row.get('device_id') != device_id:
            return None
        try:
            return ControlKey(row['peripheral'], bytes.fromhex(row['code']))
        except (KeyError, TypeError, ValueError):
            return None

    async def async_refresh(self, mac: str, device_id: str | None) -> bool:
        """Read the current code from the owner's Tuya project. True if it changed."""
        project = self._project
        if project is None or not valid_device_id(device_id):
            return False
        try:
            api = CloudAPI(async_get_clientsession(self._hass, verify_ssl=True),
                           project['client_id'], project['secret'])
            key = _shadow_key(await api.shadow(device_id))
        except (CloudError, ValueError) as exc:
            _LOGGER.warning('Unlock code unavailable (%s)', getattr(exc, 'kind', 'no successful Smart Life unlock'))
            return False
        if not self._bound(mac, device_id) or key == self.get(mac, device_id):
            return False
        self._rows[mac] = dict(device_id=device_id, peripheral=key.peripheral, code=key.code.hex())
        await self._store.async_save(self._rows)
        return True
