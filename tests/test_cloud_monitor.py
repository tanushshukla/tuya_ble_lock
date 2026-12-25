"""Offline scheduling and withdrawal tests with disposable HA entries."""

import asyncio
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.config_entries import ConfigEntryChange, SIGNAL_CONFIG_ENTRY_CHANGED
from homeassistant.const import EVENT_HOMEASSISTANT_STOP
from homeassistant.helpers.dispatcher import async_dispatcher_send

from custom_components.tuya_ble_lock.cloud_api import CloudError
from custom_components.tuya_ble_lock.device_store import DeviceStore
from test_upgrade import BETA, MAC, installation


class Clock:
    now = datetime(2025, 1, 2, tzinfo=UTC)
    elapsed = 0

    def __init__(self):
        self.timers = {}

    def later(self, seconds, callback):
        self.timers[callback] = self.elapsed + seconds
        return NS(cancel=lambda: self.timers.pop(callback, None))

    @property
    def delays(self):
        return sorted(t - self.elapsed for t in self.timers.values())

    async def advance(self, seconds):
        self.elapsed += seconds
        self.now += timedelta(seconds=seconds)
        for fn, deadline in list(self.timers.items()):
            if deadline <= self.elapsed:
                del self.timers[fn]
                fn()
        await asyncio.sleep(0)
        await asyncio.sleep(0)


class Transport:
    cursor = None
    more = False
    duplicate = False
    pause = None
    hold_cancel = False

    def __init__(self, clock, details):
        self.clock, self.details = clock, details
        self.calls, self.errors = [], {}
        self.entered, self.release = asyncio.Event(), asyncio.Event()

    async def request(self, name, device, *args):
        self.calls.append((name, device, *args))
        if self.pause == name:
            self.entered.set()
            try:
                await self.release.wait()
            except asyncio.CancelledError:
                if self.hold_cancel:
                    await self.release.wait()
        if error := self.errors.get((name, device)):
            raise error

    async def detail(self, device):
        await self.request('detail', device)
        return self.details[device].copy()

    async def shadow(self, device):
        await self.request('shadow', device)
        ms = int(self.clock.now.timestamp() * 1000)
        battery = dict(dp_id=8, code='residual_electricity', time=ms, value=82)
        motor = dict(dp_id=47, code='lock_motor_state', time=ms, value=False)
        return dict(properties=[battery, battery if self.duplicate else motor])

    async def history(self, device, start, end, cursor):
        await self.request('second' if cursor else 'history', device, start, end, cursor)
        return dict(device_id=device, has_more=self.more, last_row_key=self.cursor,
                    logs=[dict(code='unlock_card' if device == 'offline' else 'alarm_lock',
                               event_time=start + 60000, value='private-record')])


@asynccontextmanager
async def setup(path, intervals=(15,), loading=False):
    from custom_components.tuya_ble_lock import cloud_monitor as cm

    records, bindings, details = {}, {}, {}
    for i, minutes in enumerate(intervals):
        device = f'offline{i}' if i else 'offline'
        mac = f'02:00:00:00:00:{6+i:02X}'
        records[mac] = dict(BETA, uuid=f'synthetic-uuid{6+i:02}',
                            virtual_id=device.encode().ljust(22, b'\0').hex())
        details[device] = dict(id=device, category='jtmspro', uid='private-user',
                               uuid=records[mac]['uuid'], product_id='0w6ulw3t',
                               local_key='sample-key-12345')
        bindings[mac] = dict(entry_id='account', device_id=device, uid='private-user')
        if minutes != 15:
            bindings[mac]['minutes'] = minutes
    manager = NS(device_map={k: NS(**v) for k, v in details.items()})
    account = NS(entry_id='account', domain='tuya', runtime_data=NS(manager=manager),
                 state='setup_in_progress' if loading else 'loaded')
    clock = Clock()
    api = Transport(clock, details)
    async def load_locks(store):
        store._data = {'devices': records}

    async with installation(path) as (hass, entry, _, _):
        assert not entry.runtime_data.cloud_monitors
        entries = hass.config_entries.async_entries
        forward = hass.config_entries.async_forward_entry_setups

        async def check_forward(hub, platforms):
            assert set(hub.runtime_data.cloud_monitors) == set(hub.data['cloud_monitor']['bindings'])
            assert not client.return_value.calls and not clock.timers
            await forward(hub, platforms)

        config = dict(client_id='private-client', secret='private-secret', bindings=bindings)
        hass.config_entries.async_update_entry(entry, data={'cloud_monitor': config})
        with (patch.object(cm, 'CloudAPI', return_value=api) as client,
              patch.object(DeviceStore, 'async_load', load_locks),
              patch.object(cm, 'async_get_clientsession', return_value=object()),
              patch.object(cm, 'utcnow', lambda: clock.now),
              patch.object(cm, 'monotonic', lambda: clock.elapsed),
              patch.object(cm, 'call_later', clock.later),
              patch.object(hass.config_entries, 'async_entries',
                           lambda domain=None, **kw: [account] if domain == 'tuya' else entries(domain, **kw)),
              patch.object(hass.config_entries, 'async_forward_entry_setups', check_forward)):
            assert await hass.config_entries.async_reload(entry.entry_id)
            assert client.call_count == 1
            data = entry.runtime_data
            yield NS(clock=clock, api=api, monitors=list(data.cloud_monitors.values()),
                     state=data.coordinators[MAC].state, data=data, hass=hass, entry=entry,
                     account=account, bindings=bindings, client=client)
        hass.config_entries.async_update_entry(entry, data={})
        assert await hass.config_entries.async_reload(entry.entry_id)
    assert not clock.timers


