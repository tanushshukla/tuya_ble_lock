"""Offline evidence and HA diagnostic tests."""

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock, patch

import pytest

from custom_components.tuya_ble_lock import async_unload_entry
from custom_components.tuya_ble_lock.coordinator import TuyaBLELockCoordinator
from custom_components.tuya_ble_lock.device_profiles import _load_profile_sync
from custom_components.tuya_ble_lock.sensor import async_setup_entry
from custom_components.tuya_ble_lock.observations import Evidence, Observation

now = datetime(2026, 12, 24, tzinfo=UTC)
ttl = timedelta(seconds=5)


def report(value=True, observed=now, field='mechanism', target='test', source='ble'):
    return Observation(target, source, field, value, observed, now)


def test_delayed_cloud_report():
    evidence = Evidence('test', ttl)
    assert evidence.accept(report())
    assert not evidence.accept(report(False, now - timedelta(seconds=1), source='tuya'))
    assert evidence.locked(now) is True


def test_unordered_conflict():
    for observed in (None, now):
        evidence = Evidence('test', ttl)
        evidence.accept(report())
        evidence.accept(report(False, observed, source='tuya'))
        assert not evidence.accept(report())
        assert evidence.locked(now) is None
        later = now + timedelta(seconds=1)
        assert evidence.accept(Observation('test', 'ble', 'mechanism', False, later, later))
        assert evidence.locked(later) is False


def test_expiry():
    evidence = Evidence('test', ttl)
    assert not evidence.accept(report(observed=now - ttl))
    assert evidence.accept(report())
    assert evidence.locked(now + ttl) is None


def test_undated_report_cannot_be_superseded_by_older_event():
    evidence = Evidence('test', ttl)
    evidence.accept(report(False, None))
    evidence.accept(report(True, now - timedelta(seconds=1)))
    assert evidence.locked(now) is None


def test_agreeing_undated_report_preserves_ordering_barrier():
    evidence = Evidence('test', ttl)
    assert evidence.accept(report(observed=now - timedelta(seconds=2)))
    assert not evidence.accept(report(True, None, source='tuya'))
    assert evidence.locked(now) is True
    assert evidence.accept(report(False, now - timedelta(seconds=1)))
    assert evidence.locked(now) is None
    assert not evidence.accept(report())
    later = now + timedelta(seconds=1)
    assert evidence.accept(Observation('test', 'ble', 'mechanism', False, later, later))
    assert evidence.locked(later) is False


def test_restart():
    evidence = Evidence('test', ttl)
    evidence.accept(report())
    assert Evidence('test', ttl).locked(now) is None
    unknown = Evidence('test')
    unknown.accept(report())
    assert unknown.locked(now) is None


def test_motor_is_not_lock_state():
    evidence = Evidence('test', ttl)
    assert evidence.accept(report(1, field='motor_report'))
    assert evidence.locked(now) is None


def test_mixed_report_ordering():
    for key in ('battery_percent', 'motor_report'):
        evidence = Evidence('test')
        def reading(value, observed, minutes):
            return Observation('test', 'ble', key, value, observed, now + timedelta(minutes=minutes))

        assert evidence.accept(reading(0, None, 0))
        assert not evidence.accept(reading(1, now - timedelta(hours=1), 1))
        assert not evidence.accept(reading(1, now, 1))
        assert evidence.value(key, now + ttl) == 0
        assert evidence.accept(reading(1, now + ttl, 2))
        assert not evidence.accept(reading(0, None, 2))
        assert evidence.accept(reading(0, None, 3))
        assert not evidence.accept(reading(1, now + timedelta(minutes=2), 4))
        assert evidence.value(key, now + timedelta(minutes=4)) == 0
        assert not evidence.accept(reading(0, None, 5))
        assert not evidence.accept(reading(1, now + timedelta(minutes=4), 6))
        assert evidence.accept(reading(1, now + timedelta(minutes=7), 7))
        assert not evidence.accept(reading(1, None, 9))
        assert not evidence.accept(reading(0, now + timedelta(minutes=8), 10))


