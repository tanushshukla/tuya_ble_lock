"""Exercise the beta hub store in disposable Home Assistant registries."""

import asyncio
import json
from contextlib import asynccontextmanager
from types import MappingProxyType, SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant import bootstrap, config_entries, loader
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import device_registry as dr

from custom_components import tuya_ble_lock as hub
from custom_components.tuya_ble_lock.ble_session import TuyaBLELockSession
from custom_components.tuya_ble_lock.const import SERVICE_UUID

MAC = '02:00:00:00:00:06'
BETA = dict(name='Fixture', product_id='0w6ulw3t', uuid='synthetic-uuid06',
            login_key=b'sample'.hex(), virtual_id=b'offline'.ljust(22, b'\0').hex())
ORIGINAL = {'battery': 'sensor', 'motor_report': 'sensor', 'refresh': 'button'}


def original_ids(hass):
    registry = er.async_get(hass)
    return {key: registry.async_get_entity_id(domain, hub.DOMAIN, f'{MAC}_{key}')
            for key, domain in ORIGINAL.items()}


@asynccontextmanager
async def installation(path, record=BETA, extra=None, valid=(MAC,), device=None, replay=()):
    # Frozen 5c9fdd6 storage contract, independent of candidate DeviceStore.
    records = {**(extra or {}), MAC: record}
    store = path / '.storage' / 'tuya_ble_lock_devices'
    store.parent.mkdir(exist_ok=True)
    fixture = {'version': 1, 'minor_version': 1, 'key': 'tuya_ble_lock_devices',
               'data': {'devices': records}}
    if not store.exists():
        store.write_text(json.dumps(fixture))
    hass = HomeAssistant(str(path))
    hass.config.skip_pip = True
    loader.async_setup(hass)
    hass.config_entries = config_entries.ConfigEntries(hass, {})
    await bootstrap.async_load_base_functionality(hass)
    integration = await loader.async_get_integration(hass, hub.DOMAIN)
    registry = er.async_get(hass)
    entry = config_entries.ConfigEntry(
        domain=hub.DOMAIN, title='Offline', version=2, minor_version=1,
        data={'monitor_hub': True}, options={}, source='user',
        unique_id='tuya_ble_lock_hub', discovery_keys=MappingProxyType({}),
        subentries_data=None)
    callbacks, writes = set(), []

    def register(hass, callback, matcher, mode):
        callbacks.add(callback)
        for info in replay:
            callback(info, None)
        return lambda: callbacks.remove(callback)

    async def capture(*args, **kwargs):
        writes.append('dispatch')
        return False

    with (patch.object(integration, 'dependencies', []),
          patch.object(hub.bluetooth, 'async_ble_device_from_address', return_value=device),
          patch.object(hub.bluetooth, 'async_register_callback', register),
          patch.object(TuyaBLELockSession, '_send_encrypted', capture),
          patch.object(TuyaBLELockSession, 'async_control', capture),
          patch.object(hub.SharingAdapter, 'async_control', capture)):
        if existing := hass.config_entries.async_entries(hub.DOMAIN):
            entry, = existing
        else:
            with patch.object(config_entries.ConfigEntries, 'async_setup', AsyncMock()):
                await hass.config_entries.async_add(entry)
        devices = dr.async_get(hass)
        parent = devices.async_get_or_create(config_entry_id=entry.entry_id,
                                            identifiers={(hub.DOMAIN, entry.entry_id)})
        lock = devices.async_get_or_create(config_entry_id=entry.entry_id,
                                          identifiers={(hub.DOMAIN, MAC)},
                                          via_device_id=parent.id)
        rows = {}
        for key, domain in ORIGINAL.items():
            row = registry.async_get_or_create(domain, hub.DOMAIN, f'{MAC}_{key}',
                                               config_entry=entry, device_id=lock.id,
                                               suggested_object_id=f'beta_{key}')
            rows[row.entity_id] = row.id

        async def check_beta():
            assert entry.runtime_data.device_store.devices == records
            assert json.loads(await asyncio.to_thread(store.read_text)) == fixture
            hub_device = devices.async_get(parent.id)
            device = devices.async_get(lock.id)
            assert (hub.DOMAIN, entry.entry_id) in hub_device.identifiers
            assert (hub.DOMAIN, MAC) in device.identifiers and device.via_device_id == parent.id
            assert device.config_entry_id == hub_device.config_entry_id == entry.entry_id
            assert set(original_ids(hass).values()) == set(rows)
            for entity_id, row_id in rows.items():
                current = registry.async_get(entity_id)
                assert current.id == row_id and current.device_id == lock.id
                assert current.config_entry_id == entry.entry_id
                assert hass.states.get(entity_id) is not None

        await hass.config_entries.async_setup(entry.entry_id)
        try:
            assert entry.state == config_entries.ConfigEntryState.LOADED
            assert not hass.config_entries.async_entries('tuya')
            assert set(entry.runtime_data.coordinators) == set(valid)
            assert len(callbacks) == len(valid)
            await check_beta()
            yield hass, entry, callbacks, writes
            await check_beta()
        finally:
            assert await hass.config_entries.async_unload(entry.entry_id)
            await hass.async_block_till_done()
            await hass.async_stop(force=True)
            assert not callbacks
            assert writes == []