def test_retained_conflict_does_not_extend_backoff(tmp_path):
    async def run():
        async with setup(tmp_path) as s:
            clock, state = s.clock, s.state
            await clock.advance(0)
            sync = state['cloud_last_sync']
            stamp = int(sync.timestamp() * 1000)
            # A malformed boolean triggers backoff. Subsequent valid pages retain
            # or replay the same conflict without introducing a transport error.
            pages = iter([('true', 'false', False), (), ('true',), ('false', 'true'), ()])

            async def history(device, start, end, cursor):
                await s.api.request('history', device, start, end, cursor)
                return dict(device_id=device, has_more=False, logs=[
                    dict(code='lock_motor_state', event_time=stamp, value=v) for v in next(pages)])

            s.api.history = history
            interval = 900
            for cycle, delay in enumerate((1800, 900, 900, 900, 900), start=2):
                await clock.advance(interval)
                interval = delay
                assert len(s.api.calls) == cycle * 3
                assert state['cloud_coverage'] == state['cloud_status'] == 'partial'
                assert state['cloud_last_sync'] == sync
                assert s.monitors[0].private_reports()['motors'] == '—'
                assert clock.delays == [delay, 86400 - clock.elapsed]
    asyncio.run(run())


def test_motor_only_history_outage(tmp_path):
    from homeassistant.helpers import entity_registry as er
    from custom_components.tuya_ble_lock import DOMAIN, sensor

    async def run():
        async with setup(tmp_path, (0, 0)) as s:
            await check_outage(s)

    async def check_outage(s):
        with (patch.object(sensor, 'utcnow', lambda: s.clock.now),
              patch.object(sensor, 'call_later', s.clock.later)):
            def value(key):
                entity = er.async_get(s.hass).async_get_entity_id('sensor', DOMAIN, f'{MAC}_{key}')
                return s.hass.states.get(entity).state

            first, sibling = s.monitors
            async def history(device, start, end, cursor):
                return dict(device_id=device, has_more=not cursor, last_row_key='next', logs=[
                    dict(code='lock_motor_state', event_time=start+60000, value='false' if cursor else 'true'),
                    dict(code='lock_motor_state', event_time=start+62000, value='true')])
            s.api.history = history
            await first.async_refresh()
            assert s.state['cloud_coverage'] == 'partial' and not s.state['cloud_activity']
            assert s.state['motor_report'] == 0 and s.state['mechanism'] is None
            assert sibling.private_reports()['motors'] == '—'
            assert first.private_reports()['locked'] == '—'
            assert first.private_reports()['motors'].count('unlocked') == 1
            s.api.errors['detail', 'offline'] = CloudError('network')
            await first.async_refresh()
            assert s.state['cloud_coverage'] == 'unavailable'
            await s.clock.advance(60)
            assert first.report_lifetime(s.clock.now) == 2
            await s.clock.advance(2)
            assert first.private_reports()['motors'] == '—'
            await s.clock.advance(899 - s.clock.elapsed)
            assert value('last_reported_lock_state') == 'locked'
            assert value('motor_report_recency') == 'recent'
            await s.clock.advance(1)
            assert value('last_reported_lock_state') == 'locked'
            assert value('motor_report_recency') == 'older'
            assert value('cloud_coverage') == 'unavailable'
            assert not s.clock.timers and len(s.api.calls) == 3
    asyncio.run(run())


