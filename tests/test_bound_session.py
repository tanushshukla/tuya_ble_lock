"""Offline bound reconnect tests with real session, framing and profile imports."""
import asyncio
import hashlib
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import bleak_retry_connector as connector

from custom_components.tuya_ble_lock import ble_protocol as wire, ble_session as ble
from custom_components.tuya_ble_lock import async_unload_entry
from custom_components.tuya_ble_lock import coordinator as coordinator_module
from custom_components.tuya_ble_lock.coordinator import TuyaBLELockCoordinator
from custom_components.tuya_ble_lock.const import (
    CMD_DEVICE_INFO, CMD_DP_REPORT_V4, CMD_PAIR, NOTIFY_UUID, SEC_LOGIN_KEY, SEC_SESSION_KEY,
    SERVICE_UUID, WRITE_UUID,
)
from custom_components.tuya_ble_lock.device_profiles import _load_profile_sync

MAC = '02:00:00:00:00:01'
LOGIN = b'k' * 6
VIRTUAL = b'v' * 22
UUID = 'u' * 16
INFO = bytes(5) + b'\x01random'
DEVICE = SimpleNamespace(address=MAC)
V2 = b'\x49\x0c\x00\x08' + b'x' * 8


def make_session(device=DEVICE, *, store=None):
    record = dict(address=MAC, product_id='0w6ulw3t', uuid=UUID,
                  login_key=LOGIN.hex(), virtual_id=VIRTUAL.hex())
    if store is not None:
        record.update(device_id=VIRTUAL.decode(), tuya_entry_id='chosen', category='jtmspro')
        store.devices[MAC] = record
    return ble.TuyaBLELockSession(None, device, LOGIN, VIRTUAL, UUID, monitor_only=True, device_store=store,
                                  address=MAC, record=record, profile=_load_profile_sync('0w6ulw3t'))


class Transport:
    address = MAC
    is_connected = True
    command_count = 0
    info = INFO
    status = b'\x00'
    offset = 0
    flag = SEC_SESSION_KEY
    corrupt_length = False

    def __init__(self):
        self.services = self
        self.requests = []
        self.pending = []
        self.keys = {SEC_LOGIN_KEY: hashlib.md5(LOGIN).digest(),
                     SEC_SESSION_KEY: hashlib.md5(LOGIN + INFO[6:]).digest()}

    async def connect(self, **kwargs):
        self.dropped = kwargs['disconnected_callback']
        self.is_connected = True
        return self

    def get_characteristic(self, uuid):
        prop = {WRITE_UUID: 'write-without-response', NOTIFY_UUID: 'notify'}[uuid]
        return SimpleNamespace(service_uuid=SERVICE_UUID, properties=[prop])

    async def start_notify(self, uuid, callback):
        self.notify = callback
        self.started = asyncio.get_running_loop().time()

    async def stop_notify(self, uuid):
        pass

    async def disconnect(self):
        self.is_connected = False
        self.dropped(self)

    async def write_gatt_char(self, uuid, fragment, response):
        if not self.requests:
            self.delay = asyncio.get_running_loop().time() - self.started
        self.pending.append(fragment)
        size, _ = wire.decode_varint(self.pending[0], 1)
        if len(wire.reassemble(self.pending)[0]) < size:
            return
        request, = wire.parse_frames(self.keys, self.pending)
        self.pending.clear()
        cmd = request['cmd']
        self.requests.append((cmd, request['sec_flag'], request['data']))
        if cmd == CMD_DEVICE_INFO:
            data, flag, offset = self.info, request['sec_flag'], 0
        elif cmd == CMD_PAIR:
            data, flag, offset = self.status, self.flag, self.offset
        else:
            self.command_count += 1
            return
        reply = wire.TuyaBleFrame(9, request['sn'] + offset, cmd, data)
        parts = wire.fragment(wire.encrypt_frame(self.keys[flag], flag, reply.to_bytes()))
        if self.corrupt_length:
            parts[0] = bytes([0, parts[0][1] + 1]) + parts[0][2:]
        for part in parts:
            self.notify(None, part)


class BoundSessionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.transport = Transport()
        self.enterContext(patch.object(ble, 'establish_connection', self.transport.connect))

    async def test_late_v2_retires_classic_session(self):
        session = make_session()
        for header in (V2[:3], b'\x49\x04\0\x08', b'\x48\x0c\0\x08', b'\x39\x0c\0\x08'):
            assert not session.observe_fd50(header)
        assert await session.async_connect()
        assert session.observe_fd50(V2)
        self.assert_cleared(session)
        assert not session.observe_fd50(V2)
        assert not session.observe_fd50(b'\x49\0\0\x08')
        for part in self.report_parts():
            self.transport.notify(None, part)
        with patch.object(ble, 'establish_connection') as connect:
            assert not await session.async_connect_single_attempt()
            connect.assert_not_called()
        assert not self.transport.is_connected
        assert session.failure_stage == 'security v2 credentials'
        self.assert_cleared(session)

    async def wait_started(self, started, task):
        async def drain():
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)

        self.addAsyncCleanup(drain)
        await asyncio.wait_for(started.wait(), timeout=2)

    async def test_v2_during_establishment_closes_late_client(self):
        session = make_session()
        started = asyncio.Event()

        async def delayed(**kwargs):
            started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                return await self.transport.connect(**kwargs)

        with patch.object(ble, 'establish_connection', delayed):
            pending = asyncio.create_task(session.async_connect())
            await self.wait_started(started, pending)
            session.observe_fd50(V2)
            done, _ = await asyncio.wait([pending], timeout=0.5)
            if not done:
                pending.cancel()
                await asyncio.gather(pending, return_exceptions=True)
            assert done and not pending.result()
        assert not self.transport.is_connected and not hasattr(self.transport, 'notify')
        assert session.failure_stage == 'security v2 required'
        self.assert_cleared(session)

    async def test_v2_during_fragment_stops_writes(self):
        session = make_session()
        started = asyncio.Event()

        async def pause(*args, **kwargs):
            started.set()
            await asyncio.Event().wait()

        with patch.object(self.transport, 'write_gatt_char', side_effect=pause) as write:
            pending = asyncio.create_task(session.async_connect())
            await self.wait_started(started, pending)
            session.observe_fd50(V2)
            assert not await asyncio.wait_for(pending, 0.5)
            write.assert_awaited_once()
        assert session.failure_stage == 'security v2 required'
        assert not self.transport.is_connected
        self.assert_cleared(session)

    async def test_subscription_timeout_and_cancel(self):
        for cancel in (False, True):
            session = make_session()
            coordinator = self.coordinator(session)
            started = asyncio.Event()

            async def hang(uuid, callback):
                self.transport.notify = callback
                started.set()
                await asyncio.Event().wait()

            with patch.object(self.transport, 'start_notify', hang), patch.object(ble, '_REPLY_TIMEOUT', 0.03):
                task = asyncio.create_task(coordinator.async_one_shot_status())
                await self.wait_started(started, task)
                if cancel:
                    task.cancel()
                    with self.assertRaises(asyncio.CancelledError):
                        await task
                else:
                    await asyncio.wait_for(task, 0.5)
            assert coordinator.state['failure_stage'] == 'subscribe'
            assert not self.transport.is_connected and not self.transport.requests
            self.transport.notify(None, b'stale')
            self.transport.dropped(self.transport)
            self.assert_cleared(session)
            await coordinator.async_shutdown()

    async def test_cancel_at_connector_handoff(self):
        for swallow in (False, True):
            session = make_session()
            started = asyncio.Event()

            async def connect(**kwargs):
                client = await self.transport.connect(**kwargs)
                if swallow:
                    started.set()
                    try:
                        await asyncio.Event().wait()
                    except asyncio.CancelledError:
                        pass
                else:
                    asyncio.get_running_loop().call_soon(parent.cancel)
                return client

            with (self.subTest(swallow=swallow), patch.object(ble, 'establish_connection', connect),
                  patch.object(self.transport, 'disconnect', wraps=self.transport.disconnect) as close,
                  patch.object(self.transport, 'start_notify', wraps=self.transport.start_notify) as subscribe):
                parent = asyncio.create_task(session.async_connect())
                if swallow:
                    await self.wait_started(started, parent)
                    parent.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await parent
                close.assert_awaited_once()
                subscribe.assert_not_awaited()
                assert not self.transport.requests and not self.transport.pending
                assert not self.transport.is_connected and session.failure_stage == 'connect'
                self.assert_cleared(session)

    async def test_backend_swallows_cancellation_during_handshake(self):
        for stage in ('subscribe', 'device info', 'reauthentication'):
            session = make_session()
            self.transport = Transport()
            started = asyncio.Event()
            write = self.transport.write_gatt_char
            after_cancel = []

            async def swallow(*args, **kwargs):
                if stage == 'reauthentication' and not self.transport.requests:
                    return await write(*args, **kwargs)
                if started.is_set():
                    after_cancel.append(True)
                    raise ConnectionError
                started.set()
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError:
                    pass

            method = 'start_notify' if stage == 'subscribe' else 'write_gatt_char'
            with (self.subTest(stage=stage), patch.object(ble, 'establish_connection', self.transport.connect),
                  patch.object(self.transport, method, swallow),
                  patch.object(self.transport, 'disconnect', wraps=self.transport.disconnect) as close):
                parent = asyncio.create_task(session.async_connect())
                await self.wait_started(started, parent)
                parent.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await asyncio.wait_for(parent, 1)
                assert not after_cancel and session.failure_stage == stage
                close.assert_awaited_once()
                self.assert_cleared(session)

    async def test_installed_connector_does_not_retry_transient_failure(self):
        session = make_session()
        with (patch.object(ble, 'establish_connection', connector.establish_connection),
              patch.object(connector, 'IS_LINUX', False),
              patch.object(connector, '_has_valid_services_in_cache', return_value=False),
              patch.object(ble.BleakClientWithServiceCache, '__init__', return_value=None),
              patch.object(ble.BleakClientWithServiceCache, 'connect', side_effect=BrokenPipeError) as connect):
            assert not await session.async_connect()
            connect.assert_awaited_once()
        assert session.failure_stage == 'connect'
        self.assert_cleared(session)

    def v2_session(self):
        self.store = SimpleNamespace(devices={})
        session = make_session(store=self.store)
        target = VIRTUAL.decode()
        self.device = SimpleNamespace(id=target, uuid=UUID, product_id='0w6ulw3t', category='jtmspro',
                                      local_key='k'*16, sec_key='s'*16)
        manager = SimpleNamespace(device_map={target: self.device})
        entry = SimpleNamespace(entry_id='chosen', state='loaded', runtime_data=SimpleNamespace(manager=manager))
        session._hass = SimpleNamespace(config_entries=SimpleNamespace(async_entries=lambda domain: [entry]))
        session.observe_fd50(b'\x49\x0c\x00\x08' + b'x'*8)
        self.transport.keys = {14: hashlib.md5(b'k'*16 + b's'*16).digest(),
                               15: hashlib.md5(b'k'*16 + b's'*16 + b'random').digest()}
        self.transport.flag = 15
        self.transport.status = b'\x02'
        return session

    async def test_v2_missing_or_conflicting_keys_never_downgrade(self):
        for field, value in [('sec_key', None), ('sec_key','short'), ('uuid','x'*16),
                             ('sec_key', ' '*16), ('local_key', 'k'*15+'\n'),
                             ('local_key','z'*16), ('secKey','x'*16)]:
            session = self.v2_session()
            setattr(self.device,field,value)
            session.observe_fd50(b'\x49\x00\x00\x08'+b'x'*8)
            with patch.object(ble, 'establish_connection') as connect:
                assert not await session.async_connect()
                assert session.failure_stage == 'security v2 credentials'
                connect.assert_not_called()

    async def test_late_v2_retires_classic_session_and_schedules_one_refresh(self):
        session = make_session()
        assert await session.async_connect()
        header = b'\x49\x0c\x00\x08' + b'x'*8
        assert session.observe_fd50(header)
        self.assert_cleared(session)
        assert not session.observe_fd50(header)
        assert not await session.async_connect_single_attempt()
        assert session.failure_stage == 'security v2 credentials'
        assert not self.transport.is_connected

    async def test_v2_conflicting_or_stale_registration_never_connects(self):
        for conflict in (dict(uuid=UUID), dict(device_id=VIRTUAL.decode()),
                         dict(virtual_id=VIRTUAL.hex()), dict(address=MAC), None, 'replaced'):
            session = self.v2_session()
            if conflict is None:
                self.store.devices.clear()
            elif conflict == 'replaced':
                self.store.devices[MAC] = dict(session._record, tuya_entry_id='other')
            else:
                self.store.devices['02:00:00:00:00:02'] = conflict
            with self.subTest(conflict=conflict), patch.object(ble, 'establish_connection') as connect:
                assert not await session.async_connect_single_attempt()
                connect.assert_not_called()
                assert session.failure_stage == 'security v2 credentials'
                self.assert_cleared(session)

    async def test_v2_in_place_account_replacement_requires_new_session(self):
        session = self.v2_session()
        self.store.devices[MAC]['tuya_entry_id'] = 'other'
        entry, = session._hass.config_entries.async_entries('tuya')
        entry.entry_id = 'other'
        with patch.object(ble, 'establish_connection') as connect:
            assert not await session.async_connect()
            connect.assert_not_called()
        self.assert_cleared(session)

    async def test_v2_store_collision_during_connect_blocks_subscription(self):
        session = self.v2_session()

        async def collide(**kwargs):
            self.store.devices['02:00:00:00:00:02'] = dict(uuid=UUID)
            return await self.transport.connect(**kwargs)

        with (patch.object(ble, 'establish_connection', collide),
              patch.object(self.transport, 'start_notify') as subscribe):
            assert not await session.async_connect()
            subscribe.assert_not_called()
        assert not self.transport.is_connected
        self.assert_cleared(session)

    async def test_v2_store_collision_while_subscription_queued(self):
        session = self.v2_session()
        resolve = session._resolve_gatt_uuids

        def queue_collision():
            # Run after resolution, ahead of the scheduled subscription task.
            asyncio.get_running_loop().call_soon(
                self.store.devices.update, {'02:00:00:00:00:02': dict(uuid=UUID)}
            )
            return resolve()

        with (patch.object(session, '_resolve_gatt_uuids', queue_collision),
              patch.object(self.transport, 'start_notify') as subscribe,
              patch.object(self.transport, 'write_gatt_char') as write):
            assert not await session.async_connect()
            subscribe.assert_not_called()
            write.assert_not_called()
        assert session.failure_stage == 'security v2 credentials'
        assert not self.transport.is_connected
        self.assert_cleared(session)

    async def test_v2_store_collision_during_subscription_blocks_writes(self):
        session = self.v2_session()

        async def collide(uuid, callback):
            self.store.devices = {**self.store.devices, '02:00:00:00:00:02': dict(uuid=UUID)}

        with (patch.object(self.transport, 'start_notify', collide),
              patch.object(self.transport, 'write_gatt_char') as write):
            assert not await session.async_connect()
            write.assert_not_called()
        assert not self.transport.is_connected
        self.assert_cleared(session)

    async def test_v2_duplicate_account_never_connects(self):
        session = self.v2_session()
        entries = session._hass.config_entries
        duplicate = entries.async_entries('tuya') * 2
        entries.async_entries = lambda domain: duplicate
        with patch.object(ble, 'establish_connection') as connect:
            assert not await session.async_connect()
            assert session.failure_stage == 'security v2 credentials'
            connect.assert_not_called()

    async def test_v2_account_lost_during_subscription(self):
        session = self.v2_session()
        async def unload(uuid, callback):
            session._hass.config_entries.async_entries = lambda domain: []
            self.transport.started = asyncio.get_running_loop().time()
            self.transport.notify = callback
        with patch.object(self.transport, 'start_notify', unload):
            assert not await session.async_connect()
        assert self.transport.requests == [] and not self.transport.pending
        self.assert_cleared(session)
        assert not self.transport.is_connected

    async def test_v2_key_change_stops_remaining_fragments(self):
        session = self.v2_session()

        async def rotate(*args, **kwargs):
            self.device.sec_key = 't' * 16

        with patch.object(self.transport, 'write_gatt_char', side_effect=rotate) as write:
            assert not await session.async_connect()
            write.assert_awaited_once()
        self.assert_cleared(session)

    async def test_v2_cancel_during_pair(self):
        session = self.v2_session()
        write = self.transport.write_gatt_char
        started = asyncio.Event()

        async def pause(*args, **kwargs):
            if self.transport.requests:
                started.set()
                await asyncio.Event().wait()
            await write(*args, **kwargs)

        with patch.object(self.transport, 'write_gatt_char', pause):
            task = asyncio.create_task(session.async_connect())
            await self.wait_started(started, task)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        assert session.failure_stage == 'reauthentication'
        assert not self.transport.is_connected
        self.assert_cleared(session)

    async def test_v2_reconnect_and_report(self):
        session = self.v2_session()
        assert await session.async_connect() and session.authenticated
        assert self.transport.requests == [(CMD_DEVICE_INFO,14,b'\0\x14'),
                                           (CMD_PAIR,15,UUID.encode()+LOGIN+VIRTUAL)]
        seen = []
        session.set_dp_report_callback(seen.extend)
        data = bytes(5) + b'\x80\x00\x08\x02\x00\x01\x32'
        frame = wire.TuyaBleFrame(10,0,CMD_DP_REPORT_V4,data)
        for flag, key in [(5,hashlib.md5(LOGIN+b'random').digest()), (15,self.transport.keys[15])]:
            for part in wire.fragment(wire.encrypt_frame(key,flag,frame.to_bytes())):
                self.transport.notify(None,part)
            session._dispatch_dp_reports(await session._collect(0))
        assert len(seen) == 1
        await session.async_disconnect()
        assert not {14,15}.intersection(session._keys)
        self.assert_cleared(session)

    async def test_v2_requires_correlated_bound_reply(self):
        for field,value in [('status',b'\0'), ('status',b'\x02\0'), ('offset',-1), ('flag',14)]:
            session = self.v2_session()
            setattr(self.transport,field,value)
            assert not await session.async_connect()
            assert session.failure_stage == 'reauthentication'
            self.assert_cleared(session)
            assert not {14,15}.intersection(session._keys)
            self.transport = Transport()
            self.enterContext(patch.object(ble, 'establish_connection', self.transport.connect))

    async def test_bound_reconnect(self):
        session = make_session()
        assert await session.async_connect()
        assert session.authenticated and session.failure_stage is None
        assert self.transport.delay < 1
        assert self.transport.requests == [(CMD_DEVICE_INFO, SEC_LOGIN_KEY, b'\0\x14'),
                                           (CMD_PAIR, SEC_SESSION_KEY, UUID.encode() + LOGIN + VIRTUAL)]

    async def test_bad_ack(self):
        for field, value in [('status', b''), ('status', b'\x02'), ('status', b'\0extra'),
                             ('offset', -1), ('flag', SEC_LOGIN_KEY), ('info', bytes(12)),
                             ('info', INFO[:-1])]:
            with self.subTest(field=field, value=value), patch.object(self.transport, field, value):
                session = make_session()
                assert not await session.async_connect()
                assert session.failure_stage == ('device info' if field == 'info' else 'reauthentication')
                self.assert_cleared(session)

    async def test_expired_and_incomplete(self):
        for corrupt in (True, False):
            self.transport.corrupt_length = corrupt
            with patch.object(ble, '_REPLY_TIMEOUT', 0.4 if corrupt else 0.01):
                session = make_session()
                assert not await session.async_connect()
                assert session.failure_stage == 'device info'
                self.assert_cleared(session)

    async def test_old_callback_ignored(self):
        new_session = make_session()
        assert await new_session.async_connect()
        notify, drop = self.transport.notify, self.transport.dropped
        await new_session.async_disconnect()
        notify(None, b'stale')
        assert not new_session.authenticated
        assert not new_session._notif_buf
        assert await new_session.async_connect()  # even when the client object is reused
        notify(None, b'stale')
        drop(self.transport)
        assert new_session.authenticated and not new_session._notif_buf

    async def test_late_proxy(self):
        session = make_session(None)
        assert not await session.async_connect()
        assert session.failure_stage == 'discovery'
        assert not session.set_ble_device(SimpleNamespace(address='02:00:00:00:00:02'))
        assert session.set_ble_device(DEVICE)
        assert not session.set_ble_device(DEVICE)
        assert await session.async_connect_single_attempt()

    async def test_conflicting_record(self):
        session = make_session()
        session._record['device_id'] = 'different'
        assert not await session.async_connect()
        assert session.failure_stage == 'identity'
        assert not self.transport.requests

    async def test_wrong_characteristics(self):
        with patch.object(self.transport, 'get_characteristic', return_value=None):
            session = make_session()
            assert not await session.async_connect()
            assert session.failure_stage == 'characteristics'
            assert not self.transport.requests

    async def test_interrupted_handshake(self):
        session = make_session()
        async def interrupt(*args, **kwargs):
            await self.transport.disconnect()
            raise ConnectionError('sensitive fixture')

        with patch.object(self.transport, 'write_gatt_char', interrupt), self.assertLogs(ble.__name__) as logs:
            assert not await session.async_connect()
        assert 'sensitive fixture' not in str(logs.output) and MAC not in str(logs.output)
        assert session.failure_stage == 'device info'
        self.assert_cleared(session)

    async def test_cancelled_reauthentication(self):
        session = make_session()
        write = self.transport.write_gatt_char

        async def cancel(*args, **kwargs):
            if self.transport.requests:
                raise asyncio.CancelledError
            await write(*args, **kwargs)

        with patch.object(self.transport, 'write_gatt_char', cancel), self.assertRaises(asyncio.CancelledError):
            await session.async_connect()
        assert session.failure_stage == 'reauthentication'
        self.assert_cleared(session)

    def assert_cleared(self, session):
        assert not session.authenticated and not session.is_connected
        assert not session._notif_buf and session._session_key is None
        assert SEC_SESSION_KEY not in session._keys
        assert not {14, 15}.intersection(session._keys)

    async def test_disconnect_clears_session(self):
        session = make_session()
        assert await session.async_connect()
        self.transport.notify(None, b'pending')
        await self.transport.disconnect()
        self.assert_cleared(session)
        assert session.failure_stage == 'disconnect'

    async def test_disconnect_supersedes_reconnect_during_cleanup(self):
        session = make_session()
        session._client = self.transport
        self.transport.dropped = lambda source: None
        started, release = asyncio.Event(), asyncio.Event()

        async def pause(uuid):
            started.set()
            await release.wait()

        with patch.object(self.transport, 'stop_notify', pause), patch.object(
            ble, 'establish_connection', wraps=self.transport.connect
        ) as connect:
            pending = asyncio.create_task(session.async_connect())
            await started.wait()
            await session.async_disconnect()
            release.set()
            assert not await pending
            connect.assert_not_called()
        self.assert_cleared(session)

    async def test_legacy_concurrent_teardown(self):
        session = ble.TuyaBLELockSession(None, DEVICE, LOGIN, VIRTUAL, UUID)
        session._client = self.transport
        session.is_connected = True
        self.transport.dropped = session._on_disconnect
        started, release = asyncio.Event(), asyncio.Event()

        async def pause(uuid):
            started.set()
            await release.wait()

        with patch.object(self.transport, 'stop_notify', pause):
            closing = asyncio.create_task(session.async_disconnect())
            await started.wait()
            try:
                assert not session.is_connected and session._client is None
                replacement = Transport()
                session._client = replacement
                session.is_connected = True
            finally:
                release.set()
                await closing
        assert session.is_connected and session._client is replacement
        assert not self.transport.is_connected

    async def test_cancel_during_stop_notify(self):
        session = make_session()
        assert await session.async_connect()
        started = asyncio.Event()

        async def pause(uuid):
            started.set()
            await asyncio.Event().wait()

        with patch.object(self.transport, 'stop_notify', pause):
            closing = asyncio.create_task(session.async_disconnect())
            await started.wait()
            closing.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await asyncio.wait_for(closing, 1)
        assert not self.transport.is_connected
        self.assert_cleared(session)

    async def test_cancel_during_client_disconnect(self):
        session = ble.TuyaBLELockSession(None, DEVICE, LOGIN, VIRTUAL, UUID)
        session._client = self.transport
        session.is_connected = True
        self.transport.dropped = session._on_disconnect
        disconnect = self.transport.disconnect
        started, release = asyncio.Event(), asyncio.Event()

        async def pause():
            started.set()
            await release.wait()
            await disconnect()

        with patch.object(self.transport, 'disconnect', pause):
            closing = asyncio.create_task(session.async_disconnect())
            await started.wait()
            closing.cancel()
            await asyncio.sleep(0)  # a second shutdown request during cancellation cleanup
            closing.cancel()
            release.set()
            with self.assertRaises(asyncio.CancelledError):
                await closing
        assert not self.transport.is_connected and not session.is_connected

    def coordinator(self, session, mac=MAC):
        hass = SimpleNamespace(loop=asyncio.get_running_loop(), bus=Mock(),
                               config_entries=SimpleNamespace(async_unload_platforms=AsyncMock(return_value=True)))
        entry = SimpleNamespace(async_on_unload=Mock(), pref_disable_polling=True)
        return TuyaBLELockCoordinator(hass, entry, mac, 'fixture', {}, None, session, session._profile)

    async def test_stalled_teardown_does_not_block_hub(self):
        first, second = make_session(), make_session()
        assert await first.async_connect()
        healthy = Transport()
        second._client = healthy
        second.is_connected = True
        healthy.dropped = lambda source: None
        started, release = [], asyncio.Event()

        async def stall(*args):
            self.assert_cleared(first)
            started.append('stop' if args else 'disconnect')
            try:
                await release.wait()
            except asyncio.CancelledError:
                await release.wait()  # the backend can ignore cancellation

        first._client.stop_notify = first._client.disconnect = stall
        a, b = self.coordinator(first), self.coordinator(second, '02:00:00:00:00:02')
        entry = SimpleNamespace(runtime_data=SimpleNamespace(coordinators={a.mac: a, b.mac: b}, platforms=[]))
        with patch.object(ble, '_CLOSE_TIMEOUT', 0.02):
            unload = asyncio.create_task(async_unload_entry(a.hass, entry))
            try:
                done, _ = await asyncio.wait([unload], timeout=0.5)
                assert done and unload.result()
                assert started == ['stop', 'disconnect'] and not healthy.is_connected
                self.assert_cleared(first)
            finally:
                release.set()
                unload.cancel()
                await asyncio.gather(unload, return_exceptions=True)

    def report_parts(self):
        data = bytes(5) + b'\x80\x00\x08\x02\x00\x01\x32'
        frame = wire.TuyaBleFrame(10, 0, CMD_DP_REPORT_V4, data)
        return wire.fragment(wire.encrypt_frame(self.transport.keys[SEC_SESSION_KEY],
                                                SEC_SESSION_KEY, frame.to_bytes()))

    async def test_report_crosses_collection_and_listener_drains(self):
        session = make_session()
        assert await session.async_connect()
        coordinator = self.coordinator(session)
        parts = self.report_parts()
        self.transport.notify(None, parts[0])
        assert not await session._collect(0)
        remaining = iter(parts[1:])

        async def tick(delay):
            part = next(remaining, None)
            if part is None:
                await session.async_disconnect()
            else:
                self.transport.notify(None, part)

        with patch.object(coordinator_module, 'asyncio', SimpleNamespace(sleep=tick)):
            await coordinator._notification_listener()
        assert coordinator.state['battery_percent'] == 50
        await coordinator.async_shutdown()

    async def test_incomplete_reports_expire_and_cannot_cross_generations(self):
        session = make_session()
        assert await session.async_connect()
        parts = self.report_parts()
        for reconnect in (False, True):
            with patch.object(ble, '_REPORT_TIMEOUT', 10 if reconnect else 0.01):
                self.transport.notify(None, parts[0])
                assert not await session._collect(0)
                if reconnect:
                    await session.async_disconnect()
                    assert await session.async_connect()
                else:
                    await asyncio.sleep(0.02)
                for part in parts[1:]:
                    self.transport.notify(None, part)
                assert not await session._collect(0)
        for part in parts:
            self.transport.notify(None, part)
        assert len(await session._collect(0)) == 1

    async def test_unsupported_control(self):
        transport = self.transport
        session = make_session()
        with self.assertRaises(ConnectionError):
            await session.async_control('lock')
        assert not transport.requests
        assert await session.async_connect()
        # A classic session without the imported key pair stays read-only.
        with self.assertRaises(ConnectionError):
            await session.async_control('lock')
        assert transport.command_count == 0
        assert len(transport.requests) == 2 and not transport.pending
