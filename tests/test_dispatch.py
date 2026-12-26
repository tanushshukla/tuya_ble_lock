"""Offline single-dispatch tests with a simulated session."""

import asyncio
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest

from custom_components.tuya_ble_lock.coordinator import TuyaBLELockCoordinator
from custom_components.tuya_ble_lock.device_profiles import _load_profile_sync
from custom_components.tuya_ble_lock import dispatch
from custom_components.tuya_ble_lock.control import ControlKey

MAC = '02:00:00:00:00:01'


def confirmed(c, action):
    return c.dispatcher.async_request(action, authorize=lambda: True)


def test_timeout_after_handoff(monkeypatch):
    monkeypatch.setattr(dispatch, 'ACK_TIMEOUT_S', 0.02)

    async def run():
        c, ble, cloud = monitor()
        fallback = cloud.async_control = AsyncMock()
        ble.release.clear()  # No response or adapter timeout.
        outcome = await asyncio.wait_for(confirmed(c, 'lock'), 1)
        assert outcome == 'uncertain' and fallback.await_count == 0
        assert c.state['command_outcome'] == 'uncertain'
        assert not c._op_lock.locked()
        assert ble.calls == 1
    asyncio.run(run())


def test_disconnect_before_acknowledgement():
    async def run():
        c, ble, cloud = monitor()
        ble.release.clear()
        active = asyncio.create_task(confirmed(c, 'unlock'))
        await asyncio.wait_for(ble.started.wait(), 1)
        ble.is_connected = ble.authenticated = False
        ble.result = None
        ble.release.set()
        assert await active == 'uncertain'
        assert (ble.calls, cloud.calls) == (1, 0)
    asyncio.run(run())


class Route:
    def __init__(self, name):
        self.name = name
        self.connection_generation = 0
        self.actions = []
        self.grants = {'lock', 'unlock'}
        self.can_persist = True
        self.async_connect = AsyncMock(return_value=False)
        self.authenticated = self.available = self.is_connected = True
        self._capabilities = self
        self.failure_stage = None
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.release.set()
        self.result = True
        self.set_dp_report_callback = Mock()
        self.async_disconnect = AsyncMock()
        self.async_connect_single_attempt = AsyncMock(return_value=False)
        self._collect = AsyncMock(return_value=[])
        self._dispatch_dp_reports = Mock()
        self.async_send_dp_raw = AsyncMock()

    @property
    def calls(self):
        return len(self.actions)

    def allows(self, route, action):
        return route == self.name and action in self.grants

    def _allowed(self, action):
        return self.allows('tuya', action)

    async def async_control(self, action, key=None):
        self.actions.append(action)
        self.started.set()
        await self.release.wait()
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


class Keys:
    async_refresh = AsyncMock(return_value=False)

    def available(self, mac, device_id):
        return True

    def get(self, mac, device_id):
        return ControlKey(1, b'12345678')


def monitor(mac=MAC, product='0w6ulw3t'):
    loop = asyncio.get_running_loop()
    hass = NS(loop=loop, bus=Mock(), async_create_task=loop.create_task)
    ble, cloud = Route('ble'), Route('tuya')
    ble.product_id = product
    entry = NS(data={}, async_on_unload=Mock(), pref_disable_polling=True,
               async_create_background_task=lambda hass, coro, name: loop.create_task(coro),
               runtime_data=NS(sharing={mac: cloud}, control=Keys()))
    c = TuyaBLELockCoordinator(hass, entry, mac, 'fixture', {'product_id': product},
                               None, ble, _load_profile_sync(product))
    return c, ble, cloud


def test_cancel_after_handoff():
    async def run():
        c, ble, cloud = monitor()
        ble.release.clear()
        active = asyncio.create_task(confirmed(c, 'unlock'))
        await asyncio.wait_for(ble.started.wait(), 1)
        active.cancel()
        with pytest.raises(asyncio.CancelledError):
            await active
        assert c.state['command_outcome'] == 'uncertain'
        assert (ble.calls, cloud.calls) == (1, 0)
    asyncio.run(run())


@pytest.mark.parametrize('cancel', [False, True])
def test_queued_idle_expiry_during_ble_dispatch(cancel):
    async def run():
        c, ble, cloud = monitor()
        c._reset_idle_timer()
        old = c._idle_timer
        ble.release.clear()
        active = asyncio.create_task(confirmed(c, 'unlock'))
        # Fire the deadline now: its task runs after dispatch has taken the lock.
        old._run()
        await asyncio.wait_for(ble.started.wait(), 1)
        ble.async_disconnect.assert_not_awaited()
        if cancel:
            active.cancel()
            with pytest.raises(asyncio.CancelledError):
                await active
            assert c.state['command_outcome'] == 'uncertain'
        else:
            ble.release.set()
            assert await active == 'accepted'
        await asyncio.sleep(0)
        assert old.cancelled()
        fresh = c._idle_timer
        assert fresh is not old and not fresh.cancelled()
        ble.async_disconnect.assert_not_awaited()
        assert (ble.calls, cloud.calls) == (1, 0)
        # A current expiry still disconnects, exclusively with other work.
        async with c._op_lock:
            fresh._run()
            await asyncio.sleep(0)
            ble.async_disconnect.assert_not_awaited()
        await asyncio.sleep(0)
        ble.async_disconnect.assert_awaited_once()
        fresh.cancel()
        await c.async_shutdown()
    asyncio.run(run())


