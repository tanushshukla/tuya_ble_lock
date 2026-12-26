"""Offline panel tests using disposable HA registries and synthetic evidence."""

import asyncio
import json
from datetime import UTC, datetime
from functools import wraps
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock, patch

import pytest
from homeassistant.auth import EVENT_USER_UPDATED, auth_manager_from_config
from homeassistant.auth.const import GROUP_ID_ADMIN
from homeassistant.components import websocket_api
from homeassistant.components.websocket_api.commands import handle_unsubscribe_events
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from test_cloud_monitor import setup as cloud_setup
from test_upgrade import BETA, MAC, installation

from custom_components.tuya_ble_lock import DOMAIN, DeviceStore, Directory, DirectoryStore
from custom_components.tuya_ble_lock.management import Management
from custom_components.tuya_ble_lock import authorization, dispatch, management_ws
from test_dispatch import Route
from custom_components.tuya_ble_lock.management_ws import register
from custom_components.tuya_ble_lock.observations import Evidence, Observation


class Connection(websocket_api.ActiveConnection):
    """Capture serialized replies after HA checks message order and revocation."""

    def __init__(self, hass, user, token):
        self.sent = []
        super().__init__(Mock(), hass, self.capture, user, token, None,
                         lambda: hass.loop.call_soon(self.async_handle_close))
        self.subscriptions['auth'] = hass.auth.async_register_revoke_token_callback(
            token.id, self.async_auth_revoked)

    def capture(self, message):
        self.sent.append(message if isinstance(message, dict) else json.loads(message))


async def connection(hass):
    hass.auth = await auth_manager_from_config(hass, [], [])
    user = await hass.auth.async_create_system_user('Fixture', group_ids=[GROUP_ID_ADMIN])
    token = await hass.auth.async_create_refresh_token(user)
    websocket_api.async_register_command(hass, handle_unsubscribe_events)
    return Connection(hass, user, token)


def request(hass, entry, conn, op, **fields):
    conn.async_handle(dict(id=conn.last_id + 1, type=f'{DOMAIN}/{op}', entry_id=entry.entry_id, **fields))


def offline(test):
    @wraps(test)
    def run(**kwargs):
        asyncio.run(test(**kwargs))
    return run


@offline
async def test_replay(tmp_path, monkeypatch):
    await exercise_command(tmp_path, 'replay', monkeypatch)


@offline
async def test_account_swap(tmp_path, monkeypatch):
    await exercise_command(tmp_path, 'account_swap', monkeypatch)


@pytest.mark.parametrize('scenario', ['reload', 'revision', 'permission', 'origin', 'revoked', 'disconnect'])
@offline
async def test_confirmed_command(tmp_path, scenario, monkeypatch):
    await exercise_command(tmp_path, scenario, monkeypatch)


