"""Exercise the installed OptionsFlowManager with synthetic registrations."""

import asyncio
from contextlib import asynccontextmanager
from copy import deepcopy
from types import SimpleNamespace as NS
from unittest.mock import patch

import pytest
from homeassistant.helpers import entity_registry as er

from custom_components.tuya_ble_lock import cloud_monitor as cm
from test_cloud_monitor import Clock, Transport
from test_upgrade import MAC, BETA, hub, installation

PROJECT = dict(client_id='private-client', secret='private-secret')


@asynccontextmanager
async def options(path, *, sibling_product='0w6ulw3t'):
    records, details = {}, {}
    for i in range(5):
        mac = f'02:00:00:00:00:{6+i:02X}'
        device = f'offline{i}' if i else 'offline'
        records[mac] = dict(BETA, uuid=f'synthetic-uuid{6+i:02}',
                            virtual_id=device.encode().ljust(22, b'\0').hex())
        details[device] = dict(id=device, category='jtmspro', uid='private-user',
                               uuid=records[mac]['uuid'], product_id='0w6ulw3t',
                               local_key='sample-key-12345')
    if sibling_product != '0w6ulw3t':
        address = list(records)[1]
        records[address].update(product_id=sibling_product, category='jtmspro',
                                tuya_entry_id='account', device_id='offline1', address=address)
        details['offline1']['product_id'] = sibling_product
    manager = NS(device_map={k: NS(**v) for k, v in details.items()})
    accounts = [NS(entry_id=k, title=k, domain='tuya', runtime_data=NS(manager=manager),
                   state='loaded') for k in ('other', 'account')]
    clock = Clock()
    api = Transport(clock, details)
    async with installation(path, extra=records, valid=records) as (hass, entry, _, writes):
        ce = hass.config_entries
        entries = ce.async_entries
        with (patch.object(cm, 'CloudAPI', return_value=api) as client,
              patch.object(cm, 'utcnow', lambda: clock.now),
              patch.object(cm, 'async_get_clientsession', return_value=object()),
              patch.object(cm, 'call_later', clock.later),
              patch.object(ce, 'async_entries', lambda domain=None, **kw:
                           accounts if domain == 'tuya' else entries(domain, **kw)),
              patch.object(ce, 'async_reload', wraps=ce.async_reload) as reload):
            yield NS(ce=ce, hass=hass, entry=entry, accounts=accounts, api=api,
                     records=records, reload=reload, clock=clock, client=client, writes=writes)


async def prepare(s, mac=MAC, minutes=15, project=None):
    flow = s.ce.options
    result = await flow.async_init(s.entry.entry_id)
    fid = result['flow_id']
    result = await flow.async_configure(fid, {'mac': mac})
    assert result['data_schema']({})['enabled'] == (mac in s.entry.runtime_data.cloud_monitors)
    result = await flow.async_configure(fid, {'enabled': minutes is not None})
    if minutes is None:
        return result
    schema = result['data_schema']
    assert set(schema.schema['minutes'].container) == {0, 5, 15, 30, 60}
    if 'cloud_monitor' not in s.entry.data:
        assert schema.schema['secret'].config['type'] == 'password'
        assert schema(dict(PROJECT, entry_id='account'))['minutes'] == 15
    assert 'private-' not in str(result)
    return await flow.async_configure(fid, dict(project or {}, entry_id='account', minutes=minutes))


async def confirm(s, result):
    assert result['step_id'] == 'confirm'
    out = await s.ce.options.async_configure(result['flow_id'], {})
    await s.hass.async_block_till_done()
    assert 'private-' not in str(out)
    return out


