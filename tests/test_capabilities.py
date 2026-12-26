"""Synthetic B208APRO identities; no network or Bluetooth access."""

import asyncio
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock, patch

import pytest

from custom_components.tuya_ble_lock import config_flow as flow
from custom_components.tuya_ble_lock.capabilities import Capabilities, resolve_target
from custom_components.tuya_ble_lock.device_profiles import _load_profile_sync, monitor_record

MAC = '02:00:00:00:00:AB'
shared_id = 'fixture-device'


def account(entry_id='first', **changes):
    fields = dict(id=shared_id, uuid='u'*16, product_id='0w6ulw3t', name='Test',
                  category='jtmspro', local_key='k'*16, online=True,
                  function={'unlock': True}, status={'lock_motor_state': True})
    manager = NS(device_map={shared_id: NS(**(fields | changes))})
    return NS(entry_id=entry_id, title='Test', state='loaded', runtime_data=NS(manager=manager))


def record():
    return monitor_record([account()], shared_id, MAC, MAC, {}, entry_id='first')


def snapshot(saved, entries):
    return Capabilities.for_target(saved, MAC, entries, _load_profile_sync('0w6ulw3t'),
                                   ble_authenticated=True, ble_available=True)


def test_duplicate_account_requires_selection():
    entries = [account(), account('second', uuid='v'*16, local_key='x'*16)]
    assert resolve_target(entries, '', shared_id) is None
    assert resolve_target(entries, 'second', shared_id)['tuya_entry_id'] == 'second'
    saved = monitor_record(entries, shared_id, MAC, MAC, {}, entry_id='second')
    assert saved['uuid'] == 'v'*16 and saved['login_key'] == b'xxxxxx'.hex()
    assert snapshot(saved, entries).binding_matches
    assert not snapshot(saved | {'tuya_entry_id': 'first'}, entries).binding_matches
    assert resolve_target([account(), account()], 'first', shared_id) is None
    assert monitor_record(entries, shared_id, MAC, MAC, {}) is None


@pytest.mark.parametrize('changes', [dict(category='other'), dict(product_id='other'),
                                     dict(id='other'), dict(uuid=None)])
def test_wrong_identity(changes):
    assert resolve_target([account(**changes)], 'first', shared_id) is None


def test_duplicate_address():
    assert monitor_record([account()], shared_id, MAC, MAC, {MAC.lower(): {}},
                          entry_id='first') is None


def test_missing_runtime_and_unloaded_entries():
    missing = account()
    del missing.state
    assert resolve_target([missing], 'first', shared_id) is None
    for entry in (NS(entry_id='first'), account()):
        entry.state = 'not_loaded'
        assert resolve_target([entry, account('other')], 'first', shared_id) is None
    assert resolve_target([NS(entry_id='first', state='loaded')], 'first', shared_id) is None
    assert 'local_key' not in resolve_target([account()], 'first', shared_id)


def test_passive_read_needs_specific_profile_session_and_availability():
    profile = _load_profile_sync('0w6ulw3t')
    for auth, available, selected in ((True, False, profile), (False, True, profile),
                                      (True, True, {}), (True, True, profile | {'capabilities': {}})):
        caps = Capabilities.for_target(record(), MAC, [], selected,
                                       ble_authenticated=auth, ble_available=available)
        assert not caps.allows('ble', 'read')
    assert not snapshot(record() | {'address': '02:00:00:00:00:AC'}, []).allows('ble', 'read')


def test_changed_binding_blocks_writes():
    saved = record()
    assert snapshot(saved, [account()]).binding_matches
    for entry in (account('other'), account(uuid='v'*16), account(local_key='x'*16)):
        caps = snapshot(saved, [entry])
        assert not caps.binding_matches
        assert not caps.allows('tuya', 'lock')
        assert not caps.allows('ble', 'unlock')


def test_schema_is_not_authorization():
    caps = snapshot(record(), [account()])
    assert not caps.allows('tuya', 'unlock')
    assert not caps.allows('tuya', 'read')
    assert not caps.allows('ble', 'lock')
    assert not caps.allows('other', 'read')
    assert not caps.allows('ble', 'toggle')


def test_legacy_reads_without_tuya():
    legacy = {k: record()[k] for k in ('uuid', 'virtual_id', 'login_key', 'product_id')}
    for saved in (legacy, record()):
        caps = snapshot(saved, [])
        assert caps.allows('ble', 'read')
        assert not caps.binding_matches
        assert not caps.allows('ble', 'unlock')
        assert not Capabilities.for_target(saved, MAC, [], _load_profile_sync('0w6ulw3t')).allows('ble', 'read')


@pytest.mark.parametrize('service, accepted', [(b'', False), (bytes.fromhex('41040008'), False),
                                              (bytes.fromhex('490c0008'), True)])
def test_h01_requires_bound_v2_advertisement(service, accepted):
    store = Mock(devices={}, async_load=AsyncMock(), async_add_device=AsyncMock())
    handler = Mock(_async_current_entries=lambda: [], async_set_unique_id=AsyncMock())
    handler.hass.config_entries.async_entries.return_value = [account(product_id='wzgi63aj')]
    fd = '0000fd50-0000-1000-8000-00805f9b34fb'
    info = NS(address=MAC, service_uuids=[fd], service_data={fd: service}, manufacturer_data={})
    data = dict(tuya_entry_id='first', device_id=shared_id, address=MAC, confirm=True)
    with patch.object(flow, 'DeviceStore', return_value=store), patch.object(
            flow.bluetooth, 'async_last_service_info', return_value=info):
        asyncio.run(flow.TuyaBLELockConfigFlow.async_step_monitor(handler, data))
    if accepted:
        assert store.async_add_device.await_args.args[1]['product_id'] == 'wzgi63aj'
    else:
        store.async_add_device.assert_not_awaited()
        handler.async_abort.assert_called_once_with(reason='invalid_monitor')


def test_flow_persists_selection():
    entries = [account(), account('second')]
    store = Mock(devices={}, async_load=AsyncMock(), async_add_device=AsyncMock())
    handler = Mock(_async_current_entries=lambda: [], async_set_unique_id=AsyncMock(),
                   async_show_form=lambda **kw: kw)
    handler.hass.config_entries.async_entries.return_value = entries
    step = flow.TuyaBLELockConfigFlow.async_step_monitor
    schema = asyncio.run(step(handler))['data_schema']
    data = schema(dict(tuya_entry_id='second', device_id=shared_id, address=MAC, confirm=True))
    info = NS(address=MAC, service_uuids=['0000fd50-0000-1000-8000-00805f9b34fb'],
              service_data={}, manufacturer_data={})
    with patch.object(flow, 'DeviceStore', return_value=store), patch.object(
            flow.bluetooth, 'async_last_service_info', return_value=info):
        asyncio.run(step(handler, data))
    address, saved = store.async_add_device.await_args.args
    assert address == MAC
    assert saved['tuya_entry_id'] == 'second'
    assert saved['device_id'] == shared_id
    assert 'local_key' not in saved