def test_ack_only():
    evidence = Evidence('test', ttl)
    evidence.accept(report('accepted', field='command_outcome'))
    assert evidence.locked(now) is None


def test_duplicate_wrong_target_and_invalid_reports():
    evidence = Evidence('test', ttl)
    assert not evidence.accept(report(target='other'))
    assert not evidence.accept(report(source='cache'))
    assert not evidence.accept(report(1))
    assert not evidence.accept(report(observed=now + ttl))
    assert evidence.accept(report())
    assert not evidence.accept(report())


def monitor():
    loop = asyncio.get_running_loop()
    hass = NS(loop=loop, bus=Mock(), async_create_task=loop.create_task)
    entry = NS(async_on_unload=Mock(), pref_disable_polling=True,
               async_create_background_task=lambda hass, coro, name: loop.create_task(coro))
    session = NS(can_persist=False, authenticated=False, is_connected=False, failure_stage='device info',
                 set_dp_report_callback=Mock(), async_connect_single_attempt=AsyncMock(return_value=False),
                 async_disconnect=AsyncMock(), _collect=AsyncMock(return_value=[]),
                 _dispatch_dp_reports=Mock())
    coordinator = TuyaBLELockCoordinator(hass, entry, 'test', 'fixture', {}, None,
                                         session, _load_profile_sync('0w6ulw3t'))
    entry.runtime_data = NS(coordinators={'test': coordinator})
    return coordinator, session, entry


def test_developer_is_historical_only():
    async def run():
        c, session, _ = monitor()
        session.authenticated = session.is_connected = True
        c.evidence = Evidence('test', ttl)
        clock.now.return_value = now
        c._process_dp_reports([{'id': 8, 'raw': b'\x32'}])
        c.record_command_outcome('accepted')
        stamp = now + ttl
        clock.now.return_value = stamp
        for field in ('door', 'handle', 'mechanism'):
            c._accept_observation(Observation('test', 'ble', field, True, stamp, stamp))
            assert not c.evidence.accept(Observation('test', 'developer', field, False, stamp, stamp))
        protected = ('last_contact', 'command_outcome', 'door', 'handle', 'mechanism')
        before = {key: c.state[key] for key in protected}
        assert before['last_contact'] == now and before['command_outcome'] == 'accepted'
        updates = []
        c.async_add_listener(lambda: updates.append(c.state.copy()))
        for field, time_key, value in (('battery_percent', 'battery_report_time', 80),
                                       ('motor_report', 'motor_report_time', 1)):
            c._accept_observation(Observation('test', 'developer', field, value, stamp, stamp))
            assert updates[-1][field] == value
            assert updates[-1][time_key] == stamp
        c._accept_observation(Observation('test', 'developer', 'motor_report', 0, stamp, stamp))
        assert updates[-1]['motor_report'] is updates[-1]['motor_report_time'] is None
        c.clear_cloud_reports()
        assert updates[-1]['battery_percent'] == 50
        assert updates[-1]['battery_report_time'] is None
        assert all(all(update[k] == v for k, v in before.items()) for update in updates)
        await c.async_shutdown()
    with patch('custom_components.tuya_ble_lock.coordinator.datetime') as clock:
        asyncio.run(run())


@pytest.mark.parametrize('samples, visible', [([80], 80), ([70, 60], None)])
def test_ble_contact_when_cloud_masks_local_change(samples, visible):
    async def run():
        c, session, _ = monitor()
        session.authenticated = session.is_connected = True
        c._accept_observation(report(80, field='battery_percent', source='developer'))
        assert c.state['last_contact'] is None
        updates = []
        c.async_add_listener(lambda: updates.append(c.state.copy()))
        for index, value in enumerate(samples, 1):
            stamp = now + index * ttl
            clock.now.return_value = stamp
            frame = [{'id': 8, 'raw': bytes([value])}]
            c._process_dp_reports(frame)
            assert c.state['last_contact'] == stamp
            assert len(updates) == 2 * index - 1
            assert updates[-1]['last_contact'] == stamp
            assert updates[-1]['battery_percent'] == visible
            assert updates[-1]['battery_report_time'] == (now if visible is not None else None)
            clock.now.return_value = stamp + timedelta(seconds=1)
            c._process_dp_reports(frame)
            assert c.state['last_contact'] == stamp
            assert len(updates) == 2 * index
            assert updates[-1]['ble_battery_received'] == stamp + timedelta(seconds=1)
            assert updates[-1]['ble_battery_percent'] == value
        c.clear_cloud_reports()
        assert updates[-1]['battery_percent'] == samples[-1]
        assert updates[-1]['battery_report_time'] is None
        assert updates[-1]['last_contact'] == stamp
        await c.async_shutdown()
    with patch('custom_components.tuya_ble_lock.coordinator.datetime') as clock:
        asyncio.run(run())