@pytest.mark.parametrize('action', ['expiry', 'motor', 'disable', 'reload', 'timeout'])
def test_cached_reports(tmp_path, action):
    async def run():
        async with options(tmp_path) as s:
            await confirm(s, await prepare(s, minutes=0, project=PROJECT))
            if action == 'motor':
                async def history(device, start, end, cursor):
                    return dict(device_id=device, has_more=False, logs=[
                        dict(code='lock_motor_state', value='true', event_time=start+60000),
                        dict(code='lock_motor_state', value='false', event_time=start+62000)])
                s.api.history = history
            if action == 'timeout':
                async def history(device, start, end, cursor):
                    return dict(device_id=device, has_more=False,
                                logs=[dict(code='unlock_card', event_time=end)])
                s.api.history = history
            await s.entry.runtime_data.cloud_monitors[MAC].async_refresh()
            flow = s.ce.options
            fid = (await flow.async_init(s.entry.entry_id))['flow_id']
            await flow.async_configure(fid, {'mac': MAC})
            await flow.async_configure(fid, {'enabled': True, 'show_reports': True})
            handler = flow._progress[fid]
            if action == 'motor':
                rows = handler.cur_step['description_placeholders']['motors']
                assert rows.splitlines()[0].startswith('locked · 2025-01-01T00:01:02')
                assert 'unlocked · 2025-01-01T00:01:00' in rows
            else:
                assert 'unlock_card' in str(handler.cur_step)
            if action == 'motor':
                await s.clock.advance(60)
                assert fid not in flow._progress and '00:01:02' not in str(handler.cur_step)
                await s.clock.advance(2)
            elif action == 'timeout':
                await s.clock.advance(30)
                await flow.async_configure(fid)
                await s.clock.advance(270)
            elif action == 'expiry':
                await s.clock.advance(60)
            elif action == 'disable':
                await prepare(s, minutes=None)
            else:
                assert await s.ce.async_reload(s.entry.entry_id)
            assert fid not in flow._progress and 'unlock_card' not in str(handler.cur_step)
            assert s.clock.delays == ([86100] if action == 'timeout' else [])
    asyncio.run(run())


@pytest.mark.parametrize('action', ['timeout', 'reload', 'disable'])
def test_abandoned_project(tmp_path, action):
    async def run():
        async with options(tmp_path) as s:
            if action == 'disable':
                await confirm(s, await prepare(s, minutes=0, project=PROJECT))
            fid = (await prepare(s, project=dict(PROJECT, secret='private-new')))['flow_id']
            handler = s.ce.options._progress[fid]
            if action == 'timeout':
                await s.clock.advance(300)
            elif action == 'reload':
                assert await s.ce.async_reload(s.entry.entry_id)
            else:
                await prepare(s, minutes=None)
            assert fid not in s.ce.options._progress
            assert 'private-' not in str(vars(handler)) and not s.clock.timers
    asyncio.run(run())


def test_intervening_project_invalidates_pending_credentials(tmp_path):
    async def run():
        async with options(tmp_path) as s:
            fid = (await prepare(s, project=PROJECT))['flow_id']
            handler = s.ce.options._progress[fid]
            second = list(s.records)[1]
            await confirm(s, await prepare(s, second, 0, dict(PROJECT, secret='private-other')))
            assert fid not in s.ce.options._progress
            assert 'private-' not in str(vars(handler)) and not s.clock.timers
    asyncio.run(run())


def test_sibling_edit_during_denial(tmp_path):
    async def run():
        async with options(tmp_path) as s:
            await confirm(s, await prepare(s, project=PROJECT))
            second = list(s.records)[1]
            edit = await prepare(s, second, 0)
            s.api.errors['detail', 'offline'] = cm.CloudError('permission')
            await s.entry.runtime_data.cloud_monitors[MAC].async_refresh()
            assert (await confirm(s, edit))['type'] == 'create_entry'
            assert s.entry.data['cloud_monitor']['bindings'][MAC]['suspended'] == 'permission'
            s.reload.assert_not_called()
        with (patch.object(cm, 'CloudAPI'), patch.object(cm, 'async_get_clientsession')):
            async with options(tmp_path) as restarted:
                assert restarted.entry.runtime_data.cloud_monitors[MAC]._suspended == 'permission'
    asyncio.run(run())


def test_withdrawal_during_validation(tmp_path):
    from homeassistant.helpers.device_registry import EVENT_DEVICE_REGISTRY_UPDATED

    async def run():
        async with options(tmp_path) as s:
            await confirm(s, await prepare(s, minutes=0, project=PROJECT))
            s.api.pause, s.api.hold_cancel = 'detail', True
            s.api.entered.clear()
            request = await prepare(s, project=dict(PROJECT, secret='private-new'))
            task = asyncio.create_task(confirm(s, request))
            await asyncio.wait_for(s.api.entered.wait(), 2)
            devices = s.accounts[-1].runtime_data.manager.device_map
            device = devices.pop('offline')
            s.hass.bus.async_fire(EVENT_DEVICE_REGISTRY_UPDATED, {'action': 'remove', 'device_id': 'id'})
            await asyncio.sleep(0)
            devices['offline'] = device
            s.api.release.set()
            assert (await task)['reason'] == 'changed'
            assert s.entry.data['cloud_monitor']['secret'] == PROJECT['secret']
            assert not s.entry.runtime_data.cloud_flows and not s.clock.timers
    asyncio.run(run())


