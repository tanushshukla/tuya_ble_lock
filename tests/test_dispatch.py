"""Offline single-dispatch tests with synthetic directional grants."""

import asyncio
from dataclasses import replace
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest

from custom_components.tuya_ble_lock.coordinator import TuyaBLELockCoordinator
from custom_components.tuya_ble_lock.device_profiles import _load_profile_sync
from custom_components.tuya_ble_lock import authorization, dispatch

MAC = '02:00:00:00:00:01'


@pytest.fixture(autouse=True)
def synthetic_routes(monkeypatch):
    monkeypatch.setattr(dispatch, '_binding', lambda c: dict(
        product_id=c.profile['product_id'], account_stamp='fixture', registration=c.mac,
        grant={'ble': c._session.grants, 'tuya': c._entry.runtime_data.sharing[c.mac].grants}))
    monkeypatch.setattr(authorization, '_VERIFIERS', {
        ('0w6ulw3t', action, route): lambda b, a=action, r=route: a in b['grant'][r]
        for action in ('lock', 'unlock') for route in ('ble', 'tuya')})


def confirmed(c, action):
    return c.dispatcher.async_request(action, authorize=lambda binding: True)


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
        ble.release.set()
        assert await active == 'uncertain'
        assert (ble.calls, cloud.calls) == (1, 0)
    asyncio.run(run())


@pytest.mark.parametrize('transport', ['ble', 'tuya'])
def test_reconnect_before_acknowledgement(transport):
    async def run():
        c, ble, cloud = monitor()
        ble.authenticated = transport == 'ble'
        route = ble if ble.authenticated else cloud
        route.release.clear()
        active = asyncio.create_task(confirmed(c, 'unlock'))
        await asyncio.wait_for(route.started.wait(), 1)
        route.is_connected = route.authenticated = route.available = False
        route.connection_generation += 1
        route.is_connected = route.authenticated = route.available = True
        route.release.set()
        assert await active == 'uncertain'
        assert c.state['command_outcome'] == 'uncertain'
        assert route.calls == 1 and ble.calls + cloud.calls == 1
        assert not c._op_lock.locked()
    asyncio.run(run())


def test_missing_connection_generation_denies_dispatch():
    async def run():
        c, ble, cloud = monitor()
        del ble.connection_generation, cloud.connection_generation
        assert not c.dispatcher.eligible('lock')
        assert await confirmed(c, 'lock') == 'rejected'
        assert ble.calls == cloud.calls == 0
    asyncio.run(run())


def test_handoff_rechecks_grant():
    async def run():
        c, ble, cloud = monitor()
        assert c.dispatcher.eligible('unlock')
        ble.grants.remove('unlock')
        cloud.grants.remove('unlock')
        assert await confirmed(c, 'unlock') == 'rejected'
        assert await c.dispatcher.async_request('lock') == 'rejected'
        assert ble.calls == cloud.calls == 0
    asyncio.run(run())


class Route:
    def __init__(self, name):
        self.name = name
        self.connection_generation = 0
        self.actions = []
        self.grants = {'lock', 'unlock'}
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

    async def async_control(self, action):
        self.actions.append(action)
        self.started.set()
        await self.release.wait()
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


def monitor(mac=MAC, product='0w6ulw3t'):
    loop = asyncio.get_running_loop()
    hass = NS(loop=loop, bus=Mock(), async_create_task=loop.create_task)
    ble, cloud = Route('ble'), Route('tuya')
    ble.product_id = product
    entry = NS(async_on_unload=Mock(), pref_disable_polling=True,
               async_create_background_task=lambda hass, coro, name: loop.create_task(coro),
               runtime_data=NS(sharing={mac: cloud}))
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


def test_cloud_preselected():
    async def run():
        c, ble, cloud = monitor()
        ble.authenticated = False
        c._reset_idle_timer()
        deadline = c._idle_timer
        assert await confirmed(c, 'unlock') == 'accepted'
        assert c._idle_timer is deadline and not deadline.cancelled()
        assert (ble.calls, cloud.calls) == (0, 1)
        assert cloud.actions == ['unlock']
        cloud.available = False
        assert await confirmed(c, 'lock') == 'rejected'
        assert await confirmed(c, 'toggle') == 'rejected'
        assert (ble.calls, cloud.calls) == (0, 1)
        await c.async_shutdown()
    asyncio.run(run())


def test_busy_rejected():
    async def run():
        c, ble, cloud = monitor()
        ble.release.clear()
        active = asyncio.create_task(confirmed(c, 'lock'))
        await asyncio.wait_for(ble.started.wait(), 1)
        assert await asyncio.wait_for(confirmed(c, 'unlock'), 1) == 'rejected'
        shutdown = asyncio.create_task(c.async_shutdown())
        await asyncio.sleep(0)
        assert not shutdown.done()
        ble.release.set()
        await asyncio.gather(active, shutdown)
        assert await confirmed(c, 'unlock') == 'rejected'
        assert (ble.calls, cloud.calls) == (1, 0)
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