@pytest.mark.parametrize('minutes', [0, 15])
def test_cycle(tmp_path, minutes, caplog):
    async def run():
        async with setup(tmp_path, (minutes,)) as s:
            api, clock, state = s.api, s.clock, s.state
            refresh = s.monitors[0].async_refresh
            await clock.advance(0)
            if minutes:
                assert len(api.calls) == 3 and clock.delays == [60, 900]
            else:
                assert not api.calls and not clock.timers
                await asyncio.gather(refresh(), refresh())
                assert len(api.calls) == 3 and clock.delays == [60]
            sync = state['cloud_last_sync']
            assert sync == clock.now and state['cloud_coverage'] == 'complete'
            assert state['battery_percent'] == 82 and state['motor_report'] == 0
            assert 'unlock_card' in s.monitors[0].private_reports()['latest'] and not state['last_contact']
            assert 'private' not in repr(state) + caplog.text
            await clock.advance(1)
            api.more = True
            await refresh()
            assert state['cloud_coverage'] == 'partial' and len(api.calls) == 6
            api.cursor = 'private-cursor'
            await refresh()
            assert state['cloud_coverage'] == 'partial' and len(api.calls) == 10
            if minutes:
                # A second page needs no cursor: no third request is allowed.
                assert clock.delays[-1] == 900
            assert api.calls[-1][2:4] == api.calls[-2][2:4]
            assert api.calls[-1][3] - api.calls[-1][2] == 86400000
            api.more, api.duplicate = False, True
            await refresh()
            assert state['cloud_coverage'] == 'complete' and state['cloud_last_sync'] == sync
            api.errors['shadow', 'offline'] = CloudError('timeout')
            await refresh()
            assert state['cloud_coverage'] == 'complete' and state['cloud_last_sync'] == sync
            api.errors = {('history', 'offline'): CloudError('network')}
            await clock.advance(1)
            await refresh()
            assert state['cloud_coverage'] == 'unavailable' and state['cloud_activity']
            assert state['battery_report_time'] == clock.now and state['cloud_last_sync'] == sync
    asyncio.run(run())


@pytest.mark.parametrize('kind', ['permission', 'plan'])
def test_outage(tmp_path, kind):
    async def run():
        async with setup(tmp_path) as s:
            refresh = s.monitors[0].async_refresh
            await s.clock.advance(0)
            s.api.errors['detail', 'offline'] = CloudError('network')
            for delay in (1800, 3600, 3600):
                await refresh()
                assert s.clock.delays == [60, delay]
            s.api.errors['detail', 'offline'] = CloudError('rate_limit', 7200)
            await refresh()
            assert s.clock.delays == [60, 7200]
            s.api.errors['detail', 'offline'] = CloudError(kind)
            await s.clock.advance(7200)
            assert not s.clock.delays and s.state['cloud_status'] == kind
            s.api.errors.clear()
            await refresh()
            assert s.clock.delays == [60, 900]
            s.api.errors['detail', 'offline'] = CloudError(kind)
            await refresh()
            assert s.clock.delays == [60] and s.state['cloud_activity']
            await s.clock.advance(60)
            assert not s.clock.delays and not s.state['cloud_activity']
            assert s.monitors[0].private_reports()['latest'] == '—'
    asyncio.run(run())


