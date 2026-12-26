"""One-shot provisioning through the HA options manager, with synthetic I/O."""

import asyncio
from copy import deepcopy
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, MagicMock, Mock, patch

import pytest

from test_cloud_options import MAC, PROJECT, confirm, options, prepare
from test_readiness import snapshot

LOGIN = dict(entry_id='account', email='fixture@example.invalid', password='fixture-password', country_code='49')
PAIR = dict(device_id='offline', uuid='synthetic-uuid06', product_id='0w6ulw3t',
            local_key='sample-key-12345', sec_key='S' * 16)
CLIENT = 'tuya_mobile.TuyaPasswordClient.for_application'
EU = 'https://a1.tuyaeu.com/api.json'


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
    return NS(login_with_password=AsyncMock(),
              get_device_credentials=AsyncMock(return_value=NS(**dict(PAIR, **changes))))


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


def test_sdk_uses_assigned_lookup_origin_only():
    """Drive the installed SDK using synthetic responses at the HTTP boundary."""
    from custom_components.tuya_ble_lock import provisioning

    http = MagicMock()
    response = http.post.return_value.__aenter__.return_value
    response.json = AsyncMock(return_value={'result': 'fixture'})
    assigned = 'https://assigned.lifeaiot.com'
    replies = [dict(publicKey='fixture', exponent='fixture', token='fixture'),
               dict(sid='fixture', uid='fixture', ecode='fixture', domain={'mobileApiUrl': assigned}),
               dict(devId='offline', productId=PAIR['product_id'], uuid=PAIR['uuid'],
                    localKey=PAIR['local_key'], secKey=PAIR['sec_key'])]
    with (patch.object(provisioning, 'async_get_clientsession', return_value=http),
          patch('tuya_mobile.password_client._rsa_encrypt_password', return_value='fixture'),
          patch('tuya_mobile.client._decrypt', side_effect=replies)):
        result = asyncio.run(provisioning.async_fetch_pair(None, LOGIN['email'], LOGIN['password'], '49', 'offline'))
    assert result == PAIR
    assert [c.args[0] for c in http.post.call_args_list] == [EU, EU, assigned + '/api.json']
    assert all(c.kwargs['allow_redirects'] is False for c in http.post.call_args_list)