@pytest.mark.parametrize('product, other', [('0w6ulw3t', 'wzgi63aj'), ('wzgi63aj', '0w6ulw3t')])
@pytest.mark.parametrize('authenticated', [True, False])
def test_cross_product_session_rejects_both_routes(monkeypatch, product, other, authenticated):
    from custom_components.tuya_ble_lock.manual_lock import ManualLock, Response

    async def run():
        c, ble, cloud = monitor(product=product)
        for route in ('ble', 'tuya'):
            monkeypatch.setitem(authorization._VERIFIERS, (product, 'lock', route), lambda b: True)
        ble.product_id = other
        ble.authenticated = authenticated
        requests = []

        async def exchange(request):
            requests.append(request)
            return (Response(request, 0, 46, 'bool', True, 'response'),)

        ble.async_control = ManualLock(other, ble, exchange).async_control
        outcome = await confirmed(c, 'lock')
        assert (outcome, len(requests), cloud.calls) == ('rejected', 0, 0)
        assert not c.dispatcher.eligible('lock')
        await c.async_shutdown()

    asyncio.run(run())


@pytest.mark.parametrize('product, other', [('0w6ulw3t', 'wzgi63aj'), ('wzgi63aj', '0w6ulw3t')])
@pytest.mark.parametrize('case, expected', [
    ('success', 'accepted'), ('failure', 'rejected'),
    ('denied', 'rejected'), ('unconfirmed', 'rejected'),
    ('offline', 'uncertain'),  # Dispatcher loses continuity even though exchange was skipped.
    ('unlock', 'rejected'), ('wrong_adapter', 'rejected'), ('foreign', 'rejected'),
    ('wrong_binding', 'rejected'), ('missing_product', 'rejected'),
    *[(case, 'uncertain') for case in (
        'missing', 'presence', 'report', 'history', 'unmatched', 'duplicate',
        'conflict', 'wrong_dp', 'wrong_type', 'numeric', 'empty', 'reconnect',
        'disconnected', 'timeout', 'revoked', 'stale_generation',
        'product_changed', 'bool_generation', 'float_dp', 'numeric_zero', 'list',
    )],
])
def test_manual_lock_contract(monkeypatch, product, other, case, expected):
    from custom_components.tuya_ble_lock.manual_lock import ManualLock, Response

    async def run():
        c, ble, cloud = monitor(product=product)
        for action in ('lock', 'unlock'):
            monkeypatch.setitem(authorization._VERIFIERS, (product, action, 'ble'),
                                lambda b, a=action: a in b['grant']['ble'])
        if case == 'wrong_binding':
            binding = c.dispatcher.binding()
            monkeypatch.setattr(dispatch, '_binding', lambda c: dict(binding, product_id=other))
        before = c.state.copy()
        requests = []

        async def exchange(request):
            requests.append(request)
            if case == 'timeout':
                raise TimeoutError
            if case == 'reconnect':
                ble.connection_generation += 1
            if case == 'disconnected':
                ble.is_connected = False
            if case == 'product_changed':
                ble.product_id = other
            reply = Response(request, 0, 46, 'bool', case != 'failure', 'response')
            return {
                'missing': (), 'presence': True, 'report': ({46: True},),
                'history': (replace(reply, kind='history'),),
                'unmatched': (replace(reply, request=replace(request)),),
                'duplicate': (reply, reply),
                'conflict': (reply, replace(reply, value=False)),
                'wrong_dp': (replace(reply, dp=47),),
                'wrong_type': (replace(reply, dp_type='enum'),),
                'numeric': (replace(reply, value=1),),
                'empty': (replace(reply, value=None),),
                'stale_generation': (replace(reply, generation=1),),
                'bool_generation': (replace(reply, generation=False),),
                'float_dp': (replace(reply, dp=46.0),),
                'numeric_zero': (replace(reply, value=0),),
                'list': [reply],
            }.get(case, (reply,))

        if case == 'denied':
            ble.grants.clear()
            cloud.grants.clear()
        if case == 'offline':
            ble.is_connected = False
        adapter_product = other if case == 'wrong_adapter' else product
        if case == 'foreign':
            adapter_product = ble.product_id = 'unknown'
        if case == 'missing_product':
            del ble.product_id
        ble.async_control = ManualLock(adapter_product, ble, exchange).async_control
        action = 'unlock' if case == 'unlock' else 'lock'

        def authorize(binding):
            return case != 'unconfirmed' and not (case == 'revoked' and requests)

        assert await c.dispatcher.async_request(action, authorize=authorize) == expected
        assert c.state == {**before, 'command_outcome': expected}
        assert cloud.calls == 0
        if (expected == 'rejected' and case != 'failure') or case == 'offline':
            assert not requests
        else:
            request, = requests
            assert (request.dp, request.dp_type) == (46, 'bool')
            assert request.value is True
        await c.async_shutdown()

    asyncio.run(run())