async def exercise_command(tmp_path, scenario, monkeypatch):
    async with installation(tmp_path) as (hass, entry, *_):
        conn = await connection(hass)
        manager = entry.runtime_data.management
        target = manager.snapshot()['locks'][0]['target']
        c = manager.resolve(target)
        route = Route('ble')
        route.product_id = BETA['product_id']
        monkeypatch.setattr(c, '_session', route)
        binding = dict(product_id=BETA['product_id'], registration=entry.runtime_data.device_store.registration(MAC),
                       account_stamp='original', grant=True)
        monkeypatch.setattr(dispatch, '_binding', lambda _: binding.copy())
        monkeypatch.setattr(authorization, '_VERIFIERS', {(BETA['product_id'], 'lock', 'ble'): lambda b: True})
        fields = dict(target=target, action='lock', revision=0)
        request(hass, entry, conn, 'confirm', **fields)
        assert not conn.sent[-1]['success']
        origin = Mock(return_value=True)
        monkeypatch.setattr(management_ws, '_human_origin', origin)
        request(hass, entry, conn, 'confirm', **fields)
        assert not conn.sent[-1]['success']  # no permission target
        registry = er.async_get(hass)
        entity = registry.async_get_or_create('lock', DOMAIN, f'{MAC}_lock', config_entry=entry)
        hass.states.async_set(entity.entity_id, 'unknown')
        permission = Mock(return_value=True)
        monkeypatch.setattr(type(conn.user.permissions), 'check_entity', permission)
        request(hass, entry, conn, 'snapshot')
        actions = conn.sent[-1]['result']['locks'][0]['actions']
        assert actions['lock']['supported'] and not actions['unlock']['supported']
        permission.assert_called_with(entity.entity_id, 'control')
        request(hass, entry, conn, 'confirm', **fields)
        token = conn.sent[-1]['result']['token']
        other = Connection(hass, conn.user, hass.auth.async_get_refresh_token(conn.refresh_token_id))
        request(hass, entry, other, 'command', token=token, **fields)
        assert not other.sent[-1]['success'] and route.calls == 0
        if scenario == 'account_swap':
            binding['account_stamp'] = 'replacement'
        elif scenario == 'reload':
            assert await hass.config_entries.async_reload(entry.entry_id)
        elif scenario == 'revision':
            await manager.directory.async_apply(0, dict(op='create', name='Jo'))
        elif scenario == 'permission':
            permission.return_value = False
        elif scenario == 'origin':
            origin.return_value = False
        elif scenario == 'revoked':
            conn.user.groups = []
        elif scenario == 'disconnect':
            route.release.clear()
            request(hass, entry, conn, 'command', token=token, **fields)
            await asyncio.wait_for(route.started.wait(), 1)
            conn.async_handle_close()
            route.release.set()
            await hass.async_block_till_done(wait_background_tasks=True)
            assert route.calls == 1 and c.state['command_outcome'] == 'uncertain'
            other.async_handle_close()
            return
        request(hass, entry, conn, 'command', token=token, **fields)
        await hass.async_block_till_done()
        if scenario == 'replay':
            assert conn.sent[-1]['result']['outcome'] == 'accepted'
            request(hass, entry, conn, 'command', token=token, **fields)
            assert route.calls == 1
        else:
            assert route.calls == 0
        assert not conn.sent[-1]['success']
        other.async_handle_close()
        conn.async_handle_close()


@offline
async def test_admin_revoked(tmp_path):
    async with installation(tmp_path) as (hass, entry, *_):
        conn = await connection(hass)
        sent = conn.sent
        request(hass, entry, conn, 'subscribe')
        assert sent[-1]['type'] == 'event' and 1 in conn.subscriptions
        sent.clear()
        conn.user.groups = []
        entry.runtime_data.coordinators[MAC].async_update_listeners()
        assert sent == [dict(type='event', id=1, event={'invalidated': True})]
        assert set(conn.subscriptions) == {'auth'}
        request(hass, entry, conn, 'snapshot')
        assert sent[-1]['error']['code'] == 'unauthorized'
        conn.async_handle_close()


@offline
async def test_deactivation_without_updates(tmp_path):
    async with installation(tmp_path) as (hass, entry, *_):
        conn = await connection(hass)
        request(hass, entry, conn, 'subscribe')
        conn.user.is_active = False
        hass.bus.async_fire(EVENT_USER_UPDATED, {'user_id': conn.user.id})
        await hass.async_block_till_done()
        assert set(conn.subscriptions) == {'auth'}
        assert conn.sent[2:] == [dict(type='event', id=1, event={'invalidated': True})]
        conn.async_handle_close()


@offline
async def test_snapshot_failure_retires_open_subscription(tmp_path):
    async with installation(tmp_path) as (hass, entry, *_):
        conn = await connection(hass)
        request(hass, entry, conn, 'subscribe')
        data = entry.runtime_data
        with patch.object(data.management, 'snapshot', side_effect=ValueError('private')):
            data.coordinators[MAC].async_update_listeners()
        data.coordinators[MAC].async_update_listeners()
        assert conn.sent[2:] == [dict(type='event', id=1, event={'invalidated': True})]
        assert set(conn.subscriptions) == {'auth'}
        request(hass, entry, conn, 'snapshot')
        assert conn.sent[-1]['success']
        conn.async_handle_close()


