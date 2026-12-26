"""Offline panel tests using disposable HA registries and synthetic evidence."""

import asyncio
import json
from datetime import UTC, datetime
from functools import wraps
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock, patch

import pytest
import probatio
from homeassistant.auth import EVENT_USER_UPDATED
from homeassistant.components import websocket_api
from homeassistant.core import HomeAssistant
from test_cloud_monitor import setup as cloud_setup
from test_upgrade import BETA, MAC, installation

from custom_components.tuya_ble_lock import DOMAIN, DeviceStore, Directory, DirectoryStore
from custom_components.tuya_ble_lock.management import Management
from custom_components.tuya_ble_lock.management_ws import register
from custom_components.tuya_ble_lock.observations import Evidence, Observation


def connection():
    return NS(user=NS(id='admin', is_active=True, is_admin=True), subscriptions={}, sent=[],
              send_result=Mock(), send_error=Mock())


def request(hass, entry, conn, op, **fields):
    command = f'{DOMAIN}/{op}'
    handler, schema = hass.data[websocket_api.DOMAIN][command]
    msg = schema(dict(id=1, type=command, entry_id=entry.entry_id, **fields))
    handler(hass, conn, msg)


def offline(test):
    @wraps(test)
    def run(**kwargs):
        asyncio.run(test(**kwargs))
    return run


@offline
async def test_admin_revoked(tmp_path):
    async with installation(tmp_path) as (hass, entry, *_):
        conn = connection()
        sent = conn.sent
        conn.send_event = lambda _, event: sent.append(event)
        request(hass, entry, conn, 'subscribe')
        assert sent and conn.subscriptions
        sent.clear()
        conn.user.is_admin = False
        entry.runtime_data.coordinators[MAC].async_update_listeners()
        assert sent == []
        assert not conn.subscriptions
        request(hass, entry, conn, 'snapshot')
        conn.send_error.assert_called_once()


@offline
async def test_deactivation_without_updates(tmp_path):
    async with installation(tmp_path) as (hass, entry, *_):
        conn = connection()
        conn.send_event = Mock()
        request(hass, entry, conn, 'subscribe')
        conn.user.is_active = False
        hass.bus.async_fire(EVENT_USER_UPDATED, {'user_id': conn.user.id})
        await hass.async_block_till_done()
        assert not conn.subscriptions
        conn.send_event.assert_called_once()


@offline
async def test_revoked_while_queued(tmp_path):
    async with installation(tmp_path) as (hass, entry, *_):
        data = entry.runtime_data
        conn = connection()
        async with data.directory._lock:
            request(hass, entry, conn, 'edit', revision=0, change=dict(op='create', name='Kim'))
            conn.user.is_admin = False
        await hass.async_block_till_done(wait_background_tasks=True)
        assert data.directory.snapshot()['revision'] == 0
        conn.user.is_admin = True
        target = data.management.snapshot()['locks'][0]['target']
        refresh = AsyncMock(side_effect=lambda: setattr(conn.user, 'is_admin', False))
        with patch.object(data.coordinators[MAC], 'async_request_refresh', refresh):
            request(hass, entry, conn, 'refresh', target=target)
            await hass.async_block_till_done(wait_background_tasks=True)
        refresh.assert_awaited_once_with()
        assert conn.send_error.call_count == 2
        conn.send_result.assert_not_called()


@offline
async def test_ambiguous_identity(tmp_path):
    other = '02:00:00:00:00:07'
    async with installation(tmp_path, extra={other: dict(BETA)}, valid=(MAC, other)) as (_, entry, *_):
        assert entry.runtime_data.management.snapshot()['locks'] == []


@offline
async def test_unload(tmp_path):
    async with installation(tmp_path) as (hass, entry, *_):
        conn = connection()
        conn.send_event = Mock()
        listeners = []

        def listen(fn):
            listeners.append(fn)
            return lambda: listeners.remove(fn)

        manager = entry.runtime_data.management
        target = manager.snapshot()['locks'][0]['target']
        handlers = hass.data[websocket_api.DOMAIN].copy()
        with patch.object(entry.runtime_data.coordinators[MAC], 'async_add_listener', listen):
            request(hass, entry, conn, 'subscribe')
            assert listeners
            conn.subscriptions.pop(1)()
            assert listeners == []
            request(hass, entry, conn, 'subscribe')
            assert await hass.config_entries.async_reload(entry.entry_id)
        assert listeners == [] and not conn.subscriptions
        register(hass)
        assert handlers == hass.data[websocket_api.DOMAIN]
        with pytest.raises(ValueError):
            manager.resolve(target)
        assert entry.runtime_data.management.resolve(target) is entry.runtime_data.coordinators[MAC]


