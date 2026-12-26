"""Home Assistant lock services against a simulated lock that checks every byte."""

import asyncio
import base64
from contextlib import asynccontextmanager
from datetime import timedelta
import hashlib
import struct
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock, PropertyMock, patch

import pytest
from homeassistant.config_entries import UnknownEntry
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er

from custom_components.tuya_ble_lock import (
    DOMAIN, ble_protocol as wire, ble_session as ble, control, coordinator, dispatch,
)
from custom_components.tuya_ble_lock.ble_session import TuyaBLELockSession
from custom_components.tuya_ble_lock.const import (
    CMD_DEVICE_INFO, CMD_DP_REPORT_V4, CMD_DP_WRITE_V4, CMD_PAIR, SEC_V2_LOGIN, SEC_V2_SESSION,
)
from custom_components.tuya_ble_lock.control import ControlKey, ControlKeys
from test_bound_session import INFO, Transport
from test_provisioning import CLIENT, LOGIN, MAC, PAIR, UID, client, cloud_options, form, offline, options  # noqa: F401

SEND, CONTROL = TuyaBLELockSession._send_encrypted, TuyaBLELockSession.async_control
CODE = b'24681357'
KEY = ControlKey(2, CODE)


def reply(peripheral=2, central=0xFFFF, code=CODE, action=1, stamp=1, result=0):
    return struct.pack('>HH8sBIBB', peripheral, central, code, action, stamp, 0, result)


def shadow(raw):
    return {'properties': [{'dp_id': 47, 'value': True},
                           {'dp_id': 71, 'code': 'ble_unlock_check', 'value': base64.b64encode(raw).decode()}]}


def test_request_layout():
    assert KEY.unlock_payload(0x6B30352D).hex() == 'ffff0002' + CODE.hex() + '016b30352d0000'
    assert ControlKey.from_reply(reply()) == KEY
    assert CODE.decode() not in repr(KEY) and CODE.hex() not in repr(KEY)


@pytest.mark.parametrize('raw', [b'', reply()[:-1], reply() + b'\0', reply(result=4), reply(action=0),
                                 reply(central=1), reply(code=bytes(8)), reply(peripheral=10001)])
def test_only_a_successful_phone_unlock_supplies_a_key(raw):
    with pytest.raises(ValueError):
        ControlKey.from_reply(raw)


def test_result_belongs_to_this_request():
    assert KEY.unlock_result(reply(stamp=7), 7) == 0
    assert KEY.unlock_result(reply(stamp=7, result=4), 7) == 4
    for other in (reply(stamp=6), reply(stamp=7, action=0), reply(stamp=7, peripheral=3), b'\0'):
        assert KEY.unlock_result(other, 7) is None