def test_bad_credentials_do_not_prevent_healthy_setup(tmp_path, caplog):
    bad = {'02:00:00:00:00:07': dict(BETA, login_key='invalid-secret'),
           '02:00:00:00:00:08': dict(BETA, virtual_id=None),
           '02:00:00:00:00:09': dict(BETA, login_key='aa')}

    async def run():
        async with installation(tmp_path, extra=bad) as (hass, entry, _, _):
            assert await hass.config_entries.async_reload(entry.entry_id)
            assert set(entry.runtime_data.coordinators) == {MAC}
            logs = [r.getMessage() for r in caplog.records if r.name == hub.__name__]
            assert logs.count('Skipping device with invalid stored credentials') == 6
            assert all(secret not in str(logs) for secret in (*bad, 'invalid-secret', BETA['uuid']))
    asyncio.run(run())


@pytest.mark.parametrize('startup', [True, False])
def test_v2_advertisement_stops_before_gatt(tmp_path, startup):
    async def run():
        device = SimpleNamespace(address=MAC)
        info = SimpleNamespace(device=device, connectable=True, address=MAC,
                               service_data={SERVICE_UUID: b'\x49\x0c\x00\x08' + b'x'*8})
        with (patch.object(hub.bluetooth, 'async_last_service_info', return_value=info),
              patch.object(TuyaBLELockSession, 'async_connect_single_attempt', return_value=False) as attempt,
              patch('custom_components.tuya_ble_lock.ble_session.establish_connection',
                    side_effect=ConnectionError) as connect):
            async with installation(tmp_path, device=device if startup else None) as (hass, entry, callbacks, writes):
                coordinator = entry.runtime_data.coordinators[MAC]
                callback, = callbacks
                if not startup:
                    callback(SimpleNamespace(**{**vars(info), 'connectable': False}), None)
                    other = SimpleNamespace(address='02:00:00:00:00:07')
                    callback(SimpleNamespace(**{**vars(info), 'device': other}), None)
                    assert coordinator._session.failure_stage is None
                    callback(info, None)
                await hass.async_block_till_done(wait_background_tasks=True)
                assert coordinator.state['failure_stage'] == 'security v2 credentials'
                assert coordinator.state['last_contact'] is None
                with patch.object(coordinator, 'async_one_shot_status') as refresh:
                    callback(info, None)
                    refresh.assert_not_called()
                connect.assert_not_called()
                attempt.assert_not_called()
                assert not writes
    asyncio.run(run())


def test_cached_v2_support_preserves_selected_route(tmp_path):
    async def run():
        device = SimpleNamespace(address=MAC)
        info = SimpleNamespace(device=SimpleNamespace(address=MAC), connectable=True, address=MAC,
                               service_data={SERVICE_UUID: b'\x49\x04\0\x08'})
        with (patch.object(hub.bluetooth, 'async_last_service_info', return_value=info),
              patch.object(TuyaBLELockSession, 'async_connect_single_attempt', return_value=False) as attempt):
            async with installation(tmp_path, device=device, replay=[info]) as (hass, entry, callbacks, _):
                await hass.async_block_till_done(wait_background_tasks=True)
                attempt.assert_awaited_once()
                session = entry.runtime_data.coordinators[MAC]._session
                assert session._ble_device is device
                callback, = callbacks
                callback(info, None)
                assert session._ble_device is info.device
                attempt.assert_awaited_once()
    asyncio.run(run())