@offline
async def test_revoked_while_queued(tmp_path):
    async with installation(tmp_path) as (hass, entry, *_):
        data = entry.runtime_data
        conn = await connection(hass)
        groups = conn.user.groups
        async with data.directory._lock:
            request(hass, entry, conn, 'edit', revision=0, change=dict(op='create', name='Kim'))
            conn.user.groups = []
        await hass.async_block_till_done(wait_background_tasks=True)
        assert data.directory.snapshot()['revision'] == 0
        conn.user.groups = groups
        target = data.management.snapshot()['locks'][0]['target']
        refresh = AsyncMock(side_effect=lambda: setattr(conn.user, 'groups', []))
        with patch.object(data.coordinators[MAC], 'async_request_refresh', refresh):
            request(hass, entry, conn, 'refresh', target=target)
            await hass.async_block_till_done(wait_background_tasks=True)
        refresh.assert_awaited_once_with()
        assert [m['success'] for m in conn.sent] == [False, False]
        conn.async_handle_close()


@pytest.mark.parametrize('reason', ['token', 'user', 'disconnect', 'token_without_close'])
@offline
async def test_queued_connection_loss(tmp_path, reason):
    async with installation(tmp_path) as (hass, entry, *_):
        conn = await connection(hass)
        data = entry.runtime_data
        request(hass, entry, conn, 'subscribe')
        assert 1 in conn.subscriptions
        async with data.directory._lock:
            request(hass, entry, conn, 'edit', revision=0, change=dict(op='create', name='Kim'))
            assert data.directory._lock._waiters
            if reason == 'disconnect':
                conn.async_handle_close()
            elif reason == 'user':
                await hass.auth.async_remove_user(conn.user)
            else:
                if reason == 'token_without_close':
                    conn.subscriptions.pop('auth')()
                hass.auth.async_remove_refresh_token(hass.auth.async_get_refresh_token(conn.refresh_token_id))
            assert conn.user.is_admin and conn.user.is_active
        await hass.async_block_till_done(wait_background_tasks=True)
        assert data.directory.snapshot()['revision'] == 0
        assert not conn.subscriptions and not data.management._subscriptions
        events = [m for m in conn.sent[2:] if m['type'] == 'event']
        terminal = [dict(type='event', id=1, event={'invalidated': True})]
        if reason == 'token_without_close':
            assert events == terminal
        elif reason == 'user':  # Removal and socket close can race.
            assert events in ([], terminal)
        else:
            assert not events
        if reason == 'token_without_close':
            conn.async_handle_close()


@offline
async def test_ambiguous_identity(tmp_path):
    other = '02:00:00:00:00:07'
    async with installation(tmp_path, extra={other: dict(BETA)}, valid=(MAC, other)) as (_, entry, *_):
        assert entry.runtime_data.management.snapshot()['locks'] == []


@offline
async def test_unload(tmp_path):
    async with installation(tmp_path) as (hass, entry, *_):
        conn = await connection(hass)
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
            conn.async_handle(dict(id=2, type='unsubscribe_events', subscription=1))
            assert conn.sent[-1]['success']
            assert listeners == []
            request(hass, entry, conn, 'subscribe')
            assert await hass.config_entries.async_reload(entry.entry_id)
        assert listeners == [] and set(conn.subscriptions) == {'auth'}
        assert conn.sent[-1] == dict(type='event', id=3, event={'invalidated': True})
        request(hass, entry, conn, 'subscribe')
        assert conn.sent[-1]['id'] == 4 and conn.sent[-1]['type'] == 'event'
        conn.async_handle_close()
        assert not conn.subscriptions and not entry.runtime_data.management._subscriptions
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


@pytest.mark.parametrize('name', ['Front OFFLINE', MAC.replace(':', '-'), 'Lock 0200.0000.0006',
                                  'Lock ' + b'offline'.hex(), 'sample lock'])
@offline
async def test_private_aliases(tmp_path, name):
    async with installation(tmp_path, record=dict(BETA, name=name)) as (_, entry, *_):
        lock, = entry.runtime_data.management.snapshot()['locks']
        assert lock['name'] == lock['model']