@pytest.mark.parametrize('stage', ['detail', 'shadow', 'history', 'second'])
@pytest.mark.parametrize('loss', ['account', 'disable', 'close', 'cancel'])
def test_late_result(tmp_path, stage, loss):
    async def run():
        async with setup(tmp_path) as s:
            await s.clock.advance(0)
            m = s.monitors[0]
            s.api.pause, s.api.more, s.api.cursor = stage, True, 'private-cursor'
            task = asyncio.create_task(m.async_refresh())
            await asyncio.wait_for(s.api.entered.wait(), 2)
            if loss == 'account':
                s.account.runtime_data.manager.device_map['offline'].local_key = 'sample-key-12346'
            elif loss == 'disable':
                s.bindings.clear()
            elif loss == 'cancel':
                m._task.cancel()
            else:
                await m.async_close()
            s.api.release.set()
            await task
            assert s.api.calls[-1][0] == stage
            assert not s.clock.timers and not s.state['cloud_activity']
            assert s.state['battery_percent'] is s.state['cloud_last_sync'] is None
            await m.async_close()
            assert m._task is m._api is None
    asyncio.run(run())


def test_user_change_and_shutdown(tmp_path):
    async def run():
        async with setup(tmp_path, (15, 0)) as s:
            await s.clock.advance(0)
            first, second = s.monitors
            await second.async_refresh()
            other = list(s.data.coordinators.values())[1].state
            s.api.details['offline']['uid'] = 'replacement'
            await first.async_refresh()
            assert s.state['cloud_status'] == 'identity' and not s.state['cloud_activity']
            assert s.state['battery_percent'] is None and other['battery_percent'] == 82
            s.api.details['offline']['uid'] = 'private-user'
            await first.async_refresh()
            assert s.state['battery_percent'] is None
            s.hass.bus.async_fire(EVENT_HOMEASSISTANT_STOP)
            await s.hass.async_block_till_done()
            assert not s.clock.timers and other['battery_percent'] is None
            assert second._api is second._task is None
    asyncio.run(run())


def test_five_locks(tmp_path):
    async def run():
        async with setup(tmp_path, (15, 5, 30, 60, 0), loading=True) as s:
            await s.clock.advance(0)
            assert not s.api.calls
            s.account.state = 'loaded'
            async_dispatcher_send(s.hass, SIGNAL_CONFIG_ENTRY_CHANGED, ConfigEntryChange.UPDATED, s.account)
            await s.hass.async_block_till_done()
            await s.clock.advance(0)
            assert len(s.api.calls) == 3
            for _ in range(3):
                await s.clock.advance(min(s.clock.delays))
            assert len(s.api.calls) == 12
            assert s.clock.delays == [54, 56, 58, 60, 296, 894, 1798, 3600]
            states = [c.state for c in s.data.coordinators.values()]
            first, second = (m.private_reports() for m in s.monitors[:2])
            assert 'unlock_card' in first['latest'] and first['alert'] == '—'
            assert second['alert'] != '—' and second['latest'] == '—'
            s.api.errors['detail', 'offline'] = CloudError('permission')
            await s.monitors[0].async_refresh()
            assert states[0]['cloud_status'] == 'permission' and states[1]['cloud_status'] == 'ok'
            s.api.errors['shadow', 'offline1'] = CloudError('rate_limit', 7200)
            await s.monitors[1].async_refresh()
            count = len(s.api.calls)
            await s.monitors[4].async_refresh()
            await s.clock.advance(4000)
            assert len(s.api.calls) == count and states[4]['cloud_last_sync'] is None
            s.account.state = 'unload_in_progress'
            async_dispatcher_send(s.hass, SIGNAL_CONFIG_ENTRY_CHANGED, ConfigEntryChange.UPDATED, s.account)
            await s.hass.async_block_till_done()
            assert all(not state['cloud_activity'] and state['battery_percent'] is None for state in states)
            assert not s.clock.timers
    asyncio.run(run())


def test_failure_after_close(tmp_path, caplog):
    async def run():
        async with setup(tmp_path, (0,)) as s:
            m = s.monitors[0]
            s.api.pause = 'shadow'
            s.api.errors['shadow', 'offline'] = RuntimeError('private-error')
            refresh = asyncio.create_task(m.async_refresh())
            await asyncio.wait_for(s.api.entered.wait(), 2)
            worker = m._task
            await m.async_close()
            await refresh
            assert worker.cancelled() or worker.exception() is None
            assert not s.clock.delays and 'private-error' not in caplog.text
    asyncio.run(run())


async def account_state(s, state, change=ConfigEntryChange.UPDATED):
    s.account.state = state
    async_dispatcher_send(s.hass, SIGNAL_CONFIG_ENTRY_CHANGED, change, s.account)
    await s.hass.async_block_till_done()


