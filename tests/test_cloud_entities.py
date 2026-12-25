"""Selected-device diagnostics through real HA platforms."""

import asyncio
from unittest.mock import AsyncMock, patch

from homeassistant.helpers import entity_registry as er

from test_cloud_monitor import setup
from test_upgrade import MAC, hub, original_ids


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
            assert state('cloud_method').state == 'unlock_card'
            assert state('cloud_alarm_time').state == 'unknown'
            for key in ('battery_report_time', 'motor_report_time', 'cloud_last_sync',
                        'cloud_method_time'):
                assert state(key).attributes['device_class'] == 'timestamp'
                assert state(key).state.startswith('2025-01-01') or state(key).state.startswith('2025-01-02')
            activity = state('cloud_activity')
            assert activity.state == '1' and 'private-record' not in str(activity.as_dict())
            assert 'rows' in activity.state_info['unrecorded_attributes']
            s.state['cloud_activity'] *= 25
            coordinator.async_update_listeners()
            assert state('cloud_activity').state == '20'
            assert len(state('cloud_activity').attributes['rows']) == 20
            s.state['cloud_activity'] = []
            coordinator.async_update_listeners()
            assert state('cloud_activity').state == '0'
    asyncio.run(run())