@pytest.mark.parametrize('enabled', [True, False])
def test_registration_replay_and_late_discovery(tmp_path, enabled):
    async def run():
        info = SimpleNamespace(device=SimpleNamespace(address=MAC), connectable=True, address=MAC,
                               service_data={SERVICE_UUID: b'\x49\x0c\0\x08' if enabled else b'\x49\x04\0\x08'})
        device = SimpleNamespace(address=MAC) if enabled else None
        with (patch.object(hub.bluetooth, 'async_last_service_info', return_value=None),
              patch.object(TuyaBLELockSession, 'async_connect_single_attempt', return_value=False) as attempt):
            async with installation(tmp_path, device=device, replay=[info]) as (hass, entry, _, _):
                await hass.async_block_till_done(wait_background_tasks=True)
                coordinator = entry.runtime_data.coordinators[MAC]
                if enabled:
                    assert coordinator.state['failure_stage'] == 'security v2 credentials'
                    attempt.assert_not_called()
                else:
                    assert coordinator._session._ble_device is info.device
                    attempt.assert_awaited_once()
    asyncio.run(run())


def test_replay_and_live_discovery_are_per_lock(tmp_path):
    async def run():
        other = '02:00:00:00:00:07'

        def advertisement(address, flags):
            return SimpleNamespace(device=SimpleNamespace(address=address), connectable=True, address=address,
                                   service_data={SERVICE_UUID: bytes([0x49, flags, 0, 8])})

        history = [advertisement(MAC, 4), advertisement(MAC, 12)]
        with patch.object(TuyaBLELockSession, 'async_connect_single_attempt', return_value=False) as attempt:
            async with installation(tmp_path, extra={other: BETA}, valid=(MAC, other),
                                    replay=history) as (hass, entry, callbacks, _):
                await hass.async_block_till_done(wait_background_tasks=True)
                attempt.assert_not_called()
                first = entry.runtime_data.coordinators[MAC]._session
                second = entry.runtime_data.coordinators[other]._session
                assert first.requires_v2 and not second.requires_v2
                assert second._ble_device is None
                live = advertisement(other, 4)
                for callback in callbacks:
                    callback(live, None)
                await hass.async_block_till_done(wait_background_tasks=True)
                attempt.assert_awaited_once()
                assert second._ble_device is live.device
                assert first._ble_device is history[0].device
    asyncio.run(run())


def test_late_v2_closes_existing_link_once(tmp_path):
    async def run():
        async with installation(tmp_path) as (hass, entry, callbacks, writes):
            coordinator = entry.runtime_data.coordinators[MAC]
            session = coordinator._session
            device = SimpleNamespace(address=MAC)
            session.set_ble_device(device)
            session.is_connected = True
            client = session._client = SimpleNamespace(stop_notify=AsyncMock(), disconnect=AsyncMock())
            callback, = callbacks
            info = SimpleNamespace(device=device, connectable=True, address=MAC,
                                   service_data={SERVICE_UUID: b'\x49\x08\0\x08'})
            with patch.object(coordinator, 'async_one_shot_status') as refresh:
                callback(info, None)
                callback(info, None)
                assert not session.is_connected
                assert coordinator.state['failure_stage'] == 'security v2 credentials'
                await hass.async_block_till_done(wait_background_tasks=True)
                refresh.assert_not_called()
            client.disconnect.assert_awaited_once()
            assert not writes and coordinator.state['last_contact'] is None
    asyncio.run(run())


