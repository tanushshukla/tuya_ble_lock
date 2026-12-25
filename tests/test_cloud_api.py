"""Offline wire contract for Tuya EU monitoring."""

import asyncio
from contextlib import asynccontextmanager
import ssl
from types import SimpleNamespace
from unittest.mock import patch

import aiohttp
from homeassistant.util.ssl import get_default_context
import pytest

from custom_components.tuya_ble_lock import cloud_api as api

DEVICE = 'example-lock'
TOKEN = {'success': True, 'result': {'access_token': 'private-token', 'expire_time': 120}}
OK = {'success': True, 'result': {'example': 1}}


class Session:
    _middlewares = ()

    def __init__(self, *responses):
        self.responses = iter(responses)
        self.calls = []

    @asynccontextmanager
    async def get(self, url, **kwargs):
        self.calls.append((str(url), kwargs))
        status, body, headers = next(self.responses)

        async def json():
            await asyncio.sleep(0)
            if isinstance(body, Exception):
                raise body
            return body

        yield SimpleNamespace(status=status, headers=headers, json=json)


def client(session):
    return api.CloudAPI(session, 'private-client', 'private-secret')


def test_missing_session_chain_fails_closed():
    with pytest.raises(api.CloudError, match='^compatibility$'):
        asyncio.run(client(SimpleNamespace()).detail(DEVICE))


def test_signed_reads(caplog):
    session = Session(*[(200, body, {}) for body in (TOKEN, OK, OK, OK, OK, TOKEN, OK)])
    cloud = client(session)

    async def run():
        with patch.object(api, 'monotonic', return_value=0) as clock:
            assert await cloud.detail(DEVICE) == OK['result']
            clock.return_value = 59
            assert await cloud.shadow(DEVICE) == OK['result']
            assert await cloud.history(DEVICE, 100, 200, None) == OK['result']
            await cloud.history(DEVICE, 100, 200, 'a+b/= &,')
            clock.return_value = 60
            await cloud.detail(DEVICE)

    with patch.object(api, 'time', return_value=1700000000):
        asyncio.run(run())
    history = ('/v2.0/cloud/thing/example-lock/report-logs?codes=unlock_fingerprint,'
               'unlock_password,unlock_card,unlock_ble,alarm_lock,lock_motor_state&end_time=200&')
    paths = ['/v1.0/token?grant_type=1', '/v1.0/devices/example-lock',
             '/v2.0/cloud/thing/example-lock/shadow/properties',
             history + 'size=50&start_time=100',
             history + 'last_row_key=a%2Bb%2F%3D%20%26%2C&size=50&start_time=100']
    signatures = [
        '3C23B996D465F1669A8CE5FAD7440EF16D1D641500A0AE478B808C9BE4BD473C',
        '67F1FCD22A3F4BB727393D72EA2390E0BDE5D46D488BF00873D74F5074E1FF56',
        '787B0F6A03EFF0581336D1E15991513CE242C77175C9FB734C1386FEFBF5FE15',
        'BF883A19FD3559A937F06238EBAFF09B46A9579A0707E970822FF9C839FD9FD0',
        '724AE5A345973BE4535FEF609FC2C499F633CF9F41697FA5EF043DBCD9A5ED37',
    ]
    for (url, options), i in zip(session.calls, [0, 1, 2, 3, 4, 0, 1], strict=True):
        assert url == 'https://openapi.tuyaeu.com' + paths[i]
        assert options['allow_redirects'] is False and options['ssl'] is get_default_context()
        assert options['timeout'].total == 10
        headers = dict(client_id='private-client', sign=signatures[i],
                       sign_method='HMAC-SHA256', t='1700000000000')
        if i:
            headers['access_token'] = 'private-token'
        assert options['headers'] == headers
    assert 'private' not in repr(cloud) + caplog.text