@pytest.mark.parametrize('reload', [True, False])
def test_rapid_toggle_inflight_add(tmp_path, reload):
    from homeassistant.helpers.entity_platform import EntityPlatform

    async def run():
        async with options(tmp_path) as s:
            add = EntityPlatform.async_add_entities
            entered, release = asyncio.Event(), asyncio.Event()
            runtime = s.entry.runtime_data

            async def delayed(platform, entities, *args, **kwargs):
                if len(entities) == 8:
                    entered.set()
                    await release.wait()
                await add(platform, entities, *args, **kwargs)

            async def enable():
                request = await prepare(s, minutes=0, project=PROJECT)
                await s.ce.options.async_configure(request['flow_id'], {})

            with patch.object(EntityPlatform, 'async_add_entities', delayed):
                await enable()
                try:
                    await asyncio.wait_for(entered.wait(), 2)
                    await prepare(s, minutes=None)
                    if reload:
                        task = asyncio.create_task(s.ce.async_reload(s.entry.entry_id))
                        await asyncio.sleep(0)
                    else:
                        await enable()
                finally:
                    release.set()
                if reload:
                    assert await task
                await s.hass.async_block_till_done()
            assert not runtime.cloud_tasks and not s.writes
            rows = [r.entity_id for r in er.async_entries_for_config_entry(er.async_get(s.hass), s.entry.entry_id)
                    if r.unique_id.startswith(MAC + '_cloud') and s.hass.states.get(r.entity_id)]
            assert len(rows) == (0 if reload else 5)
    asyncio.run(run())


def test_dynamic_partial_failures(tmp_path):
    from homeassistant.helpers.entity_platform import EntityPlatform
    from custom_components.tuya_ble_lock.sensor import CloudActivity

    async def run():
        async with options(tmp_path) as s:
            add = EntityPlatform.async_add_entities
            remove = CloudActivity.async_remove
            attempts = []

            async def partial(platform, entities, *args, **kwargs):
                if len(entities) == 8 and not attempts:
                    attempts.append('add')
                    await add(platform, entities[:2], *args, **kwargs)
                    raise RuntimeError('private-add')
                await add(platform, entities, *args, **kwargs)

            async def fail_once(entity, **kwargs):
                if attempts == ['add']:
                    attempts.append('remove')
                    raise RuntimeError('private-remove')
                await remove(entity, **kwargs)

            with patch.object(EntityPlatform, 'async_add_entities', partial), patch.object(CloudActivity, 'async_remove', fail_once):
                await confirm(s, await prepare(s, minutes=0, project=PROJECT))
                registry = er.async_get(s.hass)
                rows = [r.entity_id for r in er.async_entries_for_config_entry(registry, s.entry.entry_id)
                        if r.unique_id.startswith(MAC + '_cloud')]
                assert len(rows) == 5 and all(s.hass.states.get(k) for k in rows)
                await prepare(s, minutes=None)
                await s.hass.async_block_till_done()
                assert attempts == ['add', 'remove'] and not any(s.hass.states.get(k) for k in rows)
    asyncio.run(run())


def test_options(tmp_path, caplog):
    async def run():
        async with options(tmp_path) as s:
            assert not s.entry.runtime_data.cloud_monitors
            for i, mac in enumerate(s.records):
                result = await prepare(s, mac, project=None if i else PROJECT)
                assert result['description_placeholders']['requests'] == str(8928 * (i+1))
                assert (await confirm(s, result))['type'] == 'create_entry'
                s.reload.assert_not_called()
                assert len(s.entry.runtime_data.cloud_monitors) == i+1
                assert s.entry.options == {}
                if not i:
                    registry = er.async_get(s.hass)
                    assert not registry.async_get_entity_id('sensor', hub.DOMAIN,
                        f'{list(s.records)[1]}_cloud_status')
            before = deepcopy(s.entry.data['cloud_monitor']['bindings'])
            result = await prepare(s, minutes=5)
            assert result['description_placeholders']['requests'] == str(8928 * 7)
            await confirm(s, result)
            before[MAC]['minutes'] = 5
            assert s.entry.data['cloud_monitor']['bindings'] == before
            assert before[MAC]['entry_id'] == 'account'
            s.accounts.clear()
            for mac in s.records:
                assert (await prepare(s, mac, None))['type'] == 'create_entry'
                before.pop(mac)
                assert s.entry.data.get('cloud_monitor', {}).get('bindings', {}) == before
            assert s.entry.data == {'monitor_hub': True}
            s.reload.assert_not_called()
            assert len(s.api.calls) == 6 and s.client.call_count == 1
            assert 'private-' not in caplog.text
    asyncio.run(run())