def test_report_ordering():
    for key in ('battery_percent', 'motor_report'):
        evidence = Evidence('test')
        local = report(0, field=key)
        cloud = report(1, field=key, source='developer')
        assert evidence.accept(local)
        for observed in (None, now - ttl, now + ttl):
            assert not evidence.accept(report(1, observed, key, source='developer'))
        assert evidence.report(key) == local
        assert not evidence.accept(report(0, field=key, source='developer'))
        assert evidence.accept(cloud)
        assert evidence.report(key) is evidence.value(key, now) is None
        assert not evidence.accept(local)
        assert not evidence.accept(cloud)
        later = Observation('test', 'developer', key, 1, now + ttl, now + ttl)
        assert evidence.accept(later)
        assert not evidence.accept(later)
        assert evidence.report(key) == later
        evidence.clear_developer()
        assert evidence.report(key) == local

        undated = report(0, None, key)
        for pair in ((undated, cloud), (cloud, undated)):
            evidence = Evidence('test')
            assert all(evidence.accept(item) for item in pair)
            assert evidence.report(key) is None
            assert not evidence.accept(cloud)
            assert evidence.accept(later)
            assert evidence.report(key) == later
            evidence.clear_developer()
            assert evidence.report(key) == undated

        evidence = Evidence('test')
        assert evidence.accept(cloud)
        assert evidence.accept(local)
        assert evidence.report(key) is None
        assert not evidence.accept(report(1, field=key, source='developer'))
        assert evidence.report(key) is None
        evidence.clear_developer()
        assert evidence.report(key) == local

        evidence = Evidence('test')
        assert evidence.accept(undated)
        assert evidence.accept(report(1, now - ttl, key, source='developer'))
        assert not evidence.accept(report(0, now, key, source='developer'))
        assert evidence.report(key) is None
        assert evidence.accept(later)
        delayed = Observation('test', 'developer', key, 0, now, now + ttl * 2)
        assert not evidence.accept(delayed)
        assert evidence.report(key) == later


def test_ordered_ble_batch_keeps_last_valid_sample_per_field():
    async def run():
        c, session, _ = monitor()
        session.authenticated = session.is_connected = True
        callback = session.set_dp_report_callback.call_args.args[0]
        callback([
            {'id': 47, 'raw': b'\x00'}, {'id': 8, 'raw': b'\x32'},
            {'id': 47, 'raw': b'\x01'}, {'id': 8, 'raw': b'\x00'},
            {'id': 47, 'raw': b'\x02'}, {'id': 8, 'raw': b'\xff'},
        ])
        assert c.state['motor_report'] == 1
        assert c.state['battery_percent'] == 0
        assert c.evidence.locked(datetime.now(UTC)) is None
        await c.async_shutdown()
    asyncio.run(run())