class Lock(Transport):
    """Validates identifiers and drives its motor like the two supported products."""

    def __init__(self, mac):
        super().__init__()
        material = (PAIR['local_key'] + PAIR['sec_key']).encode()
        self.address = mac
        self.keys = {SEC_V2_LOGIN: hashlib.md5(material).digest(),
                     SEC_V2_SESSION: hashlib.md5(material + INFO[6:]).digest()}
        self.code, self.commands = CODE, []
        self.ack, self.answer, self.motor = b'\0' * 6, True, True
        self.result = None
        self.refuse_connections = 0

    async def connect(self, **kwargs):
        if self.refuse_connections:
            self.refuse_connections -= 1
            raise ConnectionError
        return await super().connect(**kwargs)

    def frame(self, cmd, data, flag=SEC_V2_SESSION, ack=0):
        raw = wire.TuyaBleFrame(9, ack, cmd, data).to_bytes()
        for part in wire.fragment(wire.encrypt_frame(self.keys[flag], flag, raw)):
            self.notify(None, part)

    def report(self, dp, kind, value):
        self.frame(CMD_DP_REPORT_V4, bytes(5) + b'\x80' + struct.pack('>HBH', dp, kind, len(value)) + value)

    async def write_gatt_char(self, uuid, fragment, response):
        self.pending.append(fragment)
        size, _ = wire.decode_varint(self.pending[0], 1)
        if len(wire.reassemble(self.pending)[0]) < size:
            return
        request, = wire.parse_frames(self.keys, self.pending)
        self.pending.clear()
        cmd, flag, data, sn = (request[k] for k in ('cmd', 'sec_flag', 'data', 'sn'))
        self.requests.append(cmd)
        if cmd == CMD_DEVICE_INFO:
            return self.frame(cmd, self.info, flag, sn)
        if cmd == CMD_PAIR:
            return self.frame(cmd, b'\x02', flag, sn)
        assert cmd == CMD_DP_WRITE_V4 and flag == SEC_V2_SESSION and data[:5] == bytes(5)
        dp, kind, length = struct.unpack('>BBH', data[5:9])
        value = data[9:]
        assert len(value) == length
        self.commands.append((dp, value))
        if self.ack is not None:
            self.frame(cmd, self.ack, ack=sn)
        if self.ack is None or any(self.ack):
            return
        if dp == 46:
            assert (kind, value) == (1, b'\x01')
            if self.motor:
                self.report(47, 1, b'\0')
            return
        assert (dp, kind) == (71, 0)
        central, peripheral, code, action, stamp, method, info = struct.unpack('>HH8sBIBB', value)
        assert (central, action, method, info) == (0xFFFF, 1, 0, 0)
        result = self.result if self.result is not None else 3 if peripheral != 2 else 4 if code != self.code else 0
        if self.answer:
            self.report(71, 0, reply(peripheral, central, code, action, stamp, result))
        if result == 0 and self.motor:
            self.report(47, 1, b'\x01')


@asynccontextmanager
async def home(path, *, product='0w6ulw3t', stored=KEY, cloud=None):
    """Real hub, key import, session and encryption. Only the radio and Tuya are simulated."""
    source = cloud_options(path, sibling_product=product) if product != '0w6ulw3t' else options(path)
    async with source as s:
        mac = MAC if product == '0w6ulw3t' else list(s.records)[1]
        for entry in s.accounts:
            entry.data = {'token_info': {'uid': UID if entry.entry_id == 'account' else 'other-user'}}
        mobile = client() if mac == MAC else client(device_id='offline1', uuid=s.records[mac]['uuid'],
                                                    product_id=product)
        with patch(CLIENT, return_value=mobile):
            assert (await s.ce.options.async_configure(await form(s, mac=mac), LOGIN.copy()))['type'] == 'create_entry'
        await s.hass.async_block_till_done()
        c = s.entry.runtime_data.coordinators[mac]
        api = NS(shadow=AsyncMock(return_value=cloud, side_effect=None if cloud else control.CloudError('network')))
        if stored:
            c.control_keys._rows[mac] = dict(device_id=c.device_id, peripheral=stored.peripheral,
                                             code=stored.code.hex())
        lock = Lock(mac)
        c._session.set_ble_device(NS(address=mac))
        entity_id = er.async_get(s.hass).async_get_entity_id('lock', DOMAIN, f'{mac}_lock')

        def call(action):
            return s.hass.services.async_call('lock', action, {'entity_id': entity_id}, blocking=True)

        with (patch.object(ble, 'establish_connection', lock.connect),
              patch.object(TuyaBLELockSession, '_send_encrypted', SEND),
              patch.object(TuyaBLELockSession, 'async_control', CONTROL),
              patch.object(control, 'CloudAPI', return_value=api),
              patch.object(control, 'async_get_clientsession'),
              patch.object(ControlKeys, '_project', new_callable=PropertyMock,
                           return_value=dict(client_id='fixture', secret='fixture')),
              patch.object(dispatch, 'ACK_TIMEOUT_S', 0.4)):
            try:
                yield NS(hass=s.hass, c=c, lock=lock, api=api, call=call, mac=mac,
                         state=lambda: s.hass.states.get(entity_id).state)
            finally:
                await c.async_shutdown()