def test_replace_and_cooldown(tmp_path, caplog):
    async def run():
        async with options(tmp_path) as s:
            await confirm(s, await prepare(s, minutes=0, project=PROJECT))
            old = deepcopy(dict(s.entry.data))
            replacement = dict(PROJECT, secret='private-new')
            key = ('detail', 'offline')
            for error in (RuntimeError('private-body'), cm.CloudError('permission')):
                s.api.errors[key] = error
                assert (await confirm(s, await prepare(s, project=replacement)))['type'] == 'abort'
                assert s.entry.data == old and not s.reload.called
            s.api.errors.clear()
            await confirm(s, await prepare(s, project=replacement))
            assert s.entry.data['cloud_monitor']['secret'] == 'private-new'
            s.api.errors[key] = cm.CloudError('rate_limit', 600)
            await s.entry.runtime_data.cloud_monitors[MAC].async_refresh()
            s.api.errors.clear()
            assert (await confirm(s, await prepare(s)))['reason'] == 'rate_limit'
            assert len(s.api.calls) == 5 and not s.reload.called
            assert 'private-' not in caplog.text
    asyncio.run(run())


def test_stale_validation_cannot_undo_disable(tmp_path):
    async def run():
        async with options(tmp_path) as s:
            await confirm(s, await prepare(s, minutes=0, project=PROJECT))
            s.api.entered.clear()
            s.api.pause = 'detail'
            task = asyncio.create_task(confirm(s, await prepare(s)))
            await asyncio.wait_for(s.api.entered.wait(), 2)
            await prepare(s, minutes=None)
            s.api.release.set()
            assert (await task)['type'] == 'abort'
            assert 'cloud_monitor' not in s.entry.data and not s.reload.called
    asyncio.run(run())


def test_late_first_enable_cannot_reverse_other_project_disable(tmp_path):
    async def run():
        async with options(tmp_path) as s:
            runtime = s.entry.runtime_data
            s.api.pause = 'detail'
            first = asyncio.create_task(confirm(s, await prepare(s, project=PROJECT)))
            try:
                await asyncio.wait_for(s.api.entered.wait(), 2)
                other = dict(client_id='private-other', secret='private-other-secret')
                s.client.return_value = Transport(s.clock, s.api.details)
                result = await prepare(s, project=other)
                assert (await asyncio.wait_for(confirm(s, result), 2))['type'] == 'create_entry'
                assert s.entry.data['cloud_monitor']['client_id'] == other['client_id']
                assert (await prepare(s, minutes=None))['type'] == 'create_entry'
                assert s.entry.data == {'monitor_hub': True} and not runtime.cloud_monitors
            finally:
                s.api.release.set()
                late = await first
            assert late['type'] == 'abort' and late['reason'] == 'changed'
            assert s.entry.runtime_data is runtime and not runtime.cloud_monitors
            assert s.entry.data == {'monitor_hub': True} and not s.clock.timers
            assert runtime.cloud_revision == 2
    asyncio.run(run())


def test_restart_without_account_then_offline_disable(tmp_path):
    async def run():
        async with options(tmp_path) as s:
            await confirm(s, await prepare(s, minutes=0, project=PROJECT))
            entry_id = s.entry.entry_id
            await s.entry.runtime_data.cloud_monitors[MAC].async_refresh()
            assert s.entry.runtime_data.coordinators[MAC].state['cloud_activity']
        with (patch.object(cm, 'CloudAPI') as client,
              patch.object(cm, 'async_get_clientsession', return_value=object())):
            async with options(tmp_path) as restarted:
                assert restarted.entry.entry_id == entry_id
                assert set(restarted.entry.runtime_data.cloud_monitors) == {MAC}
                assert not restarted.entry.runtime_data.coordinators[MAC].state['cloud_activity']
                restarted.accounts.clear()
                await prepare(restarted, minutes=None)
                assert 'cloud_monitor' not in restarted.entry.data
                client.return_value.detail.assert_not_called()
    asyncio.run(run())