def test_account_reload(tmp_path):
    async def run():
        async with setup(tmp_path, (15, 0, 5)) as s:
            automatic, manual, suspended = s.monitors
            await s.clock.advance(0)
            await manual.async_refresh()
            s.api.errors['detail', 'offline2'] = CloudError('permission')
            await suspended.async_refresh()
            s.api.errors.clear()
            s.api.pause, s.api.hold_cancel = 'history', True
            refresh = asyncio.create_task(automatic.async_refresh())
            await asyncio.wait_for(s.api.entered.wait(), 2)
            calls = len(s.api.calls)
            await account_state(s, 'unload_in_progress')
            await account_state(s, 'not_loaded')
            assert not s.clock.timers and not s.state['cloud_activity']
            await manual.async_refresh()
            await account_state(s, 'setup_in_progress')
            await account_state(s, 'loaded')
            s.api.release.set()
            await refresh
            assert len(s.api.calls) == calls and s.state['battery_percent'] is None
            assert s.clock.delays == [0]
            await s.clock.advance(0)
            assert s.state['cloud_status'] == 'ok' and s.state['cloud_activity']
            assert [c[:2] for c in s.api.calls[calls:]] == [
                ('detail', 'offline'), ('shadow', 'offline'), ('history', 'offline')]
            assert s.clock.delays == [60, 900]
            await manual.async_refresh()
            await suspended.async_refresh()
            assert s.clock.delays == [60, 60, 60, 300, 900]
    asyncio.run(run())


@pytest.mark.parametrize('change', ['identity', 'removed'])
def test_reload_revocation(tmp_path, change):
    async def run():
        async with setup(tmp_path) as s:
            await s.clock.advance(0)
            await account_state(s, 'unload_in_progress')
            if change == 'identity':
                s.account.runtime_data.manager.device_map['offline'].local_key = 'sample-key-12346'
                s.api.details['offline']['local_key'] = 'sample-key-12346'
            else:
                await account_state(s, 'not_loaded', ConfigEntryChange.REMOVED)
            await account_state(s, 'loaded')
            await s.monitors[0].async_refresh()
            assert not s.clock.timers and s.state['cloud_status'] == 'identity'
            assert len(s.api.calls) == 3
    asyncio.run(run())


@pytest.mark.parametrize('kind', ['permission', 'plan'])
def test_suspension_reload(tmp_path, kind):
    async def run():
        async with setup(tmp_path, (15, 15)) as s:
            s.api.errors['detail', 'offline'] = CloudError(kind)
            await s.monitors[0].async_refresh()
            api = s.client.return_value = Transport(s.clock, s.api.details)
            assert await s.hass.config_entries.async_reload(s.entry.entry_id)
            await s.clock.advance(3)
            assert [c[1] for c in api.calls] == ['offline1'] * 3
            data = s.entry.runtime_data
            assert data.coordinators[MAC].state['cloud_status'] == kind
            await data.cloud_monitors[MAC].async_refresh()
            assert data.coordinators[MAC].state['cloud_status'] == 'ok'
            assert 'suspended' not in s.entry.data['cloud_monitor']['bindings'][MAC]
    asyncio.run(run())


def test_shadow_denial_stops_before_history(tmp_path):
    async def run():
        async with setup(tmp_path) as s:
            s.api.errors['shadow', 'offline'] = CloudError('plan')
            await s.monitors[0].async_refresh()
            assert [c[0] for c in s.api.calls] == ['detail', 'shadow']
            assert s.entry.data['cloud_monitor']['bindings'][MAC]['suspended'] == 'plan'
    asyncio.run(run())


def test_registry_removal_without_activity(tmp_path):
    from homeassistant.helpers.device_registry import EVENT_DEVICE_REGISTRY_UPDATED

    async def run():
        async with setup(tmp_path, (0, 0)) as s:
            async def empty(device, *args):
                return dict(device_id=device, has_more=False, logs=[])
            s.api.history = empty
            for monitor in s.monitors:
                await monitor.async_refresh()
            assert not s.clock.timers and s.state['battery_percent'] == 82
            del s.account.runtime_data.manager.device_map['offline']
            s.hass.bus.async_fire(EVENT_DEVICE_REGISTRY_UPDATED, {
                'action': 'remove', 'device_id': 'registry-id',
                'device': {'identifiers': {('tuya', 'offline')}}})
            await s.hass.async_block_till_done()
            assert s.state['battery_percent'] is None and s.state['cloud_status'] == 'identity'
            assert list(s.data.coordinators.values())[1].state['battery_percent'] == 82
            assert len(s.api.calls) == 4
    asyncio.run(run())


