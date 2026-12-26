"""Read-only readiness in the real Home Assistant options manager."""

import asyncio
from contextlib import asynccontextmanager
from copy import deepcopy
from unittest.mock import patch

import pytest
from homeassistant.config_entries import ConfigEntryState

from custom_components.tuya_ble_lock.readiness import readiness
from test_cloud_options import MAC, PROJECT, confirm, options, prepare


@asynccontextmanager
async def selected_options(path):
    async with options(path) as s:
        devices = s.entry.runtime_data.device_store.devices
        with patch.dict(devices, deepcopy(devices)):
            devices[MAC].update(tuya_entry_id='account', device_id='offline', category='jtmspro', address=MAC)
            before = deepcopy(devices)
            yield s
            assert devices[MAC] == before[MAC]


async def snapshot(s, mac=MAC):
    flow = s.ce.options
    fid = (await flow.async_init(s.entry.entry_id))['flow_id']
    result = await flow.async_configure(fid, {'mac': mac})
    assert result['step_id'] == 'settings'
    values = result.get('description_placeholders') or {}
    flow.async_abort(fid)
    assert set(values) == {'account', 'identity', 'local', 'security', 'bluetooth'}
    return values


def test_legacy_cloud_only_is_read_only(tmp_path):
    async def run():
        async with options(tmp_path) as s:
            runtime = s.entry.runtime_data
            records = deepcopy(runtime.device_store.devices)
            assert 'legacy' in (await snapshot(s))['account'].lower()
            assert not s.api.calls
            await confirm(s, await prepare(s, minutes=0, project=PROJECT))
            before = list(s.api.calls)
            entry_data = dict(s.entry.data)
            result = await snapshot(s)
            assert 'cloud only' in result['account'].lower()
            assert result['identity'] == 'Verified'
            assert result['local'] == 'Available'
            assert result['security'] == 'Missing'
            assert 'legacy' in result['bluetooth'].lower()
            session = runtime.coordinators[MAC]._session
            session.observe_fd50(bytes.fromhex('490c0008'))
            s.accounts[1].runtime_data.manager.device_map['offline'].sec_key = 'z'*16
            result = await snapshot(s)
            assert result['security'] == 'Available'
            assert result['bluetooth'] == 'Blocked: Security V2 requires a Bluetooth account selection'
            with patch('custom_components.tuya_ble_lock.ble_session.establish_connection') as connect:
                assert not await session.async_connect_single_attempt()
                connect.assert_not_called()
            assert runtime.device_store.devices == records
            assert dict(s.entry.data) == entry_data and s.api.calls == before
            assert not s.reload.called
    asyncio.run(run())


def test_selected_account_isolation_and_v2(tmp_path, caplog):
    async def run():
        async with selected_options(tmp_path) as s:
            runtime = s.entry.runtime_data
            other, selected = s.accounts
            selected.state = ConfigEntryState.LOADED
            other.runtime_data = deepcopy(other.runtime_data)
            other.runtime_data.manager.device_map['offline'].sec_key = 'x' * 16
            device = selected.runtime_data.manager.device_map['offline']
            device.name = 'private-label'
            status = await snapshot(s)
            assert status['security'] == 'Missing'
            assert 'unverified' in status['bluetooth'].lower()
            runtime.coordinators[MAC]._session.observe_fd50(bytes.fromhex('490c0008'))
            for key, expected in [(None, 'Missing'), ('short', 'Invalid'), ('\n'*16, 'Invalid'),
                                  ('z'*16, 'Available')]:
                device.secKey = key
                status = await snapshot(s)
                assert status['security'] == expected
                assert status['bluetooth'] == (
                    'Security V2: authentication unverified' if expected == 'Available'
                    else 'Blocked: Security V2 credentials unavailable')
                for private in ('private-label', 'sample-key', 'offline', 'z'*16, 'synthetic-uuid'):
                    assert private not in str(status) and private not in caplog.text
            device.security_key = 'y'*16
            assert (await snapshot(s))['security'] == 'Invalid'
            assert not s.api.calls
    asyncio.run(run())


@pytest.mark.parametrize('issue', ['unloaded', 'duplicate', 'uuid', 'prefix', 'missing', 'collision'])
def test_unverified_identity_withholds_keys(tmp_path, issue):
    async def run():
        async with selected_options(tmp_path) as s:
            devices = s.entry.runtime_data.device_store.devices
            selected = s.accounts[1]
            device = selected.runtime_data.manager.device_map['offline']
            device.secKey = 'x'*16
            if issue == 'unloaded':
                selected.state = 'not_loaded'
            elif issue == 'duplicate':
                s.accounts.append(deepcopy(selected))
            elif issue == 'uuid':
                device.uuid = 'x'*16
            elif issue == 'prefix':
                device.local_key = 'y'*16
            elif issue == 'missing':
                device.local_key = None
            else:
                devices[next(mac for mac in devices if mac != MAC)]['uuid'] = device.uuid
            status = await snapshot(s)
            assert status['identity'] != 'Verified'
            assert status['security'] == 'Not checked'
            assert status['local'] == ('Missing' if issue == 'missing' else 'Not checked')
            assert 'unverified' in status['bluetooth'].lower()
            assert 'blocked' not in status['bluetooth'].lower()
    asyncio.run(run())


def test_stale_binding_skips_cache_entirely(tmp_path):
    class NoLookup(dict):
        def get(self, key, default=None):
            pytest.fail('Conflicting identifiers must be rejected before cache access')

        __contains__ = __getitem__ = get

    async def run():
        async with options(tmp_path) as s:
            runtime = s.entry.runtime_data
            s.accounts[1].runtime_data.manager.device_map = NoLookup()
            status = readiness(s.accounts, runtime.device_store.devices, MAC,
                               dict(entry_id='account', device_id='offline1'),
                               runtime.coordinators[MAC]._session)
            assert status['identity'] != 'Verified'
            assert status['local'] == status['security'] == 'Not checked'
    asyncio.run(run())