def test_identity_changed_during_detail(tmp_path):
    async def run():
        async with options(tmp_path) as s:
            result = await prepare(s, minutes=0, project=PROJECT)
            assert result['description_placeholders']['requests'] == '0'
            s.api.pause = 'detail'
            task = asyncio.create_task(confirm(s, result))
            await asyncio.wait_for(s.api.entered.wait(), 2)
            s.accounts.pop()
            s.api.release.set()
            assert (await task)['reason'] == 'identity'
            assert s.entry.data == {'monitor_hub': True}
            s.reload.assert_not_called()
    asyncio.run(run())


@pytest.mark.parametrize('change', ['remove', 'rotate_key'])
def test_first_binding_identity_changed_after_validation(tmp_path, caplog, change):
    async def run():
        async with options(tmp_path) as s:
            devices = s.accounts[-1].runtime_data.manager.device_map
            detail = s.api.detail

            async def schedule_change(device):
                result = await detail(device)
                # Queue ahead of the parent's wakeup when the child finishes.
                loop = asyncio.get_running_loop()
                if change == 'remove':
                    loop.call_soon(devices.pop, device)
                else:
                    loop.call_soon(setattr, devices[device], 'local_key', 'sample-key-54321')
                return result

            s.api.detail = schedule_change
            before = deepcopy(dict(s.entry.data))
            out = await confirm(s, await prepare(s, project=PROJECT))
            assert out.get('reason') == 'identity'
            assert s.entry.data == before
            assert not s.entry.runtime_data.cloud_monitors
            assert not s.entry.runtime_data.cloud_flows and not s.clock.timers
            assert s.api.calls == [('detail', 'offline')]
            assert 'sample-key-' not in str(out) + caplog.text
            assert 'private-' not in caplog.text
    asyncio.run(run())


def test_validation_limit_applies_to_active_monitor(tmp_path):
    async def run():
        async with options(tmp_path) as s:
            await confirm(s, await prepare(s, minutes=0, project=PROJECT))
            s.api.errors['detail', 'offline'] = cm.CloudError('rate_limit', 600)
            assert (await confirm(s, await prepare(s)))['reason'] == 'rate_limit'
            s.api.errors.clear()
            await s.entry.runtime_data.cloud_monitors[MAC].async_refresh()
            assert len(s.api.calls) == 2
            assert s.entry.runtime_data.coordinators[MAC].state['cloud_status'] == 'rate_limit'
    asyncio.run(run())


def test_cancelled_replacement_preserves_runtime(tmp_path):
    async def run():
        async with options(tmp_path) as s:
            await confirm(s, await prepare(s, minutes=0, project=PROJECT))
            old = deepcopy(dict(s.entry.data))
            monitor = s.entry.runtime_data.cloud_monitors[MAC]
            s.api.pause = 'detail'
            s.api.hold_cancel = True
            s.api.entered.clear()
            task = asyncio.create_task(confirm(s, await prepare(s, project=dict(PROJECT, secret='private-new'))))
            await asyncio.wait_for(s.api.entered.wait(), 2)
            task.cancel()
            s.api.release.set()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert s.entry.data == old and s.entry.runtime_data.cloud_monitors[MAC] is monitor
            s.reload.assert_not_called()
    asyncio.run(run())