def test_shadow_batch_conflict(tmp_path):
    async def run():
        async with setup(tmp_path, (0,)) as s:
            await s.monitors[0].async_refresh()
            sync = s.state['cloud_last_sync']
            await s.clock.advance(1)
            shadow = await s.api.shadow('offline')
            battery = shadow['properties'][0]
            battery['value'] = 44
            shadow['properties'].append(dict(battery, value=45))
            s.api.shadow = AsyncMock(return_value=shadow)
            seen = []
            remove = s.data.coordinators[MAC].async_add_listener(lambda: seen.append(s.state['battery_percent']))
            await s.monitors[0].async_refresh()
            remove()
            assert seen == [None] and s.state['cloud_status'] == 'partial'
            assert s.state['cloud_last_sync'] == sync and s.state['motor_report'] == 0
    asyncio.run(run())


def test_project_reload(tmp_path):
    async def run():
        async with setup(tmp_path, (15, 0)) as s:
            s.api.errors['detail', 'offline'] = CloudError('rate_limit', 7200)
            await s.clock.advance(0)
            await s.clock.advance(300)
            config = s.entry.data['cloud_monitor']
            bindings = {mac: dict(row, minutes=5) for mac, row in s.bindings.items() if mac != MAC}
            s.hass.config_entries.async_update_entry(s.entry, data={
                'cloud_monitor': dict(config, bindings=bindings, secret='rotated-secret')})
            api = s.client.return_value = Transport(s.clock, s.api.details)
            assert await s.hass.config_entries.async_reload(s.entry.entry_id)
            await s.clock.advance(0)
            await next(iter(s.entry.runtime_data.cloud_monitors.values())).async_refresh()
            await s.clock.advance(6899)
            assert not api.calls
            await s.clock.advance(1)
            assert len(api.calls) == 3
    asyncio.run(run())


def test_late_project_limit(tmp_path):
    async def run():
        async with setup(tmp_path, (0, 0)) as s:
            s.api.pause = 'shadow'
            s.api.errors['shadow', 'offline'] = CloudError('rate_limit', 7200)
            first, second = s.monitors
            refresh = asyncio.create_task(first.async_refresh())
            await asyncio.wait_for(s.api.entered.wait(), 2)
            await first.async_close()
            await refresh
            s.api.pause = None
            await second.async_refresh()
            assert len(s.api.calls) == 2 and not s.state['cloud_activity']
            await s.clock.advance(7200)
            await second.async_refresh()
            assert len(s.api.calls) == 5
    asyncio.run(run())


def test_successful_cap(tmp_path):
    async def run():
        async with setup(tmp_path) as s:
            await s.clock.advance(0)
            sync = s.state['cloud_last_sync']
            original = s.api.history

            async def page(device, start, end, cursor):
                result = await original(device, start, end, cursor)
                return dict(result, has_more=True, last_row_key='next' if cursor else 'first')

            s.api.history = page
            for _ in range(2):
                await s.clock.advance(900)
                assert s.state['cloud_coverage'] == 'partial' and s.state['cloud_last_sync'] == sync
                assert s.clock.delays == [60, 900]
            s.api.errors['second', 'offline'] = CloudError('timeout')
            await s.clock.advance(900)
            assert s.clock.delays == [60, 1800]
            s.api.errors.clear()
            await s.clock.advance(1800)
            assert s.clock.delays == [60, 900]
    asyncio.run(run())


def test_failed_forward(tmp_path):
    async def run():
        async with setup(tmp_path) as s:
            captured = []

            async def fail(entry, platforms):
                captured.extend(entry.runtime_data.cloud_monitors.values())
                raise RuntimeError('synthetic platform failure')

            with patch.object(s.hass.config_entries, 'async_forward_entry_setups', AsyncMock(side_effect=fail)):
                assert not await s.hass.config_entries.async_reload(s.entry.entry_id)
            assert len(captured) == 1 and captured[0]._api is captured[0]._task is None
            assert not s.clock.timers and not s.api.calls
    asyncio.run(run())