def test_idle_expiry_during_shutdown():
    async def run():
        c, ble, cloud = monitor()
        c._reset_idle_timer()
        old = c._idle_timer
        ble.release.clear()
        active = asyncio.create_task(confirmed(c, 'lock'))
        old._run()
        await asyncio.wait_for(ble.started.wait(), 1)
        shutdown = asyncio.create_task(c.async_shutdown())
        await asyncio.sleep(0)
        ble.release.set()
        await asyncio.gather(active, shutdown)
        ble.async_disconnect.assert_awaited_once()
        assert c._idle_timer is None or c._idle_timer.cancelled()
        assert (ble.calls, cloud.calls) == (1, 0)
    asyncio.run(run())


@pytest.mark.parametrize('failure', [TimeoutError(), ConnectionError(), None, 1])
def test_timeout_after_send(failure):
    async def run():
        c, ble, cloud = monitor()
        ble.result = failure
        assert await confirmed(c, 'lock') == 'uncertain'
        assert (ble.calls, cloud.calls) == (1, 0)
    asyncio.run(run())


def test_requests_take_turns(monkeypatch):
    async def run():
        c, ble, cloud = monitor()
        ble.release.clear()
        active = asyncio.create_task(confirmed(c, 'unlock'))
        await asyncio.wait_for(ble.started.wait(), 1)
        queued = asyncio.create_task(confirmed(c, 'lock'))
        await asyncio.sleep(0.01)
        assert ble.actions == ['unlock']
        ble.release.set()
        assert await asyncio.gather(active, queued) == ['accepted', 'accepted']
        assert ble.actions == ['unlock', 'lock']
        monkeypatch.setattr(dispatch, 'BUSY_TIMEOUT_S', 0.01)
        async with c._op_lock:
            assert await confirmed(c, 'lock') == 'rejected' and 'busy' in c.dispatcher.reason
        shutdown = asyncio.create_task(c.async_shutdown())
        await shutdown
        assert await confirmed(c, 'unlock') == 'rejected'
        assert (ble.calls, cloud.calls) == (2, 0)
    asyncio.run(run())


@pytest.mark.parametrize('case', ['no_import', 'withdrawn', 'unauthorized', 'unknown'])
def test_nothing_sent_without_keys_and_permission(case):
    async def run():
        c, ble, cloud = monitor()
        allowed = case != 'unauthorized'
        if case == 'no_import':
            ble.can_persist = False
        if case == 'withdrawn':
            async def connect():
                ble.can_persist = False
                return True
            ble.authenticated, ble.async_connect = False, connect
        action = 'toggle' if case == 'unknown' else 'unlock'
        assert c.dispatcher.eligible(action) is (case in ('withdrawn', 'unauthorized'))
        assert await c.dispatcher.async_request(action, authorize=lambda: allowed) == 'rejected'
        assert c.dispatcher.reason and (ble.calls, cloud.calls) == (0, 0)
        await c.async_shutdown()
    asyncio.run(run())


def test_cancelled_connection_sent_nothing():
    async def run():
        c, ble, cloud = monitor()
        assert await confirmed(c, 'lock') == 'accepted'
        ble.authenticated = False
        ble.async_connect = asyncio.Event().wait
        active = asyncio.create_task(confirmed(c, 'lock'))
        await asyncio.sleep(0.01)
        active.cancel()
        with pytest.raises(asyncio.CancelledError):
            await active
        assert c.state['command_outcome'] == 'rejected'
        assert ble.calls == 1 and not c._op_lock.locked()
        await c.async_shutdown()
    asyncio.run(run())


def test_no_replay_after_restart():
    async def run():
        c, ble, cloud = monitor()
        ble.result = TimeoutError()
        assert await confirmed(c, 'unlock') == 'uncertain'
        await c.async_shutdown()
        fresh, local, remote = monitor()
        await fresh.async_one_shot_status()
        assert fresh.state['command_outcome'] is None
        assert (ble.calls, cloud.calls, local.calls, remote.calls) == (1, 0, 0, 0)
    asyncio.run(run())


def test_two_locks_isolated():
    async def run():
        c, ble, cloud = monitor()
        other, local, remote = monitor('02:00:00:00:00:02')
        ble.release.clear()
        active = asyncio.create_task(confirmed(c, 'lock'))
        await asyncio.wait_for(ble.started.wait(), 1)
        await asyncio.wait_for(confirmed(other, 'unlock'), 1)
        ble.release.set()
        await active
        assert (ble.actions, local.actions) == (['lock'], ['unlock'])
        assert cloud.calls == remote.calls == 0
    asyncio.run(run())


def test_refresh_never_commands():
    async def run():
        c, ble, cloud = monitor()
        c._profile = {**c.profile, 'entities': {'battery_sensor': {
            'trigger_dp': 1, 'trigger_payload': '00'}}}
        await c.async_refresh()
        ble.async_send_dp_raw.assert_not_awaited()
        assert (ble.calls, cloud.calls) == (0, 0)
        await c.async_shutdown()
    asyncio.run(run())