@pytest.mark.parametrize('failure', ['retirement', 'all_writes', 'lost_memory'])
@offline
async def test_failed_retirement(tmp_path, failure):
    async with installation(tmp_path) as (hass, entry, *_):
        data = entry.runtime_data
        target = data.management.snapshot()['locks'][0]['target']
        member, = (await data.directory.async_apply(0, dict(op='create', name='Jo')))['members']
        await data.directory.async_apply(1, dict(op='assign', member_id=member['member_id'], target=target))
        record = data.device_store.devices[MAC]
        record['uuid'] = 'z' * 16
        assert data.management.snapshot()['assignments'][0]['orphaned']
        record.update(BETA)
        failing = DirectoryStore if failure == 'all_writes' else data.directory._registration_store
        with patch.object(failing, 'async_save', side_effect=OSError):
            if failure == 'lost_memory':
                await data.management.async_close()
                hass.data[DOMAIN].pop('pending_retirements', None)
            assert await hass.config_entries.async_reload(entry.entry_id)
            snapshot = entry.runtime_data.management.snapshot()
            assert snapshot['assignments'][0]['orphaned']
            if failure == 'all_writes':
                assert not snapshot['editable']
        for _ in range(2):
            assert await hass.config_entries.async_reload(entry.entry_id)
            snapshot = entry.runtime_data.management.snapshot()
            assert snapshot['editable'] and snapshot['locks'][0]['target'] != target
            assert snapshot['assignments'][0]['orphaned']


@pytest.mark.parametrize('mutation', ['remove', 'update', 'replace'])
@offline
async def test_stale_store(tmp_path, mutation):
    hass = HomeAssistant(str(tmp_path))
    first, stale = DeviceStore(hass), DeviceStore(hass)
    await first.async_load()
    await first.async_add_device(MAC, dict(BETA))
    await stale.async_load()
    old = first.registration(MAC)
    await first.async_add_device(MAC, dict(BETA))
    current = first.registration(MAC)
    assert current and current != old
    with pytest.raises(ValueError):
        if mutation == 'remove':
            await stale.async_remove_device(MAC)
        elif mutation == 'update':
            await stale.async_update_device(MAC, name='stale')
        else:
            await stale.async_add_device(MAC, dict(BETA))
    await stale.async_load()
    assert stale.registration(MAC) == current and stale.devices[MAC] == BETA
    await hass.async_stop(force=True)


@offline
async def test_independent_device_writers(tmp_path):
    hass = HomeAssistant(str(tmp_path))
    first, stale = DeviceStore(hass), DeviceStore(hass)
    await first.async_load()
    await first.async_add_device(MAC, dict(BETA))
    await stale.async_load()
    second = '02:00:00:00:00:07'
    third = '02:00:00:00:00:08'
    replacement = dict(BETA, uuid='a' * 16)
    await first.async_add_device(MAC, replacement)
    current = first.registration(MAC)
    await stale.async_add_device(second, dict(BETA, uuid='b' * 16, virtual_id='bb'))
    await asyncio.gather(first.async_update_device(MAC, name='Current'),
                         stale.async_add_device(third, dict(BETA, uuid='c' * 16, virtual_id='cc')))
    loaded = DeviceStore(hass)
    await loaded.async_load()
    assert loaded.registration(MAC) == current
    assert loaded.devices[MAC] == dict(replacement, name='Current')
    assert set(loaded.devices) == {MAC, second, third}
    await hass.async_stop(force=True)


@offline
async def test_new_and_explicitly_empty_inventory(tmp_path):
    hass = HomeAssistant(str(tmp_path))
    store = DeviceStore(hass)
    await store.async_load()
    assert store.inventory_missing and not store.devices
    await store.async_add_device(MAC, BETA)
    await store.async_remove_device(MAC)
    await store.async_load()
    assert not store.inventory_missing and not store.devices
    await hass.async_stop(force=True)


@offline
async def test_add_before_load_keeps_registration(tmp_path):
    hass = HomeAssistant(str(tmp_path))
    store = DeviceStore(hass)
    await store.async_add_device(MAC, BETA)
    assert store.get_device(MAC) == BETA
    identity = store.registration(MAC)
    await store.async_load()
    assert identity and store.registration(MAC) == identity
    await hass.async_stop(force=True)