@pytest.mark.parametrize('product', ['0w6ulw3t', 'wzgi63aj'], ids=['B208APRO', 'H01'])
def test_services_operate_the_lock(tmp_path, product):
    async def run():
        async with home(tmp_path, product=product) as h:
            assert h.state() == 'unknown' and h.lock.commands == []
            await h.call('unlock')
            assert h.state() == 'unlocked'
            await h.call('lock')
            assert h.state() == 'locked'
            assert [dp for dp, _ in h.lock.commands] == [71, 46]
            assert h.lock.requests.count(CMD_PAIR) == 1  # One connection serves both.
            assert h.c.state['command_outcome'] == 'accepted'
            h.api.shadow.assert_not_called()  # The stored code works without the internet.
    asyncio.run(run())


def test_first_unlock_fetches_and_stores_the_code(tmp_path):
    async def run():
        async with home(tmp_path, stored=None, cloud=shadow(reply())) as h:
            await h.call('unlock')
            assert h.state() == 'unlocked'
            h.api.shadow.assert_awaited_once_with(h.c.device_id)
            fresh = ControlKeys(h.hass, h.c._entry)
            await fresh.async_load()
            assert fresh.get(h.mac, h.c.device_id) == KEY
            assert fresh.get(h.mac, 'another-device') is None
    asyncio.run(run())


def test_new_pairing_replaces_a_refused_code(tmp_path):
    async def run():
        async with home(tmp_path, stored=ControlKey(1, b'00000001'), cloud=shadow(reply())) as h:
            await h.call('unlock')
            assert h.state() == 'unlocked' and len(h.lock.commands) == 2
            assert h.c.control_key == KEY
    asyncio.run(run())


@pytest.mark.parametrize('case, commands, message', [
    ('refused_code', 1, 'Unlock once in Smart Life'), ('refused_twice', 2, 'Unlock once in Smart Life'),
    ('no_code', 0, 'Unlock once in Smart Life'), ('double_lock', 1, 'double lock'),
    ('failure', 1, 'reported a failure'), ('not_accepted', 1, 'did not accept'),
    ('silent', 1, 'did not confirm'), ('ack_only', 1, 'did not confirm'), ('unreachable', 0, 'did not answer'),
])
def test_failures_are_explained_and_never_repeated(tmp_path, case, commands, message):
    async def run():
        old = ControlKey(2, b'00000001')
        async with home(tmp_path, stored=None if case == 'no_code' else old if 'refused' in case else KEY,
                        cloud=shadow(reply(code=b'00000002' if case == 'refused_twice' else old.code))
                        if 'refused' in case else None) as h:
            lock = h.lock
            if case in ('double_lock', 'failure'):
                lock.result = 6 if case == 'double_lock' else 1
            elif case == 'not_accepted':
                lock.ack = bytes(5) + b'\x01'
            elif case == 'silent':
                lock.ack = None
            elif case == 'ack_only':
                lock.answer = lock.motor = False
            elif case == 'unreachable':
                lock.refuse_connections = 99
            with pytest.raises(HomeAssistantError, match=message) as error:
                await h.call('unlock')
            assert len(lock.commands) == commands and h.state() != 'unlocked'
            assert CODE.decode() not in str(error.value)
            assert h.c.state['command_outcome'] == ('uncertain' if case in ('silent', 'ack_only') else 'rejected')
            assert not h.c._op_lock.locked()
    asyncio.run(run())


def test_sleeping_lock_is_retried_before_anything_is_sent(tmp_path):
    async def run():
        async with home(tmp_path) as h:
            h.lock.refuse_connections = 2
            await h.call('lock')
            assert h.state() == 'locked' and len(h.lock.commands) == 1
    asyncio.run(run())


def test_later_motor_reports_update_the_entity(tmp_path):
    async def run():
        async with home(tmp_path) as h:
            await h.call('unlock')
            h.lock.report(47, 1, b'\0')  # Automatic locking a few seconds later.
            h.c._session._take_reports()
            await h.hass.async_block_till_done()
            assert h.state() == 'locked'
    asyncio.run(run())


