"""One-shot provisioning through the HA options manager, with synthetic I/O."""

import asyncio
from contextlib import asynccontextmanager
from copy import deepcopy
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, MagicMock, Mock, patch

import pytest

from test_cloud_options import MAC, PROJECT, confirm, options as cloud_options, prepare
from test_readiness import snapshot

LOGIN = dict(entry_id='account', email='fixture@example.invalid', password='fixture-password', country_code='49')
PAIR = dict(device_id='offline', uuid='synthetic-uuid06', product_id='0w6ulw3t',
            local_key='sample-key-12345', sec_key='S' * 16)
CLIENT = 'tuya_mobile.TuyaPasswordClient.for_application'
EU = 'https://a1.tuyaeu.com/api.json'
UID = 'synthetic-mobile-user'


@asynccontextmanager
async def options(path):
    async with cloud_options(path) as s:
        for entry in s.accounts:
            entry.data = {'token_info': {'uid': UID if entry.entry_id == 'account' else 'other-user'}}
        yield s


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    monkeypatch.setattr('custom_components.tuya_ble_lock.provisioning.async_get_clientsession',
                        lambda hass: object())


async def form(s, action='import', mac=MAC):
    flow = s.ce.options
    fid = (await flow.async_init(s.entry.entry_id))['flow_id']
    settings = await flow.async_configure(fid, {'mac': mac})
    assert 'ble_action' in settings['data_schema'].schema
    result = await flow.async_configure(fid, {'ble_action': action})
    assert result['step_id'] == 'ble_' + action
    if action == 'import':
        fields = result['data_schema'].schema
        assert set(fields) == set(LOGIN)
        for key in ('email', 'password'):
            assert fields[key].config['type'] == 'password'
    return fid


def client(**changes):
    return NS(login_with_password=AsyncMock(return_value=NS(uid=UID)),
              get_device_credentials=AsyncMock(return_value=NS(**dict(PAIR, **changes))))


def test_h01_registration_is_read_only_and_product_scoped():
    from custom_components.tuya_ble_lock.device_profiles import monitor_record, _load_profile_sync
    from custom_components.tuya_ble_lock.capabilities import Capabilities

    device = NS(id='offline', category='jtmspro', **PAIR)
    device.product_id = 'wzgi63aj'
    entry = NS(entry_id='account', state='loaded', runtime_data=NS(manager=NS(device_map={'offline': device})))
    record = monitor_record([entry], 'offline', MAC, MAC, {}, entry_id='account')
    assert record and record['product_id'] == 'wzgi63aj'
    profile = _load_profile_sync('wzgi63aj')
    assert profile['monitor_only'] and set(profile['state_map']) == {'8', '47'}
    caps = Capabilities.for_target(record, MAC, [entry], profile, ble_authenticated=True, ble_available=True)
    assert caps.binding_matches and caps.allows('ble', 'read')
    assert not any(caps.allows('ble', action) for action in ('lock', 'unlock'))
    assert not Capabilities.for_target(record, MAC, [entry], _load_profile_sync('0w6ulw3t')).binding_matches
    device.product_id = '0w6ulw3t'
    assert not Capabilities.for_target(record, MAC, [entry], profile).binding_matches


def test_h01_import_rejects_other_product_and_never_uses_classic(tmp_path):
    async def run():
        async with cloud_options(tmp_path, sibling_product='wzgi63aj') as s:
            for entry in s.accounts:
                entry.data = {'token_info': {'uid': UID}}
            address = list(s.records)[1]
            session = s.entry.runtime_data.coordinators[address]._session
            assert session.requires_v2 and not session.can_persist
            flow = s.ce.options
            fid = (await flow.async_init(s.entry.entry_id))['flow_id']
            settings = await flow.async_configure(fid, {'mac': address})
            assert 'enabled' not in settings['data_schema'].schema
            assert settings['description_placeholders']['identity'] == 'Verified'
            flow.async_abort(fid)
            for product in ('0w6ulw3t', 'wzgi63aj'):
                mobile = client(device_id='offline1', uuid=s.records[address]['uuid'], product_id=product)
                with patch(CLIENT, return_value=mobile):
                    out = await flow.async_configure(await form(s, mac=address), LOGIN.copy())
                if product == '0w6ulw3t':
                    assert out['type'] == 'abort' and 'ble_bindings' not in s.entry.data
                else:
                    assert out['type'] == 'create_entry'
            session = s.entry.runtime_data.coordinators[address]._session
            assert session.can_persist and session.requires_v2
            assert not s.entry.runtime_data.cloud_monitors and not s.writes
    asyncio.run(run())