@pytest.mark.parametrize('refresh', ['async_one_shot_status', '_async_update_data'])
def test_disable_drains_refresh_listener_and_deadline(refresh):
    async def run():
        c, session, _ = monitor()
        session.can_persist = session.authenticated = session.is_connected = True
        session.async_connect_single_attempt.return_value = True
        entered, release = asyncio.Event(), asyncio.Event()

        async def collect(**kwargs):
            entered.set()
            await release.wait()
            return []

        session._collect.side_effect = collect
        await c.async_set_persistent_connection(True)
        original = c._listener_task
        task = asyncio.create_task(getattr(c, refresh)())
        await asyncio.wait_for(entered.wait(), 1)
        disable = asyncio.create_task(c.async_set_persistent_connection(False))
        await asyncio.wait_for(asyncio.gather(c._keepalive_task, return_exceptions=True), 1)
        assert not c.persistent_connection and not disable.done()
        deadlines = []
        reset = c._reset_idle_timer

        def capture_deadline():
            reset()
            deadlines.append(c._idle_timer)

        with patch.object(c, '_reset_idle_timer', capture_deadline):
            release.set()
            await task
        deadline, = deadlines
        await asyncio.wait_for(disable, 1)
        assert original.done() and c._listener_task.done()
        assert deadline.cancelled() and c._idle_timer is None
        session.async_disconnect.assert_awaited_once()
        # Simulate an already queued expiry after a new connection starts.
        session.is_connected = True
        await c._idle_disconnect(deadline)
        session.async_disconnect.assert_awaited_once()
        await c.async_shutdown()
    asyncio.run(run())


def test_monitor_reconnect_backoff_and_unload():
    async def run():
        c, session, _ = monitor()
        session.can_persist = True
        delays = []
        ready = asyncio.Event()

        async def wait(delay):
            if delay != 2:
                delays.append(delay)
                if len(delays) < 4:
                    return
                ready.set()
            await asyncio.Future()

        async def connect():
            session.authenticated = session.is_connected = len(delays) == 3
            return session.is_connected

        session.async_connect = AsyncMock(side_effect=connect)
        with (patch('custom_components.tuya_ble_lock.coordinator.asyncio', wraps=asyncio) as aio,
              patch('custom_components.tuya_ble_lock.coordinator.random.uniform', side_effect=[10, 1, 1, 1])):
            aio.sleep = wait
            await c.async_set_persistent_connection(True)
            await asyncio.wait_for(ready.wait(), 1)
            assert delays == [10, 120, 240, 60]
            assert session.async_connect.await_count == 3 and not c._listener_task.done()
            session._collect.assert_not_called()
            await c.async_shutdown()
            assert c._listener_task.done() and c._keepalive_task.done()
            session.async_disconnect.assert_awaited_once()
    asyncio.run(run())


def test_ble_receipts_are_independent_and_repeat():
    async def run():
        c, session, _ = monitor()
        push = session.set_dp_report_callback.call_args.args[0]
        motor = {'id': 47, 'raw': b'\x00'}
        push([motor])
        c.accept_cloud_batch([report(1, field='motor_report', source='developer')])
        assert c.state['ble_motor_received'] is c.state['ble_motor_report'] is None
        session.authenticated = True
        with patch('custom_components.tuya_ble_lock.coordinator.datetime') as clock:
            clock.now.return_value = now
            push([motor, {'id': 8, 'raw': b'\x64'}])
            clock.now.return_value = now + ttl
            push([motor, {'id': 8, 'raw': b'\x65'}])
            clock.now.return_value = now + 2 * ttl
            push([{'id': 47, 'raw': b'\x02'}])
        session.authenticated = False
        c._publish_transport()
        c.clear_cloud_reports()
        assert c.state['ble_motor_received'] == now + ttl
        assert c.state['ble_motor_report'] == 0
        assert c.state['ble_battery_received'] == now
        assert c.state['ble_battery_percent'] == 100
        assert c.state['motor_report_time'] is c.state['mechanism'] is None
        await c.async_shutdown()
    asyncio.run(run())