@pytest.mark.parametrize('broken', [None, b'{', {}, {'devices': []}, {'devices': {}, 'generations': []}])
@offline
async def test_unavailable_inventory_preserves_links(tmp_path, broken):
    async with installation(tmp_path) as (hass, entry, *_):
        data = entry.runtime_data
        target = data.management.snapshot()['locks'][0]['target']
        member, = (await data.directory.async_apply(0, dict(op='create', name='Kim')))['members']
        await data.directory.async_apply(1, dict(op='assign', member_id=member['member_id'], target=target))
        root = tmp_path / '.storage'
        path = root / 'tuya_ble_lock_devices'
        original = await asyncio.to_thread(path.read_bytes)
        corrupt = broken if isinstance(broken, bytes) else json.dumps(
            {**json.loads(original), 'data': broken}).encode()

        def metadata():
            return {p.name: p.read_bytes() for p in root.glob(f'{DOMAIN}.directory.{entry.entry_id}*')}

        before = await asyncio.to_thread(metadata)
        if broken is None:
            await asyncio.to_thread(path.unlink)
        else:
            await asyncio.to_thread(path.write_bytes, corrupt)
        try:
            loaded = await hass.config_entries.async_reload(entry.entry_id)
            assert await asyncio.to_thread(metadata) == before
            if broken is None:
                assert not loaded or not entry.runtime_data.management.snapshot()['editable']
                other = '02:00:00:00:00:99'
                assert other != MAC
                fresh = DeviceStore(hass)
                with pytest.raises(ValueError, match='Missing device inventory'):
                    await fresh.async_add_device(other, dict(BETA, uuid='z' * 16, virtual_id='other'))
                await fresh.async_load()
                with pytest.raises(ValueError, match='Missing device inventory'):
                    await fresh.async_remove_device(other)
                with pytest.raises(ValueError, match='Missing device inventory'):
                    await fresh.async_update_device(other, name='Other')
                assert await asyncio.to_thread(metadata) == before
                assert not await asyncio.to_thread(path.exists)
            else:
                assert not loaded
                assert await asyncio.to_thread(path.read_bytes) == corrupt
        finally:
            await asyncio.to_thread(path.write_bytes, original)
            assert await hass.config_entries.async_reload(entry.entry_id)
        snapshot = entry.runtime_data.management.snapshot()
        assert snapshot['locks'][0]['target'] == target
        assert not snapshot['assignments'][0]['orphaned']


@offline
async def test_uncertain_device_write(tmp_path):
    hass = HomeAssistant(str(tmp_path))
    store = DeviceStore(hass)
    await store.async_load()
    await store.async_add_device(MAC, dict(BETA))
    original = store.registration(MAC)
    with patch.object(DirectoryStore, 'async_save', side_effect=OSError), pytest.raises(OSError):
        await store.async_add_device(MAC, dict(BETA, uuid='b' * 16))
    assert store.registration(MAC) is None
    with patch.object(store._store, 'async_load', side_effect=OSError), pytest.raises(OSError):
        await store.async_load()
    assert store.registration(MAC) is None
    with pytest.raises(ValueError):
        await store.async_remove_device(MAC)
    await store.async_load()
    assert store.registration(MAC) == original and store.devices[MAC] == BETA
    await hass.async_stop(force=True)