@pytest.mark.parametrize('removed', [False, True])
def test_h01_sdk_keys_never_replace_explicit_import(tmp_path, removed):
    async def run():
        async with cloud_options(tmp_path, sibling_product='wzgi63aj') as s:
            address = list(s.records)[1]
            for entry in s.accounts:
                entry.data = {'token_info': {'uid': UID}}
                entry.runtime_data.manager.device_map['offline1'].sec_key = PAIR['sec_key']
            if removed:
                mobile = client(device_id='offline1', uuid=s.records[address]['uuid'], product_id='wzgi63aj')
                with patch(CLIENT, return_value=mobile):
                    await s.ce.options.async_configure(await form(s, mac=address), LOGIN.copy())
                assert s.entry.runtime_data.coordinators[address]._session.can_persist
                await s.ce.options.async_configure(await form(s, 'remove', address), {})
            session = s.entry.runtime_data.coordinators[address]._session
            session._ble_device = NS(address=address, name='Fixture')
            with patch('custom_components.tuya_ble_lock.ble_session.establish_connection',
                       new=AsyncMock(side_effect=ConnectionError)) as connect:
                assert not await session.async_connect()
                connect.assert_not_awaited()
                assert session.failure_stage == 'security v2 credentials'
    asyncio.run(run())


def test_monitor_persistence(tmp_path):
    from homeassistant.helpers import entity_registry as er
    from custom_components.tuya_ble_lock.switch import TuyaBLEPersistentConnectionSwitch

    async def run():
        async with options(tmp_path) as s:
            key = 'ble_persistent_connection'
            registry = er.async_get(s.hass)
            entity = registry.async_get_entity_id('switch', 'tuya_ble_lock', f'{MAC}_{key}')
            assert entity and registry.async_get(entity).translation_key == key
            assert s.hass.states.get(entity).state == 'off'

            async def toggle(action):
                await s.hass.services.async_call('switch', action, {'entity_id': entity}, blocking=True)

            await toggle('turn_on')
            assert s.hass.states.get(entity).state == 'off'
            with patch(CLIENT, return_value=client()):
                await s.ce.options.async_configure(await form(s), LOGIN.copy())
            c = s.entry.runtime_data.coordinators[MAC]
            assert not c.persistent_connection
            c._session.is_connected = True
            await toggle('turn_on')
            listener, loop = c._listener_task, c._keepalive_task
            assert listener and loop and s.hass.states.get(entity).state == 'on'
            await toggle('turn_on')
            assert (listener, loop) == (c._listener_task, c._keepalive_task)
            await toggle('turn_off')
            assert listener.done() and loop.done() and not c._session.is_connected
            with patch.object(TuyaBLEPersistentConnectionSwitch, 'async_get_last_state', return_value=NS(state='on')):
                await s.ce.async_reload(s.entry.entry_id)
                c = s.entry.runtime_data.coordinators[MAC]
                assert c.persistent_connection
                loop = c._keepalive_task
                with patch.dict(s.entry.data['ble_bindings'][MAC], sec_key=None):
                    await s.ce.async_reload(s.entry.entry_id)
                    assert loop.done() and not s.entry.runtime_data.coordinators[MAC].persistent_connection
            assert not s.writes
    asyncio.run(run())