def test_diagnostics_and_redaction(caplog):
    async def run():
        c, session, entry = monitor()
        entities = []
        await async_setup_entry(c.hass, entry, entities.extend)
        updates = []
        c.async_add_listener(lambda: updates.append({e.unique_id: e.native_value for e in entities}))
        await c.async_one_shot_status()
        assert updates[-1]['test_failure_stage'] == 'device info'
        assert updates[-1]['test_last_contact'] is None
        session.failure_stage = 'private-fixture'
        await c.async_one_shot_status()
        assert updates[-1]['test_failure_stage'] == 'other'
        dps = [{'id': 8, 'raw': b'\x32'}, {'id': 47, 'raw': b'\x01'}]
        c._process_dp_reports(dps)
        assert c.state['battery_percent'] is None
        async def authenticate():
            session.authenticated = session.is_connected = True
            session.failure_stage = None
            return True
        session.async_connect_single_attempt.side_effect = authenticate
        await c.async_one_shot_status()
        assert updates[-1]['test_ble_transport'] == 'authenticated'
        assert updates[-1]['test_last_contact'].tzinfo is UTC
        contact = updates[-1]['test_last_contact']
        await c.async_one_shot_status()
        assert updates[-1]['test_last_contact'] == contact
        c._process_dp_reports(dps)
        c._process_dp_reports([{'id': 8, 'raw': b'\xff'}, {'id': 47, 'raw': b'\x02'}])
        c.on_tuya_report({'target': 'test', 'mechanism': True, 'battery_percent': 80,
                          'status': 'private-fixture'})
        session.authenticated = session.is_connected = False
        session.failure_stage = 'disconnect'
        await c._listener_task
        assert updates[-1]['test_ble_transport'] == 'disconnected'
        assert updates[-1]['test_failure_stage'] == 'disconnect'
        assert updates[-1]['test_motor_report'] == 1
        assert updates[-1]['test_battery'] == 50
        for field in ('mechanism', 'handle', 'door', 'command_outcome'):
            assert updates[-1]['test_' + field] is None
        c.record_command_outcome('accepted')
        assert updates[-1]['test_command_outcome'] == 'accepted'
        assert updates[-1]['test_mechanism'] is None
        c.record_command_outcome('private-fixture')
        assert updates[-1]['test_command_outcome'] is None
        assert 'private-fixture' not in repr(updates) + caplog.text
        await c.async_shutdown()
        assert c._idle_timer.cancelled()
    asyncio.run(run())


def test_entry_unload_waits_for_connection_and_blocks_queued_operations():
    async def run():
        for startup_first in (True, False):
            c, session, entry = monitor()
            c.hass.config_entries = NS(async_unload_platforms=AsyncMock(return_value=True))
            entry.runtime_data.platforms = ['sensor']
            entered, release = asyncio.Event(), asyncio.Event()
            calls = []

            async def connect():
                calls.append('connect')
                entered.set()
                await release.wait()
                session.authenticated = session.is_connected = True
                return True

            async def disconnect():
                calls.append('disconnect')
                session.authenticated = session.is_connected = False

            session.async_connect_single_attempt = session.async_connect = connect
            session.async_disconnect = disconnect
            c._last_connect_failure = float('-inf')
            first = c.async_one_shot_status if startup_first else c._async_update_data
            active = asyncio.create_task(first())
            await asyncio.wait_for(entered.wait(), 1)
            startup = asyncio.create_task(c.async_one_shot_status())
            poll = asyncio.create_task(c._async_update_data())
            unload = asyncio.create_task(async_unload_entry(c.hass, entry))
            await asyncio.sleep(0)
            assert c._stopping
            assert calls == ['connect']
            release.set()
            await asyncio.wait_for(asyncio.gather(active, startup, poll, unload), 1)
            assert unload.result() is True
            await c.async_one_shot_status()
            await c._async_update_data()
            await c.async_shutdown()  # HA also invokes the registered cleanup hook
            assert calls == ['connect', 'disconnect']
            assert not session.is_connected
            session._collect.assert_not_awaited()
            assert c._listener_task is c._idle_timer is None
    asyncio.run(run())


def test_expiry_notification_and_unload():
    async def run():
        c, _, _ = monitor()
        c.evidence = Evidence('test', timedelta(milliseconds=50))
        changes = asyncio.Queue()
        c.async_add_listener(lambda: changes.put_nowait(c.state['mechanism']))
        def observe():
            stamp = datetime.now(UTC)
            c._accept_observation(Observation('test', 'ble', 'mechanism', True, stamp, stamp))
        observe()
        assert changes.get_nowait() is True
        assert await asyncio.wait_for(changes.get(), 1) is None
        observe()
        timer = c._expiry_timer
        await c.async_shutdown()
        assert timer.cancelled()
    asyncio.run(run())