def test_beta_upgrade_preserves_entities(tmp_path):
    async def run():
        async with installation(tmp_path) as (hass, entry, _, writes):
            before_ids = original_ids(hass)
            rows = er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)
            assert len(rows) == 17
            for key in ('ble_motor_report', 'ble_motor_received', 'ble_battery_percent', 'ble_battery_received'):
                row, = [r for r in rows if r.unique_id == f'{MAC}_{key}']
                assert row.translation_key == key and row.entity_category == 'diagnostic'
                state = hass.states.get(row.entity_id)
                assert state.state == 'unknown'
                if key.endswith('_received'):
                    assert state.attributes['device_class'] == 'timestamp'
            assert all(before_ids.values())
            assert not entry.runtime_data.cloud_monitors
            assert await hass.config_entries.async_reload(entry.entry_id)
            after_ids = original_ids(hass)
            assert before_ids == after_ids
            for entity_id in after_ids.values():
                assert hass.states.get(entity_id) is not None
            assert writes == []
    asyncio.run(run())


def test_monitor_entity_downgrade_and_return(tmp_path):
    """Simulate the previous platform inventory against the same registry."""
    from custom_components.tuya_ble_lock import sensor, switch

    async def run():
        async with installation(tmp_path) as (hass, entry, _, writes):
            registry = er.async_get(hass)
            rows = er.async_entries_for_config_entry(registry, entry.entry_id)
            ids = {r.unique_id: r.entity_id for r in rows}
            setup = sensor.async_setup_entry

            async def previous_sensors(hass, entry, add):
                await setup(hass, entry, lambda entities: add([
                    e for e in entities if e.translation_key not in {
                        'ble_motor_report', 'ble_motor_received', 'ble_battery_percent', 'ble_battery_received'}]))

            with (patch.object(sensor, 'async_setup_entry', previous_sensors),
                  patch.object(switch, 'async_setup_entry', AsyncMock())):
                assert await hass.config_entries.async_reload(entry.entry_id)
                assert sum(state is not None and not state.attributes.get('restored')
                           for state in map(hass.states.get, ids.values())) == 12
            assert await hass.config_entries.async_reload(entry.entry_id)
            rows = er.async_entries_for_config_entry(registry, entry.entry_id)
            assert len(rows) == 17 and ids == {r.unique_id: r.entity_id for r in rows}
            assert not writes
    asyncio.run(run())


def test_idle_selected_v2_latch_publishes_once_without_retry(tmp_path):
    async def run():
        device = SimpleNamespace(address=MAC)
        info = SimpleNamespace(device=device, connectable=True, address=MAC,
                               service_data={SERVICE_UUID: b'\x49\x0c\0\x08'})
        record = dict(BETA, tuya_entry_id='chosen', device_id='offline', category='jtmspro', address=MAC)
        with (patch.object(hub.bluetooth, 'async_last_service_info', return_value=None),
              patch('custom_components.tuya_ble_lock.ble_session.establish_connection',
                    side_effect=ConnectionError) as connect):
            async with installation(tmp_path, record, device=device) as (hass, entry, callbacks, writes):
                await hass.async_block_till_done(wait_background_tasks=True)
                coordinator = entry.runtime_data.coordinators[MAC]
                assert coordinator.state['failure_stage'] == 'connect'
                assert coordinator._session._client is None
                assert coordinator._session._device_store is entry.runtime_data.device_store
                callback, = callbacks
                with (patch.object(coordinator, 'async_one_shot_status') as refresh,
                      patch.object(coordinator, 'async_update_listeners') as publish):
                    callback(info, None)
                    assert coordinator.state['failure_stage'] == 'security v2 required'
                    callback(info, None)
                    publish.assert_called_once()
                    refresh.assert_not_called()
                connect.assert_awaited_once()
                assert not writes
    asyncio.run(run())


def test_selected_v2_replay_preserves_route_and_attempts_once(tmp_path):
    async def run():
        device = SimpleNamespace(address=MAC)
        info = SimpleNamespace(device=SimpleNamespace(address=MAC), connectable=True, address=MAC,
                               service_data={SERVICE_UUID: b'\x49\x0c\0\x08'})
        record = dict(BETA, tuya_entry_id='chosen', device_id='offline', category='jtmspro', address=MAC)
        with (patch.object(hub.bluetooth, 'async_last_service_info', return_value=info),
              patch.object(TuyaBLELockSession, 'async_connect_single_attempt', return_value=False) as attempt):
            async with installation(tmp_path, record, device=device, replay=[info]) as (hass, entry, callbacks, _):
                await hass.async_block_till_done(wait_background_tasks=True)
                session = entry.runtime_data.coordinators[MAC]._session
                assert session.requires_v2 and session._ble_device is device
                callback, = callbacks
                callback(info, None)
                await hass.async_block_till_done(wait_background_tasks=True)
                assert session._ble_device is info.device
                attempt.assert_awaited_once()
    asyncio.run(run())