def test_import_reload_recheck_remove(tmp_path, caplog):
    async def run():
        async with options(tmp_path) as s:
            await confirm(s, await prepare(s, minutes=0, project=PROJECT))
            records = deepcopy(s.entry.runtime_data.device_store.devices)
            before = deepcopy(dict(s.entry.data))
            sibling = list(records)[1]
            mobile = client(device_id='offline1', uuid=records[sibling]['uuid'])
            with patch(CLIENT, return_value=mobile):
                await s.ce.options.async_configure(await form(s, mac=sibling), LOGIN.copy())
            siblings = deepcopy(s.entry.data['ble_bindings'])
            mobile = client()
            with patch(CLIENT, return_value=mobile) as factory:
                out = await s.ce.options.async_configure(await form(s), LOGIN.copy())
            assert out['type'] == 'create_entry' and s.reload.await_count == 2
            assert factory.call_args.kwargs['endpoint'] == EU
            mobile.login_with_password.assert_awaited_once_with(LOGIN['password'], '49')
            mobile.get_device_credentials.assert_awaited_once_with('offline')
            runtime = s.entry.runtime_data
            assert runtime.device_store.devices == records and len(runtime.coordinators) == 5
            assert s.entry.data['cloud_monitor'] == before['cloud_monitor']
            row = s.entry.data['ble_bindings'][MAC]
            assert all(row[k] == v for k, v in PAIR.items()) and row['entry_id'] == 'account'
            session = runtime.coordinators[MAC]._session
            assert session.requires_v2 and not session.missing_v2_account
            assert session._v2_material() == (PAIR['local_key'] + PAIR['sec_key']).encode()
            status = await snapshot(s)
            assert status['security'] == 'Available' and 'unverified' in status['bluetooth']
            for value in (LOGIN['email'], LOGIN['password'], PAIR['local_key'], PAIR['sec_key']):
                assert value not in str((out, status, s.entry.options, caplog.text))
            assert LOGIN['password'] not in str(s.entry.data) and LOGIN['email'] not in str(s.entry.data)
            assert UID not in str(s.entry.data)
            selected = s.accounts[-1]
            selected.runtime_data = deepcopy(selected.runtime_data)
            device = selected.runtime_data.manager.device_map['offline']
            for field, value in [('local_key', 'sample' + 'x'*10), ('sec_key', 'x'*16), ('uuid', 'x'*16)]:
                with patch.object(device, field, value, create=True):
                    assert session._v2_material() is None
                    assert 'Blocked' in (await snapshot(s))['bluetooth']
            selected.state = 'not_loaded'
            assert session._v2_material() is None and session.requires_v2
            result = await s.ce.options.async_configure(await form(s, 'remove'), {})
            assert result['type'] == 'create_entry' and s.reload.await_count == 3
            assert s.entry.data == dict(before, ble_bindings=siblings)
            assert s.entry.runtime_data.coordinators[MAC]._session._v2_material() is None
            assert s.entry.runtime_data.device_store.devices == records and not s.writes
    asyncio.run(run())


def test_restart_rejects_changed_account_and_never_falls_back(tmp_path):
    async def run():
        async with options(tmp_path) as s:
            with patch(CLIENT, return_value=client()):
                await s.ce.options.async_configure(await form(s), LOGIN.copy())
        async with options(tmp_path) as s:
            session = s.entry.runtime_data.coordinators[MAC]._session
            assert session.requires_v2 and session._v2_material()
            row = s.entry.data['ble_bindings'][MAC]
            s.accounts[-1].runtime_data.manager.device_map['offline'].sec_key = PAIR['sec_key']
            with patch.dict(row, entry_id='other'):
                assert session._v2_material() is None
            with patch.object(s.accounts[-1], 'unique_id', 'changed', create=True):
                assert session._v2_material() is None
            with patch.object(s.accounts[-1], 'data', {'token_info': {'uid': 'changed'}}, create=True):
                assert session._v2_material() is None
            with patch.dict(row, sec_key=None):
                session.set_ble_device(NS(address=MAC))
                with patch('custom_components.tuya_ble_lock.ble_session.establish_connection') as connect:
                    assert session._v2_material() is None
                    assert not await session.async_connect_single_attempt()
                    connect.assert_not_called()
            await s.ce.options.async_configure(await form(s, 'remove'), {})
            assert 'ble_bindings' not in s.entry.data
    asyncio.run(run())


@pytest.mark.parametrize('issue', ['device_id', 'uuid', 'product_id', 'local_key', 'sec_key',
                                   'signin', 'cancel', 'stale', 'account', 'collision'])