@pytest.mark.parametrize('product', ['0w6ulw3t', 'wzgi63aj'])
@offline
async def test_direct_motor_receipts(tmp_path, product):
    async with installation(tmp_path, record=dict(BETA, product_id=product)) as (hass, entry, *_):
        manager = entry.runtime_data.management
        target = manager.snapshot()['locks'][0]['target']
        c = manager.resolve(target)
        on, off = {'id': 47, 'raw': b'\x01'}, {'id': 47, 'raw': b'\x00'}
        c._process_dp_reports([off])
        with patch.object(type(c._session), 'authenticated', True):
            c._process_dp_reports([on, {'id': 8, 'raw': b'\x01'}, {'id': 47, 'raw': b'\x02'}, off])
            snapshot = manager.snapshot()
            lock = snapshot['locks'][0]
            report = lock['readings']['motor_report']
            assert report['value'] == 0 and lock['handle'] is lock['door'] is None
            assert snapshot['activity'] == [
                {'target': target, 'kind': 'motor', 'value': value, 'source': 'ble',
                 'observed_at': None, 'received_at': report['received_at']} for value in (1, 0)]
            c._process_dp_reports([on] * 21 + [off])
            assert [row['value'] for row in manager.snapshot()['activity']] == [1] * 19 + [0]
            now = datetime.now(UTC)
            c.evidence.accept(Observation(MAC, 'developer', 'motor_report', 1,
                                          datetime.fromisoformat(report['received_at']), now))
            assert manager.snapshot()['locks'][0]['readings']['motor_report'] is None
            assert len(manager.snapshot()['activity']) == 20
        assert await hass.config_entries.async_reload(entry.entry_id)
        assert not c.motor_receipts and not entry.runtime_data.management.snapshot()['activity']


@offline
async def test_replacement_target(tmp_path):
    async with installation(tmp_path) as (hass, entry, *_):
        data = entry.runtime_data
        target = data.management.snapshot()['locks'][0]['target']
        c = data.management.resolve(target)
        with patch.object(type(c._session), 'authenticated', True):
            c._process_dp_reports([{'id': 47, 'raw': b'\x01'}])
        assert data.management.snapshot()['activity']
        record = data.device_store.devices[MAC]
        record['uuid'] = 'x' * 16
        conn = await connection(hass)
        with patch.object(data.coordinators[MAC], 'async_request_refresh') as refresh:
            request(hass, entry, conn, 'refresh', target=target)
            await hass.async_block_till_done()
            assert refresh.await_count == 0
        assert not conn.sent[-1]['success']
        conn.async_handle_close()
        assert not c.motor_receipts and not data.management.snapshot()['activity']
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
                         state={}, evidence=Evidence(MAC), motor_receipts=[], _stopping=False)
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
@pytest.mark.parametrize('online,status', [(True, 'online'), (False, 'offline'), (1, 'unknown')])
@pytest.mark.parametrize('remote,users,expected', [
    (dict(remote_unlock_type='remoteUnlockWithPwd', open=True), [{'name': 'discard-me'}], ('with_password', 'nonempty')),
    ([dict(remote_unlock_type='remoteUnlockWithoutPwd', open=True)], [], ('without_password', 'empty')),
    ([dict(remote_unlock_type='remoteUnlockWithoutPwd', open=True),
      dict(remote_unlock_type='remoteUnlockWithPwd', open=True)], [], ('both', 'empty')),
    ([dict(remote_unlock_type='remoteUnlockWithPwd', open=True),
      dict(remote_unlock_type='remoteUnlockWithPwd', open=False)], [], ('malformed', 'empty')),
    (dict(remote_unlock_type='remoteUnlockWithPwd', open=False), {}, ('disabled', 'malformed')),
    (dict(remote_unlock_type='remoteUnlockWithPwd', open=1), [None], ('malformed', 'malformed')),
    ([dict(remote_unlock_type='other', open=True)], [], ('malformed', 'empty')),
    ([], [], ('malformed', 'empty')),
    (None, None, ('plan', 'error')),
])
async def test_availability(tmp_path, remote, users, expected, online, status, caplog):
    from test_cloud_api import Session, TOKEN, client

    async with cloud_setup(tmp_path, (0,)) as s:
        conn = await connection(s.hass)
        request(s.hass, s.entry, conn, 'snapshot')
        lock, = conn.sent[-1]['result']['locks']
        assert lock['can_check_availability'] and not s.api.calls
        detail, = s.api.details.values()
        session = Session((200, TOKEN, {}), (200, dict(success=True, result=dict(detail, online=online)), {}),
                          (200, dict(success=remote is not None, result=remote, code=28841101), {}),
                          (200, dict(success=users is not None, result=users, code=0), {}))
        s.monitors[0]._api = client(session)
        request(s.hass, s.entry, conn, 'availability', target=lock['target'], monitor_generation=lock['monitor_generation'])
        await s.hass.async_block_till_done(wait_background_tasks=True)
        assert 'discard-me' not in json.dumps(conn.sent) + caplog.text
        assert conn.sent[-1]['result'] == dict(remote=expected[0], users=expected[1], cloud=status)
        assert len(session.calls) == 4
        assert session.calls[2][0].endswith('/door-lock/remote-unlocks')
        assert session.calls[3][0].endswith('/users')
        assert not s.clock.timers


