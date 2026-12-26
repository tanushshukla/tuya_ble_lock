"""Signed, read-only Tuya EU monitoring requests."""

import asyncio
from email.utils import parsedate_to_datetime
import hashlib
import hmac
from math import ceil
from time import monotonic, time
from urllib.parse import quote, urlencode

from aiohttp import ClientError, ClientTimeout, ContentTypeError
from homeassistant.util.ssl import get_default_context
from yarl import URL

from .cloud_identity import valid_device_id

_HOST = 'https://openapi.tuyaeu.com'
_EMPTY_HASH = hashlib.sha256(b'').hexdigest()
HISTORY_CODES = ('unlock_fingerprint', 'unlock_password', 'unlock_card', 'unlock_ble',
                 'alarm_lock', 'lock_motor_state')
_ERRORS = {'1106': 'permission', '40001900': 'permission',
           '28841002': 'plan', '28841101': 'plan', '1010': 'token', '1011': 'token'}


class CloudError(Exception):
    """A local classification; never include remote messages or request data."""

    def __init__(self, kind: str, retry_after: int | None = None):
        super().__init__(kind)
        self.kind = kind
        self.retry_after = retry_after


class PrerequisiteError(CloudError):
    """Token acquisition failed before the requested endpoint was called."""


def _retry_after(value: str | None) -> int | None:
    if not value:
        return None
    try:
        if value.isascii() and value.isdecimal():
            return int(value)
        return max(0, ceil(parsedate_to_datetime(value).timestamp() - time()))
    except (ValueError, OverflowError, OSError, TypeError):
        return None


def _header(value) -> bool:
    return isinstance(value, str) and value.isascii() and value.isprintable() and bool(value.strip())


def _remote(result):
    rows = result if isinstance(result, list) else [result]
    modes = {'remoteUnlockWithPwd': 'with_password', 'remoteUnlockWithoutPwd': 'without_password'}
    enabled = set()
    if not rows:
        raise CloudError('malformed')
    seen = set()
    for row in rows:
        if not isinstance(row, dict) or type(row.get('open')) is not bool:
            raise CloudError('malformed')
        mode = row.get('remote_unlock_type')
        if not isinstance(mode, str) or mode not in modes or mode in seen:
            raise CloudError('malformed')
        seen.add(mode)
        if row['open']:
            enabled.add(modes[mode])
    return 'both' if len(enabled) == 2 else next(iter(enabled), 'disabled')


def _users(result):
    if not isinstance(result, list) or not all(isinstance(row, dict) for row in result):
        raise CloudError('malformed')
    return 'nonempty' if result else 'empty'


