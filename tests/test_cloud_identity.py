"""Synthetic selected-account and legacy registration checks."""

from copy import deepcopy
from dataclasses import FrozenInstanceError
from types import SimpleNamespace as NS

import pytest

from custom_components.tuya_ble_lock.cloud_identity import resolve_device_id, verify_binding

MAC = '02:00:00:00:00:AB'
ID = 'private-lock'
ENTRY = 'private-entry'
UID = 'private-user'


@pytest.fixture
def data():
    detail = dict(id=ID, uuid='u'*16, product_id='0w6ulw3t', category='jtmspro',
                  local_key='private-key-1234', uid=UID)
    manager = NS(device_map={ID: NS(**detail)})
    entry = NS(entry_id=ENTRY, state='loaded', runtime_data=NS(manager=manager))
    record = dict(uuid=detail['uuid'], product_id=detail['product_id'],
                  login_key=b'privat'.hex(), virtual_id=ID.encode().ljust(22, b'\0').hex())
    return [entry], {MAC: record}, MAC, ENTRY, detail


def test_binding(data, caplog):
    entries, devices, *_ = data
    before = deepcopy(data)
    assert resolve_device_id(entries, devices, MAC, ENTRY) == ID
    binding = verify_binding(*data, None)
    assert (binding.mac, binding.entry_id, binding.device_id, binding.uid) == (MAC, ENTRY, ID, UID)
    assert binding == verify_binding(*data, UID)
    assert 'private' not in repr(binding) + caplog.text and MAC not in repr(binding)
    with pytest.raises(FrozenInstanceError):
        binding.uid = 'changed'
    assert data == before
    devices[MAC].update(address=MAC, device_id=ID, tuya_entry_id=ENTRY, category='jtmspro')
    assert verify_binding(*data, UID) == binding


@pytest.mark.parametrize('change', [
    dict(virtual_id=b'a\0b'.ljust(22, b'\0').hex()), dict(virtual_id='00'*21),
    dict(virtual_id='ff'*22), dict(virtual_id='00'*22), dict(virtual_id='private'),
    dict(login_key='00'*6), dict(login_key=b'private'.hex()), dict(uuid='v'*16),
    dict(category='other'), dict(product_id='other'), dict(address='02:00:00:00:00:01'),
    dict(device_id='other'), dict(tuya_entry_id='other'),
])
def test_registration_conflicts(data, change):
    data[1][MAC].update(change)
    before = deepcopy(data)
    with pytest.raises(ValueError):
        resolve_device_id(*data[:4])
    with pytest.raises(ValueError) as exc:
        verify_binding(*data, UID)
    assert 'private' not in repr(exc.value)
    assert data == before


@pytest.mark.parametrize('field', ['uuid', 'virtual_id', 'address', 'device_id', 'mac'])
def test_duplicate(data, field):
    devices = data[1]
    duplicate = dict(devices[MAC], address=MAC, device_id=ID)
    if field == 'mac':
        devices[MAC.lower()] = {}
    else:
        devices['02:00:00:00:00:01'] = {field: duplicate[field]}
    with pytest.raises(ValueError):
        verify_binding(*data, UID)


@pytest.mark.parametrize('change', [dict(id='different'), dict(category='other'),
    dict(product_id='other'), dict(uuid='v'*16), dict(local_key='private-key-1235'),
    dict(uid='different'), dict(uid=' '), dict(uid=None)])
def test_detail_conflicts(data, change):
    data[-1].update(change)
    with pytest.raises(ValueError):
        verify_binding(*data, UID)
    if change.get('uid') != 'different':
        with pytest.raises(ValueError):
            verify_binding(*data, None)


def test_requires_selected_loaded_account(data):
    entries = data[0]
    entries.append(NS(**vars(entries[0])))
    with pytest.raises(ValueError):
        verify_binding(*data, UID)
    entries[1].entry_id = 'other'
    entries[0].state = 'not_loaded'
    with pytest.raises(ValueError):
        verify_binding(*data, UID)