def test_discard_failed_import(tmp_path, caplog, issue):
    async def run():
        async with options(tmp_path) as s:
            fid = await form(s)
            before = deepcopy(dict(s.entry.data))
            mobile = client()
            if issue in PAIR:
                setattr(mobile.get_device_credentials.return_value, issue,
                        'sample' + 'x'*10 if issue == 'local_key' else None)
            if issue == 'signin':
                mobile.login_with_password.side_effect = RuntimeError(LOGIN['password'])
            if issue == 'collision':
                records = s.entry.runtime_data.device_store.devices
                records[list(records)[1]]['uuid'] = records[MAC]['uuid']
            if issue == 'stale':
                s.entry.runtime_data.cloud_revision += 1

            async def lookup(device_id):
                if issue == 'cancel':
                    s.ce.options.async_abort(fid)
                if issue == 'account':
                    s.accounts[-1].state = 'not_loaded'
                return mobile.get_device_credentials.return_value

            mobile.get_device_credentials.side_effect = lookup
            with patch(CLIENT, return_value=mobile):
                out = await s.ce.options.async_configure(fid, LOGIN.copy())
            if issue == 'collision':
                records[list(records)[1]]['uuid'] = s.records[list(records)[1]]['uuid']
            assert out['type'] == 'abort'
            if issue in ('collision', 'stale'):
                mobile.login_with_password.assert_not_called()
            else:
                mobile.login_with_password.assert_awaited_once()
            if issue == 'signin':
                mobile.get_device_credentials.assert_not_called()
            assert s.entry.data == before and not s.reload.called and not s.writes
            assert LOGIN['password'] not in str((out, caplog.text))
    asyncio.run(run())


def test_mobile_transport_is_one_shot_and_origin_scoped():
    from custom_components.tuya_ble_lock.provisioning import _MobileTransport

    assigned = 'https://eu.lifeaiot.com:443/api.json'
    token = {'a': 'thing.m.user.username.token.get'}
    login = {'a': 'thing.m.user.email.password.login'}
    lookup = {'a': 'thing.m.device.get'}
    for invalid in ('http://a1.tuyaeu.com/api.json', EU + '?x', EU + '#x', assigned + '/',
                    'https://user@eu.lifeaiot.com/api.json', 'https://badlifeaiot.com/api.json',
                    'https://eu.lifeaiot.com:444/api.json', 'https://a1.tuyaeu.com.invalid/api.json'):
        http = Mock()
        transport = _MobileTransport(http)
        transport.post(EU, data=token)
        transport.post(EU, data=login)
        with pytest.raises(ValueError):
            transport.post(invalid, data=lookup)
        assert http.post.call_count == 2
    http = Mock()
    transport = _MobileTransport(http)
    with pytest.raises(ValueError):
        transport.post(assigned, data=token)
    http.post.assert_not_called()
    transport = _MobileTransport(http)
    for url, data in ((EU, token), (EU, login), (assigned, lookup)):
        transport.post(url, data=data)
        assert http.post.call_args.kwargs['allow_redirects'] is False
    with pytest.raises(ValueError):
        transport.post(EU, data=lookup)
    assert http.post.call_count == 3


def test_no_token_retry():
    from custom_components.tuya_ble_lock.provisioning import _MobileTransport

    http = Mock()
    transport = _MobileTransport(http)
    token = {'a': 'thing.m.user.username.token.get'}
    transport.post(EU, data=token)
    with pytest.raises(ValueError):
        transport.post(EU, data=token)
    assert http.post.call_count == 1


@pytest.mark.parametrize('alias', [None, 'deviceId', 'local_key', 'sec_key', 'product_id', 'duplicate',
                                   'userId', 'multiple_logins', 'partial_duplicate'])