@offline
async def test_private_snapshot(tmp_path):
    async with installation(tmp_path, record=dict(BETA, name=MAC)) as (hass, entry, *_):
        data = entry.runtime_data
        coordinator = data.coordinators[MAC]
        manager = data.management
        assert manager.snapshot()['locks'][0]['readings'] == {'battery_percent': None, 'motor_report': None}
        now = datetime.now(UTC)
        coordinator.state.update(raw='raw-frame', failure_stage='synthetic-key')
        coordinator.evidence.accept(Observation(MAC, 'ble', 'battery_percent', 0, None, now))
        coordinator.evidence.accept(Observation(MAC, 'developer', 'motor_report', 1, now, now))
        snapshot = manager.snapshot()
        for secret in (MAC, BETA['uuid'], BETA['virtual_id'], BETA['login_key'], BETA['product_id'],
                       'synthetic-key', 'raw-frame'):
            assert secret not in json.dumps(snapshot)
        lock, = snapshot['locks']
        assert lock['readings']['battery_percent'] == dict(source='ble', value=0, observed_at=None,
                                                          received_at=now.isoformat())
        assert lock['readings']['motor_report']['source'] == 'developer'
        assert not lock['actions']['lock']['supported'] and not lock['actions']['unlock']['supported']


@offline
async def test_replacement_target(tmp_path):
    async with installation(tmp_path) as (hass, entry, *_):
        data = entry.runtime_data
        target = data.management.snapshot()['locks'][0]['target']
        record = data.device_store.devices[MAC]
        record['uuid'] = 'x' * 16
        conn = connection()
        with patch.object(data.coordinators[MAC], 'async_request_refresh') as refresh:
            request(hass, entry, conn, 'refresh', target=target)
            await hass.async_block_till_done()
            assert refresh.await_count == 0
        conn.send_error.assert_called_once()
        record.update(BETA)
        with pytest.raises(ValueError):
            data.management.resolve(target)
        assert await hass.config_entries.async_reload(entry.entry_id)
        assert entry.runtime_data.management.snapshot()['locks'][0]['target'] != target


@offline
async def test_corrupt_registration_map(tmp_path):
    async with installation(tmp_path) as (hass, entry, *_):
        path = tmp_path / '.storage' / f'{DOMAIN}.directory.{entry.entry_id}.registrations'
        malformed = b'{"version":1}'
        await asyncio.to_thread(path.write_bytes, malformed)
        assert await hass.config_entries.async_reload(entry.entry_id)
        assert not entry.runtime_data.management.snapshot()['editable']
        assert await asyncio.to_thread(path.read_bytes) == malformed