@offline
async def test_availability_unmonitored(tmp_path):
    async with installation(tmp_path) as (hass, entry, *_):
        conn = await connection(hass)
        request(hass, entry, conn, 'snapshot')
        lock = conn.sent[-1]['result']['locks'][0]
        assert not lock['can_check_availability'] and not lock.get('monitor_generation')
        request(hass, entry, conn, 'availability', target=lock['target'], monitor_generation='stale')
        await hass.async_block_till_done(wait_background_tasks=True)
        assert not conn.sent[-1]['success']


@offline
async def test_availability_generation(tmp_path):
    async with cloud_setup(tmp_path, (0,)) as s:
        conn = await connection(s.hass)

        def snapshot():
            request(s.hass, s.entry, conn, 'snapshot')
            return conn.sent[-1]['result']['locks'][0]

        lock = snapshot()
        marker = lock['monitor_generation']
        assert marker and marker == snapshot()['monitor_generation']
        monitor, = s.monitors
        monitor._pause('unavailable')
        monitor._check_start()
        assert snapshot()['monitor_generation'] != marker
        monitor._api.availability_read = AsyncMock()
        request(s.hass, s.entry, conn, 'availability', target=lock['target'], monitor_generation=marker)
        await s.hass.async_block_till_done(wait_background_tasks=True)
        assert not conn.sent[-1]['success']
        monitor._api.availability_read.assert_not_awaited()


@offline
@pytest.mark.parametrize('stage', ['detail', 'renewal', 'gate', 'users'])
async def test_availability_prerequisite(tmp_path, stage):
    from test_cloud_api import Session, TOKEN, client

    async with cloud_setup(tmp_path, (0,)) as s:
        conn = await connection(s.hass)
        monitor, = s.monitors
        lock, = s.data.management.snapshot()['locks']
        detail, = s.api.details.values()
        token = dict(TOKEN, result=dict(TOKEN['result'], expire_time=1)) if stage == 'renewal' else TOKEN
        responses = [token]
        if stage in ('renewal', 'users'):
            responses.append(dict(success=True, result=detail))
        if stage == 'users':
            responses.append(dict(success=True, result=dict(remote_unlock_type='remoteUnlockWithPwd', open=False)))
        responses.append(dict(success=False, code=28841101))
        session = Session(*[(200, body, {}) for body in responses])
        monitor._api = client(session)
        if stage == 'gate':
            monitor._project.until = 100
        request(s.hass, s.entry, conn, 'availability', target=lock['target'], monitor_generation=monitor._generation)
        await s.hass.async_block_till_done(wait_background_tasks=True)
        if stage == 'users':
            expected = dict(cloud='unknown', remote='disabled', users='plan')
        else:
            expected = dict(cloud='unknown', remote='not_checked', users='not_checked',
                            prerequisite='rate_limit' if stage == 'gate' else 'plan')
        assert conn.sent[-1]['result'] == expected
        assert len(session.calls) == (0 if stage == 'gate' else len(responses))


@offline
@pytest.mark.parametrize('loss', ['pause', 'disconnect', 'limit', 'retire'])
async def test_availability_stale(tmp_path, loss):
    from test_cloud_api import Session, TOKEN, client

    async with cloud_setup(tmp_path, (0,)) as s:
        conn = await connection(s.hass)
        lock, = s.data.management.snapshot()['locks']
        monitor, = s.monitors
        detail, = s.api.details.values()
        session = Session((200, TOKEN, {}), (200, dict(success=True, result=detail), {}),
                          (429, {}, {}))
        monitor._api = client(session)
        request(s.hass, s.entry, conn, 'availability', target=lock['target'], monitor_generation=monitor._generation)
        assert len(session.calls) == 1
        if loss == 'pause':
            monitor._pause('unavailable')
            monitor._check_start()
        elif loss == 'retire':
            monitor.retire()
        elif loss == 'disconnect':
            conn.async_handle_close()
        await s.hass.async_block_till_done(wait_background_tasks=True)
        if loss == 'limit':
            assert conn.sent[-1]['result'] == dict(remote='rate_limit', users='not_checked', cloud='unknown')
            assert len(session.calls) == 3 and monitor._project.until > 0
        else:
            assert len(session.calls) == 1 and not any(m['success'] for m in conn.sent)