def test_sdk_uses_assigned_lookup_origin_only(tmp_path, alias):
    """Drive the installed SDK using synthetic responses at the HTTP boundary."""
    from custom_components.tuya_ble_lock import provisioning

    http = MagicMock()
    response = http.post.return_value.__aenter__.return_value
    response.json = AsyncMock(return_value={'result': 'fixture'})
    assigned = 'https://assigned.lifeaiot.com'
    replies = [dict(publicKey='fixture', exponent='fixture', token='fixture'),
               dict(sid='fixture', uid=UID, ecode='fixture', domain={'mobileApiUrl': assigned}),
               dict(devId='offline', productId=PAIR['product_id'], uuid=PAIR['uuid'],
                    localKey=PAIR['local_key'], secKey=PAIR['sec_key'])]
    if alias == 'userId':
        replies[1]['userId'] = 'other-user'
    elif alias == 'multiple_logins':
        replies[1] = [replies[1], dict(sessionId='another', userId='other-user', eCode='another')]
    elif alias == 'partial_duplicate':
        replies[-1] = [replies[-1], dict(deviceId='offline', uuid='T'*16)]
    elif alias == 'duplicate':
        replies[-1] = [replies[-1], dict(replies[-1], secKey='T'*16)]
    elif alias:
        replies[-1][alias] = 'T'*16

    async def run():
        async with options(tmp_path) as s:
            out = await s.ce.options.async_configure(await form(s), LOGIN.copy())
            if alias:
                assert out['type'] == 'abort' and 'ble_bindings' not in s.entry.data
            else:
                assert out['type'] == 'create_entry'
                assert all(s.entry.data['ble_bindings'][MAC][k] == v for k, v in PAIR.items())

    with (patch.object(provisioning, 'async_get_clientsession', return_value=http),
          patch('tuya_mobile.password_client._rsa_encrypt_password', return_value='fixture'),
          patch('tuya_mobile.client._decrypt', side_effect=replies)):
        asyncio.run(run())
    expected = [EU, EU] if alias in ('userId', 'multiple_logins') else [EU, EU, assigned + '/api.json']
    assert [c.args[0] for c in http.post.call_args_list] == expected
    assert all(c.kwargs['allow_redirects'] is False for c in http.post.call_args_list)


@pytest.mark.parametrize('issue', ['wrong', 'missing', 'blank', 'official_missing', 'changed', 'shared'])
def test_uid_required_before_lookup(tmp_path, issue):
    async def run():
        async with options(tmp_path) as s:
            fid = await form(s)
            mobile = client()
            if issue == 'official_missing':
                s.accounts[-1].data.clear()

            async def login(*args):
                if issue == 'changed':
                    s.accounts[-1].data['token_info']['uid'] = 'other-user'
                return NS(uid={'wrong': UID + ' ', 'missing': None, 'blank': ' '}.get(issue, UID))

            mobile.login_with_password.side_effect = login
            with patch(CLIENT, return_value=mobile):
                data = dict(LOGIN, entry_id='other') if issue == 'shared' else LOGIN.copy()
                out = await s.ce.options.async_configure(fid, data)
            mobile.get_device_credentials.assert_not_called()
            assert out['type'] == 'abort' and 'ble_bindings' not in s.entry.data
    asyncio.run(run())


def test_no_import_without_official_uid_or_over_existing_pair(tmp_path):
    async def run():
        async with options(tmp_path) as s:
            flow = s.ce.options
            with patch.dict(s.accounts[-1].data, {}, clear=True):
                fid = await form(s)
                assert 'account' not in flow._progress[fid].cur_step['data_schema'].schema['entry_id'].container
                flow.async_abort(fid)
            with patch(CLIENT, return_value=client()):
                await flow.async_configure(await form(s), LOGIN.copy())
            fid = (await flow.async_init(s.entry.entry_id))['flow_id']
            settings = await flow.async_configure(fid, {'mac': MAC})
            assert 'import' not in settings['data_schema'].schema['ble_action'].container
            flow.async_abort(fid)
    asyncio.run(run())