@pytest.mark.parametrize('change', ['replace', 'remove', 'identity', 'other_store'])
@offline
async def test_durable_registration(tmp_path, change):
    hass = HomeAssistant(str(tmp_path))
    store = DeviceStore(hass)
    await store.async_load()
    await store.async_add_device(MAC, dict(BETA))
    entry = NS(entry_id='offline')

    async def load():
        devices = DeviceStore(hass)
        await devices.async_load()
        directory = Directory(DirectoryStore(hass, 'offline.directory'))
        await directory.async_load()
        coordinator = NS(mac=MAC, device_data=devices.devices[MAC], device_name='Test',
                         profile=dict(monitor_only=True, product_id=BETA['product_id']),
                         state={}, evidence=Evidence(MAC), _stopping=False)
        entry.runtime_data = NS(directory=directory, device_store=devices, coordinators={MAC: coordinator},
                                cloud_monitors={})
        manager = Management(entry)
        await manager.async_start()
        return manager

    manager = await load()
    target = manager.snapshot()['locks'][0]['target']
    directory = entry.runtime_data.directory
    member, = (await directory.async_apply(0, dict(op='create', name='Kim')))['members']
    await directory.async_apply(1, dict(op='assign', member_id=member['member_id'], target=target))
    await manager.async_close()
    manager = await load()
    assert manager.resolve(target) is entry.runtime_data.coordinators[MAC]
    store = entry.runtime_data.device_store
    if change == 'other_store':
        other = DeviceStore(hass)
        await other.async_load()
        await other.async_add_device(MAC, dict(BETA))
    elif change == 'remove':
        await store.async_remove_device(MAC)
        await store.async_add_device(MAC, dict(BETA))
    elif change == 'replace':
        await store.async_add_device(MAC, dict(BETA))
    else:
        await store.async_update_device(MAC, uuid='x' * 16)
    with pytest.raises(ValueError):
        manager.resolve(target)
    await manager.async_close()
    manager = await load()
    snapshot = manager.snapshot()
    assert snapshot['assignments'][0]['target'] == target != snapshot['locks'][0]['target']
    assert snapshot['assignments'][0]['orphaned']
    await manager.async_close()
    await hass.async_stop(force=True)


@offline
async def test_snapshot_history_no_poll(tmp_path):
    async with cloud_setup(tmp_path, (0,)) as s:
        await s.monitors[0].async_refresh()
        calls = list(s.api.calls)
        s.data.coordinators[MAC].record_command_outcome('uncertain')
        snapshot = s.data.management.snapshot()
        assert {row['kind'] for row in snapshot['activity']} >= {'access', 'command'}
        assert all('member_id' not in row for row in snapshot['activity'])
        assert 'private-record' not in json.dumps(snapshot)
        assert calls == s.api.calls


@offline
async def test_ws_validation_and_success(tmp_path):
    async with installation(tmp_path) as (hass, entry, *_):
        conn = connection()
        request(hass, entry, conn, 'snapshot')
        target = conn.send_result.call_args.args[1]['locks'][0]['target']
        with pytest.raises(probatio.Invalid):
            request(hass, entry, conn, 'snapshot', extra=True)
        request(hass, NS(entry_id='other'), conn, 'snapshot')
        request(hass, entry, conn, 'edit', revision=0, change=dict(op='create', name='Kim', extra=True))
        request(hass, entry, conn, 'edit', revision=0, change=dict(op='create', name='Kim'))
        await hass.async_block_till_done(wait_background_tasks=True)
        member, = conn.send_result.call_args.args[1]['members']
        assign = dict(op='assign', member_id=member['member_id'])
        request(hass, entry, conn, 'edit', revision=1, change=dict(assign, target='0' * 32))
        request(hass, entry, conn, 'edit', revision=1, change=dict(assign, target=target))
        await hass.async_block_till_done(wait_background_tasks=True)
        assert conn.send_error.call_count == 3
        link, = conn.send_result.call_args.args[1]['assignments']
        assert not link['orphaned']
        with patch.object(entry.runtime_data.coordinators[MAC], 'async_request_refresh') as refresh:
            request(hass, entry, conn, 'refresh', target=target)
            await hass.async_block_till_done()
            refresh.assert_awaited_once_with()
        assert await hass.config_entries.async_reload(entry.entry_id)
        assert entry.runtime_data.management.snapshot()['assignments'] == [link]


@offline
async def test_edit_and_drain(tmp_path):
    async with installation(tmp_path) as (hass, entry, *_):
        data = entry.runtime_data
        conn = connection()
        started, finish = asyncio.Event(), asyncio.Event()
        save = data.directory._store.async_save

        async def pause(payload):
            started.set()
            await finish.wait()
            await save(payload)

        with patch.object(data.directory._store, 'async_save', pause):
            request(hass, entry, conn, 'edit', revision=0, change=dict(op='create', name='Kim'))
            await asyncio.wait_for(started.wait(), 2)
            closing = asyncio.create_task(data.management.async_close())
            await asyncio.sleep(0)
            assert not closing.done()
            finish.set()
            await closing
        assert data.directory.snapshot()['revision'] == 1
        conn.send_result.assert_not_called()
