"""Read-only B208APRO capability snapshots. Never infer permission from a schema."""

from dataclasses import dataclass

from .device_profiles import selected_device, valid_address


def key_status(*values):
    keys = [value for value in values if value is not None]
    if not keys:
        return 'Missing'
    if any(not isinstance(k, str) or len(k) != 16 or not k.isascii()
           or not k.isprintable() or not k.strip() or k != keys[0] for k in keys):
        return 'Invalid'
    return 'Available'


def security_keys(device):
    return [getattr(device, name, None) for name in ('sec_key', 'secKey', 'security_key', 'securityKey')]


def v2_material(entries, record, address, profile) -> bytes | None:
    """Use one explicitly selected runtime record. Never store or log either key."""
    if not Capabilities.for_target(record, address, entries, profile).binding_matches:
        return None
    entry = next(e for e in entries if e.entry_id == record['tuya_entry_id'])
    device = entry.runtime_data.manager.device_map[record['device_id']]
    keys = security_keys(device)
    if key_status(device.local_key) != 'Available' or key_status(*keys) != 'Available':
        return None
    return (device.local_key + next(k for k in keys if k is not None)).encode('ascii')


def resolve_target(entries, entry_id: str, device_id: str) -> dict | None:
    """Return selected Tuya identity metadata without provisioning keys."""
    data = selected_device(entries, entry_id, device_id)
    if data is None:
        return None
    data.pop('local_key')
    return {**data, 'tuya_entry_id': entry_id}


@dataclass(frozen=True)
class Capabilities:
    """Rebuild per target on identity, session, or availability changes."""

    binding_matches: bool = False
    _ble_read: bool = False

    @classmethod
    def for_target(cls, record, address, entries, profile, *,
                   ble_authenticated=False, ble_available=False):
        """Authentication must refer to this exact provisioned BLE session."""
        if (not valid_address(address) or record.get('product_id') != '0w6ulw3t'
                or record.get('address', address.upper()) != address.upper()
                or record.get('category', 'jtmspro') != 'jtmspro'
                or profile.get('product_id') != '0w6ulw3t'
                or profile.get('category') != 'jtmspro'
                or profile.get('monitor_only') is not True):
            return cls()
        try:
            login = bytes.fromhex(record['login_key'])
            virtual = bytes.fromhex(record['virtual_id'])
        except (KeyError, TypeError, ValueError):
            return cls()
        uuid = record.get('uuid')
        if (not isinstance(uuid, str) or not uuid.isascii() or len(uuid) != 16
                or len(login) != 6 or len(virtual) != 22 or not virtual.rstrip(b'\0')):
            return cls()

        device_id = record.get('device_id')
        current = selected_device(entries, record.get('tuya_entry_id'), device_id)
        matches = (current is not None and record.get('category') == current['category']
                   and record.get('address') == address.upper() and uuid == current['uuid']
                   and virtual == device_id.encode().ljust(22, b'\0')
                   and login == current['local_key'][:6].encode())
        routes = profile.get('capabilities')
        # Passive beta reports need no cloud connection or cloud grant.
        readable = (isinstance(routes, dict) and routes.get('ble') == ['read']
                    and ble_authenticated is True and ble_available is True)
        return cls(matches, readable)

    def allows(self, route: str, action: str) -> bool:
        """No verified cloud operation or directional permission exists yet."""
        return route == 'ble' and action == 'read' and self._ble_read is True
