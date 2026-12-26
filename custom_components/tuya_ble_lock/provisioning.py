"""One Smart Life email sign-in for one registered EU device."""

import re

from homeassistant.helpers.aiohttp_client import async_get_clientsession
from tuya_mobile import TuyaMobileApp, TuyaPasswordClient
from tuya_mobile.password_client import _walk

from .capabilities import key_status
from .cloud_identity import valid_device_id
from .device_profiles import MONITOR_PRODUCTS

_EU = 'https://a1.tuyaeu.com/api.json'
_ACTIONS = ('thing.m.user.username.token.get', 'thing.m.user.email.password.login', 'thing.m.device.get')
_LOGIN = r'https://a1\.tuyaeu\.com(?::443)?/api\.json'
_LOOKUP = (r'https://(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+'
           r'(?:tuyaeu|lifeaiot)\.com(?::443)?/api\.json')


class _MobileTransport:
    """Restrict the SDK's POSTs, including its automatic endpoint retries."""

    def __init__(self, session):
        self._session = session
        self._count = 0

    def post(self, url, **kwargs):
        pattern = _LOGIN if self._count < 2 else _LOOKUP
        if (self._count >= 3 or kwargs['data'].get('a') != _ACTIONS[self._count]
                or not re.fullmatch(pattern, url, re.ASCII)):
            raise ValueError('endpoint')
        self._count += 1
        return self._session.post(url, allow_redirects=False, **kwargs)


class _StrictClient(TuyaPasswordClient):
    """Check decrypted records before tuya-mobile 1.2.0 selects the first alias."""

    async def _mobile_call(self, action, version, payload):
        result = await super()._mobile_call(action, version, payload)
        if action == _ACTIONS[1]:
            sessions = 0
            for row in _walk(result):
                if 'uid' in row and 'userId' in row and row['uid'] != row['userId']:
                    raise ValueError('identity')
                if (any(row.get(k) for k in ('sid', 'session', 'sessionId'))
                        and any(row.get(k) for k in ('ecode', 'eCode', 'encryptCode'))
                        and (row.get('uid') or row.get('userId'))):
                    sessions += 1
            if sessions != 1:
                raise ValueError('identity')
        if action == _ACTIONS[2]:
            ids = ('devId', 'deviceId', 'id')
            identity = {'uuid', 'productId', 'product_id', 'localKey', 'local_key', 'secKey', 'sec_key'}
            matches = [row for row in _walk(result) if any(row.get(k) == payload['devId'] for k in ids)
                       and not identity.isdisjoint(row)]
            if len(matches) != 1:
                raise ValueError('identity')
            device = matches[0]
            for aliases in (ids, ('productId', 'product_id'), ('localKey', 'local_key'), ('secKey', 'sec_key')):
                values = [device[k] for k in aliases if k in device]
                if not values or any(value != values[0] for value in values):
                    raise ValueError('identity')
        return result


async def async_fetch_pair(hass, email, password, country, device_id, *, current_uid):
    """Keep login data transient. Never propagate SDK errors or response text."""
    if (not re.fullmatch(r'[^@\s]+@[^@\s]+', email) or not password
            or not re.fullmatch(r'[1-9][0-9]{0,3}', country) or not valid_device_id(device_id)):
        raise ValueError('login')
    try:
        session = _MobileTransport(async_get_clientsession(hass))
        client = _StrictClient.for_application(
            TuyaMobileApp.SMART_LIFE, session, username=email, endpoint=_EU, max_login_attempts=1)
        login = await client.login_with_password(password, country)
        if not isinstance(login.uid, str) or not login.uid.strip() or login.uid != current_uid():
            raise ValueError('account')
        pair = await client.get_device_credentials(device_id)
        if (pair.device_id == device_id and pair.product_id in MONITOR_PRODUCTS
                and isinstance(pair.uuid, str) and len(pair.uuid) == 16 and pair.uuid.isascii()
                and key_status(pair.local_key) == key_status(pair.sec_key) == 'Available'):
            return dict(device_id=device_id, product_id=pair.product_id, uuid=pair.uuid,
                        local_key=pair.local_key, sec_key=pair.sec_key)
    except Exception:
        pass
    raise ValueError('import')