def test_shared_token():
    session = Session((200, TOKEN, {}), (200, OK, {}), (200, OK, {}))
    cloud = client(session)

    async def run():
        await asyncio.gather(cloud.detail(DEVICE), cloud.detail('another'))

    asyncio.run(run())
    assert sum('/token?' in url for url, _ in session.calls) == 1


@pytest.mark.parametrize('failure', [aiohttp.ServerDisconnectedError, aiohttp.ClientOSError])
def test_transport_single_attempt(failure):
    async def run():
        checked, contexts = [], []

        async def safety(request, handler):
            checked.append(request.method)
            return await handler(request)

        async def disconnect(request, **kwargs):
            contexts.append(connector._get_ssl_context(request))
            raise failure('private')

        connector = aiohttp.TCPConnector(ssl=False)
        middlewares = (safety,)
        async with aiohttp.ClientSession(connector=connector, middlewares=middlewares) as session:
            cloud = client(session)
            with (patch.object(connector, 'connect', side_effect=disconnect),
                  patch('ssl.create_default_context', side_effect=AssertionError('blocking TLS load'))):
                for _ in range(2):
                    with pytest.raises(api.CloudError, match='network') as exc:
                        await cloud.detail(DEVICE)
                    assert exc.value.__context__ is None
            assert session._middlewares is middlewares and session._retry_connection
            assert checked == ['GET', 'GET']
            assert contexts == [get_default_context()] * 2
            assert contexts[0].verify_mode == ssl.CERT_REQUIRED and contexts[0].check_hostname

    asyncio.run(run())


@pytest.mark.parametrize('device', ['', '..', 'a/b', '%2f', 'x?y', 'x#y', 'a\n', 'é', None])
def test_unsafe_segment(device):
    session = Session()
    cloud = client(session)
    for call in (cloud.detail, cloud.shadow, cloud.history):
        with pytest.raises(api.CloudError):
            asyncio.run(call(device, *([1, 2, None] if call == cloud.history else [])))
    assert not session.calls


@pytest.mark.parametrize('status,body,kind,delay', [
    (200, {'success': 1, 'result': {}}, 'malformed', None),
    (200, {'success': True, 'result': []}, 'malformed', None),
    (200, ValueError('private'), 'malformed', None),
    (200, TimeoutError('private'), 'timeout', None),
    (302, OK, 'http', None), (503, OK, 'http', None),
    (429, None, 'rate_limit', 7200),
    (200, 1106, 'permission', None), (200, '40001900', 'permission', None),
    (200, 28841002, 'plan', None), (200, 28841101, 'plan', None),
    (200, {'success': False, 'code': ['private']}, 'malformed', None),
    (200, {'success': False, 'code': {'private': 1}}, 'malformed', None),
    (200, {'success': False, 'code': True}, 'malformed', None),
    (200, {'success': False, 'code': 1106.0}, 'malformed', None),
    (200, {'success': False}, 'malformed', None),
])
def test_errors(status, body, kind, delay, caplog):
    if isinstance(body, (str, int)):
        body = {'success': False, 'code': body, 'msg': 'private'}
    session = Session((200, TOKEN, {}), (status, body, {'Retry-After': '7200'}))
    cloud = client(session)
    with pytest.raises(api.CloudError) as exc:
        asyncio.run(cloud.detail('private-device'))
    assert (exc.value.kind, exc.value.retry_after) == (kind, delay)
    assert len(session.calls) == 2
    assert 'private' not in str(exc.value) + repr(exc.value) + repr(cloud) + caplog.text
    assert exc.value.__context__ is None


@pytest.mark.parametrize('token,seconds', [('', 120), ('private\n', 120), ('private', True), ('private', 0)])
def test_invalid_token(token, seconds):
    session = Session((200, {'success': True, 'result': dict(access_token=token, expire_time=seconds)}, {}))
    with pytest.raises(api.CloudError, match='malformed'):
        asyncio.run(client(session).detail(DEVICE))
    assert len(session.calls) == 1