class CloudAPI:
    """Borrow HA's async_get_clientsession(hass, verify_ssl=True) without modifying it."""

    def __init__(self, session, client_id: str, secret: str):
        if not _header(client_id) or not _header(secret):
            raise CloudError('credentials')
        self._session = session
        self._client_id = client_id
        self._secret = secret.encode()
        self._token_lock = asyncio.Lock()
        self._token = ''
        self._refresh_at = 0.0

    async def _get(self, path: str, token: str = '', *, summarize=None) -> dict | str:
        timestamp = str(int(time() * 1000))
        message = f'{self._client_id}{token}{timestamp}GET\n{_EMPTY_HASH}\n\n{path}'
        headers = dict(client_id=self._client_id, t=timestamp, sign_method='HMAC-SHA256',
                       sign=hmac.digest(self._secret, message.encode(), 'sha256').hex().upper())
        if token:
            headers['access_token'] = token
        # Preserve exactly the signed query bytes through aiohttp canonicalization.
        url = URL(_HOST + path, encoded=True)
        attempted = False

        async def once(request, handler):
            # aiohttp re-enters the middleware chain on a disconnected GET.
            nonlocal attempted
            if attempted:
                raise CloudError('network')
            attempted = True
            return await handler(request)

        # Request middleware replaces the session chain. aiohttp has no public
        # accessor for it, so explicitly retain HA's redirect protection here.
        chain = getattr(self._session, '_middlewares', None)
        if not isinstance(chain, (tuple, list)):
            raise CloudError('compatibility')
        middlewares = (once, *chain)
        try:
            async with self._session.get(
                url, headers=headers, ssl=get_default_context(), allow_redirects=False,
                middlewares=middlewares,
                timeout=ClientTimeout(total=10, ceil_threshold=11),
            ) as response:
                if response.status == 429:
                    raise CloudError('rate_limit', _retry_after(response.headers.get('Retry-After')))
                if response.status in (401, 403):
                    raise CloudError('permission')
                if response.status != 200:
                    raise CloudError('http')
                body = await response.json()
        except TimeoutError:
            kind = 'timeout'
        except (ValueError, ContentTypeError, RecursionError):
            kind = 'malformed'
        except (ClientError, OSError):
            kind = 'network'
        else:
            if isinstance(body, dict) and body.get('success') is False:
                code = body.get('code')
                kind = _ERRORS.get(str(code), 'api') if type(code) in (int, str) else 'malformed'
                if kind == 'token' and token == self._token:
                    self._token = ''
            elif isinstance(body, dict) and body.get('success') is True:
                if summarize:
                    return summarize(body.get('result'))
                if isinstance(body.get('result'), dict):
                    return body['result']
                kind = 'malformed'
            else:
                kind = 'malformed'
        # Raise outside the handler so even __context__ omits transport details.
        raise CloudError(kind)

    async def _access_token(self) -> str:
        async with self._token_lock:
            now = monotonic()
            if self._token and now < self._refresh_at:
                return self._token
            result = await self._get('/v1.0/token?grant_type=1')
            token, lifetime = result.get('access_token'), result.get('expire_time')
            if not _header(token) or type(lifetime) is not int or not 0 < lifetime <= 2**31 - 1:
                raise CloudError('malformed')
            self._token = token
            self._refresh_at = now + lifetime - 60
            return token

    async def _read(self, device_id: str, path: str) -> dict:
        if not valid_device_id(device_id):
            raise CloudError('device')
        return await self._get(path, await self._access_token())

    async def availability_read(self, device_id, kind, guard):
        if not valid_device_id(device_id):
            raise CloudError('device')
        suffix, summarize = {'detail': ('', None), 'remote': ('/door-lock/remote-unlocks', _remote),
                             'users': ('/users', _users)}[kind]
        try:
            token = await self._access_token()
        except CloudError as exc:
            raise PrerequisiteError(exc.kind, exc.retry_after) from None
        guard()  # Token acquisition can outlive the binding or admin session.
        return await self._get(f'/v1.0/devices/{device_id}{suffix}', token, summarize=summarize)

    async def detail(self, device_id: str) -> dict:
        return await self._read(device_id, f'/v1.0/devices/{device_id}')

    async def shadow(self, device_id: str) -> dict:
        return await self._read(device_id, f'/v2.0/cloud/thing/{device_id}/shadow/properties')

    async def history(self, device_id: str, start_ms: int, end_ms: int, cursor: str | None) -> dict:
        if type(start_ms) is not int or type(end_ms) is not int or not 0 <= start_ms <= end_ms:
            raise CloudError('window')
        params = dict(start_time=start_ms, end_time=end_ms, size=50)
        if cursor is not None:
            if not isinstance(cursor, str) or not cursor or not cursor.isprintable():
                raise CloudError('cursor')
            params['last_row_key'] = cursor
        # Tuya requires literal separators only for the fixed codes list.
        query = 'codes=' + ','.join(HISTORY_CODES) + '&' + urlencode(sorted(params.items()), quote_via=quote)
        return await self._read(device_id, f'/v2.0/cloud/thing/{device_id}/report-logs?{query}')