@pytest.mark.parametrize('mode', ['permission', 'manual', 'backoff'])
def test_unchanged_sibling_survives_options(tmp_path, mode):
    async def run():
        async with options(tmp_path) as s:
            second = list(s.records)[1]
            await confirm(s, await prepare(s, minutes=0 if mode == 'manual' else 15, project=PROJECT))
            data = s.entry.runtime_data
            first = data.cloud_monitors[MAC]
            await first.async_refresh()
            if mode != 'manual':
                s.api.errors['detail', 'offline'] = cm.CloudError('permission' if mode == 'permission' else 'network')
                await first.async_refresh()
            state = deepcopy(data.coordinators[MAC].state)
            assert state['cloud_activity'] and state['battery_percent'] == 82
            timers = dict(s.clock.timers)
            await confirm(s, await prepare(s, second, 0))
            assert s.entry.runtime_data is data and data.cloud_monitors[MAC] is first
            assert data.cloud_monitors[second]._api is first._api
            await data.cloud_monitors[second].async_refresh()
            assert data.coordinators[second].state['cloud_activity']
            await confirm(s, await prepare(s, second, 30))
            assert not data.coordinators[second].state['cloud_activity']
            await prepare(s, second, None)
            await s.hass.async_block_till_done()
            assert data.coordinators[MAC].state == state and s.clock.timers == timers
            assert s.clock.delays == ([60, 1800] if mode == 'backoff' else [60])
            await s.clock.advance(61)
            assert not data.coordinators[MAC].state['cloud_activity']
            if mode == 'permission':
                assert first._suspended == 'permission' and not s.clock.timers
    asyncio.run(run())


def test_dynamic_entities_no_ble(tmp_path):
    async def run():
        async with options(tmp_path) as s:
            registry = er.async_get(s.hass)
            def rows():
                return {r.unique_id: (r.entity_id, r.id) for r in
                        er.async_entries_for_config_entry(registry, s.entry.entry_id)
                        if r.unique_id.startswith(MAC) and s.hass.states.get(r.entity_id)}
            original = rows()
            with (patch.object(hub.bluetooth, 'async_ble_device_from_address',
                               return_value=NS(address=MAC)) as discover,
                  patch('custom_components.tuya_ble_lock.coordinator.TuyaBLELockCoordinator.async_one_shot_status') as startup):
                await confirm(s, await prepare(s, minutes=0, project=PROJECT))
                enabled = rows()
                assert len(enabled) == len(original) + 9
                await confirm(s, await prepare(s, minutes=5))
                assert rows() == enabled
                await prepare(s, MAC, None)
                await s.hass.async_block_till_done()
                assert rows() == original
                await confirm(s, await prepare(s, minutes=0, project=PROJECT))
                assert rows() == enabled
                discover.assert_not_called()
                startup.assert_not_called()
                assert not s.writes and not s.reload.called
    asyncio.run(run())


def test_disable_retires_blocked_poll(tmp_path):
    async def run():
        async with options(tmp_path) as s:
            await confirm(s, await prepare(s, minutes=0, project=PROJECT))
            old = s.entry.runtime_data.cloud_monitors[MAC]
            s.api.pause = 'history'
            s.api.hold_cancel = True
            poll = asyncio.create_task(old.async_refresh())
            await asyncio.wait_for(s.api.entered.wait(), 2)
            try:
                await asyncio.wait_for(prepare(s, MAC, None), 1)
                assert not s.entry.runtime_data.cloud_monitors
            finally:
                s.api.release.set()
                await poll
            await s.hass.async_block_till_done()
            assert not old._retired and not s.clock.timers
            assert not s.entry.runtime_data.coordinators[MAC].state['cloud_activity']
    asyncio.run(run())


def test_failed_staging_preserves_settings_and_history(tmp_path, caplog):
    async def run():
        async with options(tmp_path) as s:
            await confirm(s, await prepare(s, minutes=0, project=PROJECT))
            data = s.entry.runtime_data
            old = data.cloud_monitors[MAC]
            await old.async_refresh()
            original = deepcopy(dict(s.entry.data))
            with patch.object(cm, 'CloudMonitor', side_effect=RuntimeError('private-failure')):
                result = await confirm(s, await prepare(s, minutes=5))
            assert result['type'] == 'abort' and s.entry.data == original
            assert data.cloud_monitors[MAC] is old and data.coordinators[MAC].state['cloud_activity']
            assert 'private-failure' not in caplog.text
    asyncio.run(run())


def test_options_manager_abort_during_validation(tmp_path):
    async def run():
        async with options(tmp_path) as s:
            result = await prepare(s, project=PROJECT)
            s.api.pause = 'detail'
            task = asyncio.create_task(confirm(s, result))
            await asyncio.wait_for(s.api.entered.wait(), 2)
            s.ce.options.async_abort(result['flow_id'])
            s.api.release.set()
            assert (await task)['type'] == 'abort'
            assert s.entry.data == {'monitor_hub': True} and not s.entry.runtime_data.cloud_monitors
    asyncio.run(run())