def test_enabled_upgrade_reload(tmp_path):
    from test_cloud_monitor import setup

    async def run():
        async with setup(tmp_path, (0,)) as s:
            before = original_ids(s.hass)
            registry = er.async_get(s.hass)
            ids = {row.unique_id: row.id for row in
                   er.async_entries_for_config_entry(registry, s.entry.entry_id)}
            assert f'{MAC}_cloud_refresh' in ids
            assert len(ids) == 26
            assert f'{MAC}_last_reported_lock_state' in ids and f'{MAC}_motor_report_recency' in ids
            await s.monitors[0].async_refresh()
            assert len(s.api.calls) == 3
            s.api.calls.clear()
            assert await s.hass.config_entries.async_reload(s.entry.entry_id)
            assert original_ids(s.hass) == before
            assert s.entry.runtime_data.coordinators[MAC].state['cloud_activity'] == 0
            rows = er.async_entries_for_config_entry(registry, s.entry.entry_id)
            assert len(rows) == len(ids) and ids == {r.unique_id: r.id for r in rows}
            assert not s.api.calls
    asyncio.run(run())


def test_legacy_record_with_v2_advertisement_stops_before_gatt(tmp_path):
    async def run():
        async with installation(tmp_path) as (hass, entry, callbacks, writes):
            coordinator = entry.runtime_data.coordinators[MAC]
            with patch('custom_components.tuya_ble_lock.ble_session.establish_connection') as connect:
                next(iter(callbacks))(SimpleNamespace(
                    device=SimpleNamespace(address=MAC), connectable=True,
                    service_data={hub.SERVICE_UUID: b'\x49\x0c\x00\x08' + b'x'*8}), None)
                await hass.async_block_till_done(wait_background_tasks=True)
                assert coordinator.state['failure_stage'] == 'security v2 credentials'
                connect.assert_not_called()
                assert not writes
    asyncio.run(run())


def test_reload_does_not_dispatch(tmp_path):
    async def run():
        async with installation(tmp_path) as (hass, entry, callbacks, writes):
            previous = callbacks.copy()
            assert await hass.config_entries.async_reload(entry.entry_id)
            assert len(callbacks) == 1 and callbacks.isdisjoint(previous)
            coordinator = entry.runtime_data.coordinators[MAC]
            assert {'failure_stage', 'tuya_transport', 'ble_transport'} <= set(coordinator.diagnostic_keys)
            for key in coordinator.diagnostic_keys:
                entity_id = er.async_get(hass).async_get_entity_id(
                    'sensor', hub.DOMAIN, f'{MAC}_{key}')
                state = hass.states.get(entity_id)
                assert state is not None
                for secret in (MAC, BETA['uuid'], BETA['login_key'], BETA['virtual_id']):
                    assert secret not in str(state.as_dict())
            assert writes == []
    asyncio.run(run())


@pytest.mark.parametrize('record', [BETA, dict(BETA, tuya_entry_id='missing', address=MAC,
                                              category='jtmspro', device_id='offline')])
def test_controls_need_imported_keys(tmp_path, record):
    async def run():
        async with installation(tmp_path, record) as (hass, entry, _, writes):
            data = entry.runtime_data
            if 'tuya_entry_id' in record:
                assert not data.sharing[MAC].available
            else:
                assert not data.sharing
            coordinator = data.coordinators[MAC]
            for request in (coordinator.async_lock, coordinator.async_unlock):
                with pytest.raises(HomeAssistantError, match='missing'):
                    await request()
            entities = er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)
            unverified_controls = [e for e in entities if e.domain != 'sensor'
                                   and (e.domain, e.unique_id) not in {
                                       ('button', f'{MAC}_refresh'), ('lock', f'{MAC}_lock'), ('switch', f'{MAC}_ble_persistent_connection')}]
            assert not unverified_controls
            assert writes == []
    asyncio.run(run())
