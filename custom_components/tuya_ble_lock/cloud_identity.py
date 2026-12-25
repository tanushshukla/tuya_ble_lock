"""Account-scoped validation of existing B208APRO registrations."""

from dataclasses import dataclass
import re

from .device_profiles import selected_device, valid_address


@dataclass(frozen=True, slots=True, repr=False)
class Binding:
    mac: str
    entry_id: str
    device_id: str
    uid: str


def valid_device_id(value) -> bool:
    return isinstance(value, str) and bool(re.fullmatch(r'[A-Za-z0-9_-]{1,22}', value))


def _registered_device(entries, devices, mac, entry_id):
    if not valid_address(mac) or not isinstance(devices, dict):
        raise ValueError('registration')
    record = devices.get(mac)
    if not isinstance(record, dict):
        raise ValueError('registration')
    virtual = record.get('virtual_id')
    if not isinstance(virtual, str) or not re.fullmatch('[0-9a-f]{44}', virtual):
        raise ValueError('registration')
    device_id = bytes.fromhex(virtual).rstrip(b'\0').decode('ascii', errors='replace')
    if not valid_device_id(device_id):
        raise ValueError('registration')

    official = selected_device(entries, entry_id, device_id)
    address = record.get('address', mac)
    if (not official or not valid_address(address) or address.upper() != mac.upper()
            or record.get('tuya_entry_id', entry_id) != entry_id
            or record.get('device_id', device_id) != device_id
            or record.get('category', official['category']) != official['category']
            or record.get('product_id') != official['product_id']
            or record.get('uuid') != official['uuid']
            or record.get('login_key') != official['local_key'].encode()[:6].hex()):
        raise ValueError('registration')

    for key, other in devices.items():
        if key == mac:
            continue
        if (not isinstance(other, dict) or str(key).upper() == mac.upper()
                or str(other.get('address')).upper() == mac.upper()
                or other.get('device_id') == device_id
                or str(other.get('virtual_id')).lower() == virtual
                or other.get('uuid') == official['uuid']):
            raise ValueError('registration')
    return official


def resolve_device_id(entries, devices: dict, mac: str, entry_id: str) -> str:
    """Validate locally before sending a selected identifier to the project."""
    return _registered_device(entries, devices, mac, entry_id)['device_id']


def verify_binding(entries, devices: dict, mac: str, entry_id: str, detail: dict,
                   expected_uid: str | None) -> Binding:
    """Re-resolve after the network wait. Only initial setup passes None."""
    official = _registered_device(entries, devices, mac, entry_id)
    if not isinstance(detail, dict) or detail.get('id') != official['device_id']:
        raise ValueError('identity')
    if any(detail.get(k) != official[k] for k in ('uuid', 'product_id', 'category', 'local_key')):
        raise ValueError('identity')
    uid = detail.get('uid')
    if not isinstance(uid, str) or not uid.strip() or (expected_uid is not None and uid != expected_uid):
        raise ValueError('identity')
    return Binding(mac, entry_id, official['device_id'], uid)
