"""Offline evidence and HA diagnostic tests."""

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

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
    entry = NS(async_on_unload=Mock(), pref_disable_polling=True)
    session = NS(authenticated=False, is_connected=False, failure_stage='device info',
                 set_dp_report_callback=Mock(), async_connect_single_attempt=AsyncMock(return_value=False),
                 _collect=AsyncMock(return_value=[]), _dispatch_dp_reports=Mock())
    coordinator = TuyaBLELockCoordinator(hass, entry, 'test', 'fixture', {}, None,
                                         session, _load_profile_sync('0w6ulw3t'))
    entry.runtime_data = NS(coordinators={'test': coordinator})
    return coordinator, session, entry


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
        session.authenticated = session.is_connected = True
        session.failure_stage = None
        session.async_connect_single_attempt.return_value = True
        await c.async_one_shot_status()
        assert updates[-1]['test_ble_transport'] == 'authenticated'
        assert updates[-1]['test_last_contact'].tzinfo is UTC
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