@offline
@pytest.mark.parametrize('loss', ['admin', 'suspended', 'binding', 'remote', 'users', 'revoked', 'token'])
async def test_availability_authority(tmp_path, loss):
    async with cloud_setup(tmp_path, (0,)) as s:
        conn = await connection(s.hass)
        lock, = s.data.management.snapshot()['locks']
        monitor, = s.monitors
        reads = []

        async def read(device, kind, guard):
            reads.append(kind)
            if kind == 'detail':
                return {} if loss == 'binding' else s.api.details[device].copy()
            if loss == kind:
                monitor.retire()
            if loss == 'revoked' and kind == 'remote':
                conn.user.groups = []
            if loss == 'token' and kind == 'users':
                conn.subscriptions.pop('auth')()  # Socket remains open after token revocation.
                s.hass.auth.async_remove_refresh_token(s.hass.auth.async_get_refresh_token(conn.refresh_token_id))
            return 'disabled' if kind == 'remote' else 'empty'

        s.api.availability_read = read
        if loss == 'admin':
            conn.user.groups = []
        elif loss == 'suspended':
            monitor._suspended = 'permission'
        request(s.hass, s.entry, conn, 'availability', target=lock['target'], monitor_generation=monitor._generation)
        await s.hass.async_block_till_done(wait_background_tasks=True)
        assert not conn.sent[-1]['success']
        if loss in ('revoked', 'token'):
            assert conn.sent[-1]['error']['code'] == 'unauthorized'
        assert reads == {'admin': [], 'suspended': [], 'binding': ['detail'], 'revoked': ['detail', 'remote'],
                         'token': ['detail', 'remote', 'users'],
                         'remote': ['detail', 'remote'], 'users': ['detail', 'remote', 'users']}[loss]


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
        conn = await connection(hass)
        request(hass, entry, conn, 'snapshot')
        target = conn.sent[-1]['result']['locks'][0]['target']
        request(hass, entry, conn, 'snapshot', extra=True)
        assert not conn.sent[-1]['success']
        request(hass, NS(entry_id='other'), conn, 'snapshot')
        request(hass, entry, conn, 'edit', revision=0, change=dict(op='create', name='Kim', extra=True))
        request(hass, entry, conn, 'edit', revision=0, change=dict(op='create', name='Kim'))
        await hass.async_block_till_done(wait_background_tasks=True)
        member, = conn.sent[-1]['result']['members']
        assign = dict(op='assign', member_id=member['member_id'])
        request(hass, entry, conn, 'edit', revision=1, change=dict(assign, target='0' * 32))
        request(hass, entry, conn, 'edit', revision=1, change=dict(assign, target=target))
        await hass.async_block_till_done(wait_background_tasks=True)
        assert sum(not m['success'] for m in conn.sent) == 4
        link, = conn.sent[-1]['result']['assignments']
        assert not link['orphaned']
        with patch.object(entry.runtime_data.coordinators[MAC], 'async_request_refresh') as refresh:
            request(hass, entry, conn, 'refresh', target=target)
            await hass.async_block_till_done()
            refresh.assert_awaited_once_with()
        assert await hass.config_entries.async_reload(entry.entry_id)
        assert entry.runtime_data.management.snapshot()['assignments'] == [link]
        conn.async_handle_close()


@offline
async def test_edit_and_drain(tmp_path):
    async with installation(tmp_path) as (hass, entry, *_):
        data = entry.runtime_data
        conn = await connection(hass)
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
        assert not any(m['success'] for m in conn.sent)
        conn.async_handle_close()
