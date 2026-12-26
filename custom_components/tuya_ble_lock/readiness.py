"""Display-only checks against the selected official Tuya account cache."""

from collections.abc import Mapping

from .capabilities import key_status, security_keys
from .cloud_identity import resolve_device_id, valid_device_id


def readiness(entries, devices, mac, binding, session):
    """Return fixed labels only. A cloud binding never provisions a BLE account."""
    record = devices.get(mac)
    result = dict(account='Unavailable', identity='Not checked', local='Not checked',
                  security='Not checked', bluetooth='Unverified: registration unavailable')
    if not record or session is None:
        return result

    if session.provisioned:
        if session._v2_material() is None:
            return dict(result, bluetooth='Blocked: Security V2 credentials unavailable')
        return dict(account='Selected and loaded', identity='Verified', local='Available',
                    security='Available', bluetooth='Security V2: authenticated session'
                    if session.authenticated else 'Security V2: authentication unverified')

    legacy = 'tuya_entry_id' not in record
    source = binding if legacy else record
    entry_id = source.get('entry_id' if legacy else 'tuya_entry_id')
    device_id = source.get('device_id')
    if session.requires_v2 and (legacy or not isinstance(entry_id, str) or not entry_id.strip()):
        result['bluetooth'] = 'Blocked: Security V2 requires a Bluetooth account selection'
    elif session.authenticated:
        result['bluetooth'] = 'Security V2: authenticated session' if session.requires_v2 else 'Authenticated session'
    elif session.requires_v2:
        result['bluetooth'] = 'Blocked: Security V2 credentials unavailable'
    elif legacy:
        result['bluetooth'] = 'Unverified: legacy registration has no Bluetooth account selection'
    else:
        result['bluetooth'] = 'Authentication unverified: no active authenticated session'

    if legacy and not binding:
        result['account'] = 'Legacy registration: no account selected'
        return result
    if not isinstance(entry_id, str) or not entry_id.strip() or not valid_device_id(device_id):
        return result
    selected = [entry for entry in entries if entry.entry_id == entry_id]
    state = getattr(selected[0], 'state', None) if len(selected) == 1 else None
    if getattr(state, 'value', state) != 'loaded':
        result['account'] = 'Selected account unavailable or ambiguous'
        return result
    result['account'] = 'Cloud only (legacy registration)' if legacy else 'Selected and loaded'
    if record.get('virtual_id') != device_id.encode().ljust(22, b'\0').hex():
        result['identity'] = 'Device selection conflicts with registration'
        return result
    manager = getattr(getattr(selected[0], 'runtime_data', None), 'manager', None)
    cache = getattr(manager, 'device_map', None)
    device = cache.get(device_id) if isinstance(cache, Mapping) else None
    if device is None:
        result['identity'] = 'Device unavailable in selected account'
        return result
    result['identity'] = 'Could not verify registration'
    if (getattr(device, 'id', None) != device_id or getattr(device, 'uuid', None) != record.get('uuid')
            or getattr(device, 'product_id', None) != record.get('product_id')
            or getattr(device, 'category', None) != 'jtmspro'):
        return result
    local = key_status(getattr(device, 'local_key', None))
    if local != 'Available':
        result['local'] = local
        return result
    try:
        if resolve_device_id(selected, devices, mac, entry_id) != device_id:
            return result
    except ValueError:
        return result
    result['identity'] = 'Verified'
    result['local'] = local
    result['security'] = key_status(*security_keys(device))
    if (session.requires_v2 and not legacy and not session.authenticated
            and result['security'] == 'Available' and record.get('address') == mac.upper()
            and record.get('category') == 'jtmspro'):
        result['bluetooth'] = 'Security V2: authentication unverified'
    return result
