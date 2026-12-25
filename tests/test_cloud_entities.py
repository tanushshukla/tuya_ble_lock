"""Selected-device diagnostics through real HA platforms."""

import asyncio
import json
import logging
from pathlib import Path
from unittest.mock import AsyncMock, patch

from homeassistant.helpers import entity_registry as er

from test_cloud_monitor import setup
from test_upgrade import MAC, hub, original_ids


def test_report_recency(tmp_path):
    from custom_components.tuya_ble_lock import sensor
    from custom_components.tuya_ble_lock.observations import Observation

    async def run():
        async with setup(tmp_path, (0, 0)) as s:
            registry = er.async_get(s.hass)
            keys = ('last_reported_lock_state', 'motor_report_recency')
            def values(mac=MAC):
                return tuple(s.hass.states.get(registry.async_get_entity_id(
                    'sensor', hub.DOMAIN, f'{mac}_{key}')).state for key in keys)
            assert values() == ('unknown', 'unknown')
            c = s.data.coordinators[MAC]
            with (patch.object(sensor, 'utcnow', lambda: s.clock.now),
                  patch.object(sensor, 'call_later', s.clock.later)):
                c._accept_observation(Observation(MAC, 'ble', 'motor_report', 1, None, s.clock.now))
                assert values() == ('unknown', 'unknown')
                await s.clock.advance(1)
                await s.monitors[0].async_refresh()
                assert values() == ('locked', 'recent')
                assert values(list(s.data.coordinators)[1]) == ('unknown', 'unknown')
                await s.clock.advance(899)
                assert values() == ('locked', 'recent')
                await s.clock.advance(1)
                assert values() == ('locked', 'older') and len(s.api.calls) == 3
                for value, expected in [(1, ('unlocked', 'recent')), (0, ('unknown', 'unknown'))]:
                    c._accept_observation(Observation(MAC, 'ble', 'motor_report', value, s.clock.now, s.clock.now))
                    assert values() == expected
                assert not s.clock.timers
                await s.clock.advance(1)
                await s.monitors[0].async_refresh()
                assert 900 in s.clock.delays
        assert not s.clock.timers
    asyncio.run(run())


def test_report_labels():
    en = json.loads(Path(hub.__file__).with_name('translations').joinpath('en.json').read_text())
    sensors = en['entity']['sensor']
    assert sensors['last_reported_lock_state']['name'] == 'Last reported lock state'
    assert set(sensors['motor_report_recency']['state']) == {'recent', 'older'}
    description = en['options']['step']['reports']['description']
    assert all('{' + key + '}' in description for key in ('locked', 'unlocked', 'motors'))


def test_cloud_entities(tmp_path):
    async def run():
        async with setup(tmp_path, (0,)) as s:
            registry = er.async_get(s.hass)
            device = registry.async_get(original_ids(s.hass)['battery']).device_id

            def state(key, domain='sensor'):
                entity = registry.async_get_entity_id(domain, hub.DOMAIN, f'{MAC}_{key}')
                row = registry.async_get(entity)
                assert row.device_id == device and row.entity_category == 'diagnostic'
                return s.hass.states.get(entity)

            assert state('cloud_activity').state == 'unknown'
            assert state('cloud_coverage').state == 'unavailable'
            button = state('cloud_refresh', 'button')
            coordinator = s.data.coordinators[MAC]
            with (patch.object(coordinator, 'async_request_refresh', AsyncMock()) as ble,
                  patch.object(type(s.hass.bus), 'async_fire', wraps=s.hass.bus.async_fire) as fire):
                await s.hass.services.async_call('button', 'press',
                    {'entity_id': button.entity_id}, blocking=True)
                ble.assert_not_called()
                assert not any(str(c.args[0]).startswith(('tuya', 'unlock', 'alarm'))
                               for c in fire.call_args_list)
            assert len(s.api.calls) == 3
            assert state('cloud_status').state == 'ok'
            for key in ('battery_report_time', 'motor_report_time', 'cloud_last_sync'):
                assert state(key).attributes['device_class'] == 'timestamp'
                assert state(key).state.startswith('2025-01-01') or state(key).state.startswith('2025-01-02')
            activity = state('cloud_activity')
            assert activity.state == '1' and 'private-record' not in str(activity.as_dict())
            assert 'rows' not in activity.attributes
            await s.clock.advance(60)
            assert state('cloud_activity').state == '0'
    asyncio.run(run())


def test_private_history_never_enters_core_events(tmp_path, caplog):
    from test_cloud_options import options, confirm, prepare, PROJECT

    async def run():
        caplog.set_level(logging.DEBUG, 'homeassistant.core')
        async with options(tmp_path) as s:
            await confirm(s, await prepare(s, minutes=0, project=PROJECT))
            events = []
            remove = s.hass.bus.async_listen('state_changed', lambda e: events.append(str(e)))
            async def history(device, start, end, cursor):
                return dict(device_id=device, has_more=False, logs=[
                    dict(code='unlock_card' if i == 0 else 'alarm_lock',
                         event_time=start + 61234 + i, value='private-record') for i in range(23)] + [
                    dict(code='lock_motor_state', value='true' if i == 0 else 'false',
                         event_time=start + 71123 + i*1000) for i in range(22)])
            s.api.history = history
            await s.entry.runtime_data.cloud_monitors[MAC].async_refresh()
            await s.hass.async_block_till_done()
            remove()
            assert events and 'state_changed' in caplog.text
            state = s.entry.runtime_data.coordinators[MAC].state
            assert state['cloud_activity'] == 20 and 'unlock_card' not in str(state)
            activity = er.async_get(s.hass).async_get_entity_id('sensor', hub.DOMAIN, f'{MAC}_cloud_activity')
            assert s.hass.states.get(activity).state == '20'
            flow = s.ce.options
            fid = (await flow.async_init(s.entry.entry_id))['flow_id']
            form = await flow.async_configure(fid, {'mac': MAC})
            assert 'unlock_card' not in str(form)
            view = await flow.async_configure(fid, {'enabled': True, 'show_reports': True})
            assert view['step_id'] == 'reports'
            text = view['description_placeholders']
            assert text['motors'].count('locked') == 20 and 'unlocked' not in text['motors']
            assert '00:01:11.123' in text['unlocked'] and '00:01:32.123' in text['locked']
            assert text['locked'] in text['motors'].splitlines()[0]
            assert text['reports'].count('alarm_lock') == 20 and 'unlock_card' not in text['reports']
            assert 'unlock_card' in text['latest'] and '00:01:01.234' in text['latest']
            assert '00:01:01.256' in text['alert'] and 'private-' not in str(view)
            assert 'unlock_card' not in str(flow.async_progress())
            await flow.async_configure(fid, {})
            registry = er.async_get(s.hass)
            identifiers = [(r.unique_id, r.entity_id, r.translation_key) for r in
                           er.async_entries_for_config_entry(registry, s.entry.entry_id)]
            for private in ('unlock_card', 'alarm_lock', '00:01:01.234', '00:01:01.256',
                            '00:01:11.123', '00:01:32.123', 'cloud_method', 'cloud_alarm_time', 'private-record', 'private-client',
                            'private-secret', 'private-user', 'sample-key-12345'):
                assert private not in str(events) + caplog.text + str(identifiers)
            assert not s.reload.called
    asyncio.run(run())
