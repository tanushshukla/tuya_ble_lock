"""Device profile loader for Tuya BLE locks.

Each profile is a JSON file named {product_id}.json in this package directory.
Falls back to _default.json for unknown product IDs.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path

_LOGGER = logging.getLogger(__name__)
_PROFILES_DIR = Path(__file__).parent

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


def from_sharing(entries, device_id):
    """Read only the selected B208APRO from an existing Tuya SDK session."""
    for entry in entries:
        manager = getattr(getattr(entry, 'runtime_data', None), 'manager', None)
        device = getattr(manager, 'device_map', {}).get(device_id)
        if not device or device.category != 'jtmspro' or device.id != device_id:
            continue
        if device.product_id != '0w6ulw3t':
            continue
        key = getattr(device, 'local_key', None)
        uuid = getattr(device, 'uuid', None)
        if all(isinstance(v, str) and v.isascii() and len(v) == 16 for v in (key, uuid)):
            return dict(device_id=device.id, product_id=device.product_id,
                        name=device.name, uuid=uuid, local_key=key)
    return None


def verified_device(mac, data, selected_mac, selected_id):
    """Check user-selected identifiers and required fields before storage."""
    return (mac.upper() == selected_mac.upper() and data.get('product_id') == '0w6ulw3t'
            and data.get('device_id') == selected_id and 0 < len(selected_id.encode()) <= 22
            and len((data.get('uuid') or '').encode()) == 16
            and len((data.get('local_key') or '').encode()) == 16)


def monitor_record(entries, device_id, address, selected_mac, devices):
    """Prepare a unique monitor record for an explicitly selected FD50 lock."""
    data = from_sharing(entries, device_id)
    if not data or not verified_device(address, data, selected_mac, device_id):
        return None
    virtual_id = device_id.encode().ljust(22, b'\0').hex()
    if address.upper() in devices or any(
        d.get('virtual_id') == virtual_id or d.get('uuid') == data['uuid']
        for d in devices.values()
    ):
        return None
    return dict(name=data['name'], uuid=data['uuid'], product_id=data['product_id'],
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
