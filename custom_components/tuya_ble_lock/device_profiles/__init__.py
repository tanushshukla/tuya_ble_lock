"""Device profile loader for Tuya BLE locks.

Each profile is a JSON file named {product_id}.json in this package directory.
Falls back to _default.json for unknown product IDs.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Mapping
from pathlib import Path

_LOGGER = logging.getLogger(__name__)
_PROFILES_DIR = Path(__file__).parent
H01 = 'wzgi63aj'
MONITOR_PRODUCTS = ('0w6ulw3t', H01)

BATTERY_STATE_MAP = {
    0: "high",
    1: "medium",
    2: "low",
    3: "exhausted",
}

# Cache populated by async_load_profile (runs in executor).
_PROFILE_CACHE: dict[str, dict] = {}


def _load_profile_sync(product_id: str | None) -> dict:
    """Load profile from disk (blocking). Must run in executor."""
    # Populate cache on first call
    if not _PROFILE_CACHE:
        for p in _PROFILES_DIR.glob("*.json"):
            _PROFILE_CACHE[p.stem] = json.loads(p.read_text())

    if product_id and product_id in _PROFILE_CACHE:
        _LOGGER.info("Loading device profile: %s", product_id)
        return _PROFILE_CACHE[product_id]

    _LOGGER.warning("No profile for product_id=%s, using default", product_id)
    return _PROFILE_CACHE.get("_default", {})


async def async_load_profile(hass, product_id: str | None) -> dict:
    """Load a device profile, running file I/O in the executor."""
    return await hass.async_add_executor_job(_load_profile_sync, product_id)


def _get_profile_choices_sync() -> dict[str, str]:
    """Return {product_id: display_name} for all profiles (blocking)."""
    if not _PROFILE_CACHE:
        for p in _PROFILES_DIR.glob("*.json"):
            _PROFILE_CACHE[p.stem] = json.loads(p.read_text())
    choices = {}
    for pid, profile in _PROFILE_CACHE.items():
        if pid.startswith("_"):
            continue
        name = profile.get("name", pid)
        choices[pid] = f"{name} ({pid})"
    return choices


async def async_get_profile_choices(hass) -> dict[str, str]:
    """Return available device profiles as {product_id: label} for UI dropdown."""
    return await hass.async_add_executor_job(_get_profile_choices_sync)


def valid_address(address):
    return isinstance(address, str) and bool(re.fullmatch(r'(?:[0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}', address))


def from_sharing(entries, device_id):
    """Read only the selected monitor product from an existing Tuya SDK session."""
    if not isinstance(device_id, str) or not 0 < len(device_id) <= 22 or not device_id.isascii() or not device_id.isprintable():
        return None
    matches = []
    for entry in entries:
        state = getattr(entry, 'state', None if hasattr(entry, 'entry_id') else 'loaded')
        if getattr(state, 'value', state) != 'loaded':
            continue
        manager = getattr(getattr(entry, 'runtime_data', None), 'manager', None)
        devices = getattr(manager, 'device_map', None)
        if isinstance(devices, Mapping) and device_id in devices:
            matches.append(devices[device_id])
    if len(matches) != 1:
        return None
    device = matches[0]
    if (getattr(device, 'category', None) != 'jtmspro' or getattr(device, 'id', None) != device_id
            or getattr(device, 'product_id', None) not in MONITOR_PRODUCTS):
        return None
    key = getattr(device, 'local_key', None)
    uuid = getattr(device, 'uuid', None)
    if not all(isinstance(v, str) and v.isascii() and len(v) == 16 for v in (key, uuid)):
        return None
    return dict(device_id=device_id, product_id=device.product_id, category=device.category,
                name=getattr(device, 'name', None) or ('H01' if device.product_id == H01 else 'B208APRO'),
                uuid=uuid, local_key=key)


def verified_device(mac, data, selected_mac, selected_id):
    """Check user-selected identifiers and required fields before storage."""
    return (mac.upper() == selected_mac.upper() and data.get('product_id') in MONITOR_PRODUCTS
            and data.get('device_id') == selected_id and 0 < len(selected_id.encode()) <= 22
            and len((data.get('uuid') or '').encode()) == 16
            and len((data.get('local_key') or '').encode()) == 16)


def selected_device(entries, entry_id, device_id):
    """Resolve only the requested HA entry, never another copy of the device."""
    if not isinstance(entry_id, str) or not entry_id.strip():
        return None
    selected = [entry for entry in entries if getattr(entry, 'entry_id', None) == entry_id]
    if len(selected) != 1:
        return None
    return from_sharing(selected, device_id)


def monitor_record(entries, device_id, address, selected_mac, devices, *, entry_id=None):
    """Prepare a unique monitor record for an explicitly selected FD50 lock."""
    if not valid_address(address) or not valid_address(selected_mac):
        return None
    if entry_id is None:
        # Legacy, unscoped monitor inputs cannot select a real HA account.
        entries = list(entries)
        if any(hasattr(entry, 'entry_id') for entry in entries):
            return None
        data = from_sharing(entries, device_id)
    else:
        data = selected_device(entries, entry_id, device_id)
    if not data or (data['product_id'] == H01 and not entry_id) or not verified_device(address, data, selected_mac, device_id):
        return None
    virtual_id = device_id.encode().ljust(22, b'\0').hex()
    if any(
        mac.upper() == address.upper() or d.get('device_id') == device_id
        or str(d.get('virtual_id')).lower() == virtual_id or d.get('uuid') == data['uuid']
        for mac, d in devices.items()
    ):
        return None
    return dict(name=data['name'], uuid=data['uuid'], product_id=data['product_id'],
                category=data['category'], tuya_entry_id=entry_id, device_id=device_id,
                address=address.upper(),
                login_key=data['local_key'][:6].encode().hex(), virtual_id=virtual_id)


def parse_dp_value(raw: bytes, parse_type: str):
    if parse_type == 'battery_percent':
        value = int.from_bytes(raw, 'big')
        return value if len(raw) in (1, 4) and value <= 100 else None
    if parse_type == 'motor_report':
        return raw[0] if raw in (b'\x00', b'\x01') else None
    """Parse a DP value according to the profile's parse type."""
    if parse_type == "int":
        return int.from_bytes(raw, "big")
    elif parse_type == "bool":
        return bool(raw[0]) if raw else None
    elif parse_type == "raw_byte":
        return raw[0] if raw else None
    elif parse_type == "battery_state_enum":
        return BATTERY_STATE_MAP.get(raw[0], f"unknown_{raw[0]}") if raw else None
    elif parse_type == "ignore":
        return None
    else:
        _LOGGER.warning("Unknown parse type: %s", parse_type)
        return raw.hex()