def test_only_commands_may_write(tmp_path):
    async def run():
        async with home(tmp_path) as h:
            assert await h.c._session.async_connect()
            with pytest.raises(PermissionError):
                await h.c._session._send_encrypted(CMD_DP_WRITE_V4, b'', SEC_V2_SESSION)
            for action, key in (('unlock', None), ('toggle', KEY)):
                with pytest.raises(ValueError):
                    await h.c._session.async_control(action, key)
            assert h.lock.commands == []
    asyncio.run(run())


def test_codes_are_deleted_with_their_lock(tmp_path):
    async def run():
        async with home(tmp_path) as h:
            entry, keys = h.c._entry, h.c.control_keys
            row = dict(keys._rows[h.mac])
            other = 'AA:BB:CC:DD:EE:0F'
            await keys._store.async_save({h.mac: row, other: row})
            fresh = ControlKeys(h.hass, entry)
            await fresh.async_load()
            assert fresh.get(h.mac, h.c.device_id) == KEY
            assert list(await fresh._store.async_load()) == [h.mac]

            device_id = h.c.device_id
            data = {k: v for k, v in entry.data.items() if k != 'ble_bindings'}

            async def removed_meanwhile(_):
                h.hass.config_entries.async_update_entry(entry, data=data)
                return shadow(reply(code=b'11112222'))
            h.api.shadow.side_effect = removed_meanwhile
            assert await fresh.async_refresh(h.mac, device_id) is False
            assert fresh.get(h.mac, device_id) == KEY  # The late answer was not stored.

            await fresh.async_load()
            assert fresh.get(h.mac, device_id) is None
            assert await fresh._store.async_load() == {}
    asyncio.run(run())


def test_removing_the_hub_deletes_the_codes(tmp_path):
    left = []

    async def run():
        async with home(tmp_path) as h:
            entry, keys = h.c._entry, h.c.control_keys
            await keys._store.async_save(keys._rows)
            left.append(await ControlKeys(h.hass, entry)._store.async_load())
            await h.hass.config_entries.async_remove(entry.entry_id)
            left.append(await ControlKeys(h.hass, entry)._store.async_load())
    with pytest.raises(UnknownEntry):  # The fixture then unloads the hub this test removed.
        asyncio.run(run())
    assert left[0] and left[1:] == [None]


def test_old_position_becomes_unknown_and_stays_controllable(tmp_path):
    async def run():
        async with home(tmp_path) as h:
            old = coordinator.STATE_LIFETIME * 2

            def expire():
                h.c.state['ble_motor_received'] -= old
                h.c._recheck_state()

            await h.call('lock')
            expire()
            await h.hass.async_block_till_done()
            assert h.state() == 'locked' and h.c._state_timer  # The open connection reports changes.

            await h.c._session.async_disconnect()
            h.c._recheck_state()
            assert h.state() == 'unknown' and h.c._state_timer is None

            assert await h.c._session.async_connect()  # Reconnecting alone proves nothing.
            assert h.c.locked is None
            entity_id = er.async_get(h.hass).async_get_entity_id('lock', DOMAIN, f'{h.mac}_lock')
            assert h.hass.states.get(entity_id).attributes['assumed_state'] is True
            for action, state in (('unlock', 'unlocked'), ('lock', 'locked')):
                await h.c._session.async_disconnect()
                expire()
                assert h.state() == 'unknown'
                await h.call(action)
                assert h.state() == state
    asyncio.run(run())


def test_position_expires_by_itself(tmp_path):
    async def run():
        async with home(tmp_path) as h:
            with patch.object(coordinator, 'STATE_LIFETIME', timedelta(seconds=0.3)):
                await h.call('unlock')
                await h.c._session.async_disconnect()
                h.c._watch_state()
                assert h.state() == 'unlocked'
                await asyncio.sleep(0.5)
                assert h.state() == 'unknown'
    asyncio.run(run())