@pytest.mark.parametrize('failure', [False, RuntimeError(LOGIN['password'])])
def test_interrupted_reload_requires_removal_and_rejects_stale_form(tmp_path, caplog, failure):
    async def run():
        async with options(tmp_path) as s:
            session = s.entry.runtime_data.coordinators[MAC]._session
            flow = s.ce.options
            stale = await form(s)
            with (patch(CLIENT, return_value=client()),
                  patch.object(s.ce, 'async_reload', return_value=False, side_effect=failure or None)):
                out = await flow.async_configure(await form(s), LOGIN.copy())
            assert out['reason'] == 'ble_reload' and LOGIN['password'] not in caplog.text
            assert session.requires_v2 and not session.authenticated
            with patch(CLIENT, return_value=client(sec_key='X'*16)) as factory:
                assert (await flow.async_configure(stale, LOGIN.copy()))['reason'] == 'changed'
                fid = (await flow.async_init(s.entry.entry_id))['flow_id']
                settings = await flow.async_configure(fid, {'mac': MAC})
                assert set(settings['data_schema'].schema['ble_action'].container) == {'none', 'remove'}
                assert (await flow._progress[fid].async_step_ble_import(LOGIN.copy()))['reason'] == 'changed'
                flow.async_abort(fid)
                factory.assert_not_called()
            assert s.entry.data['ble_bindings'][MAC]['sec_key'] == PAIR['sec_key']
    asyncio.run(run())


def test_concurrent_import_first_commit_wins(tmp_path):
    async def run():
        async with options(tmp_path) as s:
            first, second = await form(s), await form(s)
            slow, fast = client(sec_key='X'*16), client()
            entered, release = asyncio.Event(), asyncio.Event()

            async def lookup(*args):
                entered.set()
                await release.wait()
                return slow.get_device_credentials.return_value

            slow.get_device_credentials.side_effect = lookup
            with (patch(CLIENT, side_effect=[slow, fast]), patch.object(s.ce, 'async_reload', return_value=False)):
                task = asyncio.create_task(s.ce.options.async_configure(first, LOGIN.copy()))
                await asyncio.wait_for(entered.wait(), 2)
                assert (await s.ce.options.async_configure(second, LOGIN.copy()))['reason'] == 'ble_reload'
                release.set()
                assert (await task)['reason'] == 'changed'
            assert s.entry.data['ble_bindings'][MAC]['sec_key'] == PAIR['sec_key']
    asyncio.run(run())


def test_stale_import_after_remove_with_failed_reloads(tmp_path):
    async def run():
        async with options(tmp_path) as s:
            flow = s.ce.options
            stale = await form(s)
            with (patch(CLIENT, return_value=client()) as factory,
                  patch.object(s.ce, 'async_reload', return_value=False)):
                assert (await flow.async_configure(await form(s), LOGIN.copy()))['reason'] == 'ble_reload'
                assert (await flow.async_configure(await form(s, 'remove'), {}))['reason'] == 'ble_reload'
                assert (await flow.async_configure(stale, LOGIN.copy()))['reason'] == 'changed'
                factory.assert_called_once()
            assert 'ble_bindings' not in s.entry.data
    asyncio.run(run())


@pytest.mark.parametrize('change', ['account', 'material', 'during_exchange'])
def test_acknowledged_binding_cannot_be_swapped(tmp_path, change):
    from custom_components.tuya_ble_lock import ble_session as ble
    from custom_components.tuya_ble_lock.capabilities import account_stamp
    from test_bound_session import INFO, Transport

    async def run():
        async with options(tmp_path) as s:
            with patch(CLIENT, return_value=client()):
                await s.ce.options.async_configure(await form(s), LOGIN.copy())
            session = s.entry.runtime_data.coordinators[MAC]._session
            session.set_ble_device(NS(address=MAC))
            transport = Transport()
            transport.address = MAC
            row = s.entry.data['ble_bindings'][MAC]

            def swap():
                if change == 'material':
                    row['sec_key'] = 'T'*16
                else:
                    row.update(entry_id='other', account_stamp=account_stamp(s.accounts[0]))
                assert session._v2_material()

            async def exchange(*args):
                if change == 'during_exchange':
                    swap()
                return INFO

            with (patch.object(ble, 'establish_connection', transport.connect),
                  patch.object(session, '_monitor_exchange', side_effect=exchange) as calls):
                if change == 'during_exchange':
                    assert not await session.async_connect_single_attempt()
                    assert calls.await_count == 1
                else:
                    assert await session.async_connect_single_attempt() and session.authenticated
                    swap()
                    assert not session.authenticated
                    with patch.object(session, '_reconnect_once', return_value=False) as reconnect:
                        assert not await session.async_connect_single_attempt()
                        reconnect.assert_awaited_once()
                await session.async_disconnect()
                assert session._v2_fingerprint is None and not session.authenticated
    asyncio.run(run())
