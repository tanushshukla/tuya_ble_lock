"""One request at a time per lock, and never a second try after an unclear answer."""

import asyncio
import logging

from .control import Refused, StaleControlKey

_LOGGER = logging.getLogger(__name__)

ACK_TIMEOUT_S = 10.0
BUSY_TIMEOUT_S = 20.0
CONNECT_TIMEOUT_S = 45.0
CONNECT_ATTEMPTS = 3


def _binding(coordinator) -> dict | None:
    """Credential changes only: no verified vendor grant resolver exists yet."""
    return None


def _generation(route) -> int | None:
    """Control adapters must advance this counter on every loss of continuity."""
    value = getattr(route, 'connection_generation', None)
    return value if type(value) is int and value >= 0 else None


class Dispatcher:
    def __init__(self, coordinator):
        self._coordinator = coordinator
        self._sent = False
        self.reason: str | None = None

    def binding(self):
        return _binding(self._coordinator)

    def eligible(self, action: str) -> bool:
        """The owner imported this lock's keys. It may still be asleep or out of range."""
        c = self._coordinator
        if c._stopping or action not in ('lock', 'unlock', 'set') or not c._session.can_persist:
            return False
        return action != 'unlock' or c.control_keys.available(c.mac, c.device_id)

    async def async_request(self, action: str, *, authorize=None, change=None) -> str:
        """Wait for a turn, connect if needed, then send at most one accepted command."""
        c = self._coordinator
        outcome = 'rejected'
        try:
            if not self.eligible(action):
                self.reason = 'Bluetooth keys or the unlock code are missing for this lock'
                return outcome
            try:
                async with asyncio.timeout(BUSY_TIMEOUT_S):
                    await c._op_lock.acquire()
            except TimeoutError:
                self.reason = 'The lock is busy with another request'
                return outcome
            self._sent, self.reason = False, None
            try:
                key = change
                if action == 'unlock':
                    key = c.control_key
                    if key is None:
                        await c.async_refresh_control_key()
                        key = c.control_key
                    if key is None:
                        self.reason = 'No unlock code yet. Unlock once in Smart Life, then try again'
                        return outcome
                if not await self._connected():
                    self.reason = 'The lock did not answer over Bluetooth. Close Smart Life and try again'
                    return outcome
                try:
                    outcome = await self._send(action, key, authorize)
                except StaleControlKey:
                    # The lock refused the code and stayed put. A newer pairing replaced it.
                    refused = 'The lock refused the unlock code. Unlock once in Smart Life, then try again'
                    self.reason = refused
                    if await c.async_refresh_control_key() and await self._connected():
                        try:
                            outcome = await self._send(action, c.control_key, authorize)
                        except StaleControlKey:
                            self.reason = refused
                return outcome
            except asyncio.CancelledError:
                if self._sent:
                    outcome = 'uncertain'
                raise
            finally:
                if c._session.is_connected:
                    c._reset_idle_timer()
                c._op_lock.release()
        finally:
            c.record_command_outcome(outcome)

    async def _connected(self) -> bool:
        """Locks sleep between advertisements. Nothing has been sent yet, so retry."""
        c = self._coordinator
        try:
            async with asyncio.timeout(CONNECT_TIMEOUT_S):
                for attempt in range(CONNECT_ATTEMPTS):
                    if c._stopping:
                        return False
                    if c._session.authenticated or await c._session.async_connect():
                        return True
                    await asyncio.sleep(0.5)
        except TimeoutError:
            pass
        finally:
            c._publish_transport(contact=True)
        return False

    async def _send(self, action, key, authorize) -> str:
        c = self._coordinator
        if not self.eligible(action) or (authorize is not None and authorize() is not True):
            self.reason = 'This request is no longer valid'
            return 'rejected'
        self.reason = None
        self._sent = True
        try:
            async with asyncio.timeout(ACK_TIMEOUT_S):
                confirmed = await c._session.async_control(action, key)
        except StaleControlKey:
            self._sent = False
            raise
        except Refused as exc:
            self.reason = str(exc)
            return 'rejected'
        except Exception as exc:
            _LOGGER.debug('Command interrupted: %s', type(exc).__name__)
            confirmed = None
        if confirmed is True:
            return 'accepted'
        self.reason = ('The lock did not confirm the new setting. Check it in Smart Life' if action == 'set'
                       else 'The lock did not confirm. Check the door before trying again')
        return 'uncertain'

    async def _async_guarded(self, select, send, authorize, *, readback=None) -> str:
        """Select an authorized route under the operation lock; send once and verify in place."""
        c = self._coordinator
        outcome = 'rejected'
        try:
            if authorize is None or c._stopping or c._op_lock.locked():
                return outcome
            # Even an unlocked asyncio.Lock may have an earlier waiter waking.
            # Acquire only if this can finish without yielding to the loop.
            try:
                async with asyncio.timeout(0):
                    await c._op_lock.acquire()
            except TimeoutError:
                return outcome
            try:
                try:
                    selected = select()
                except Exception:
                    return outcome
                if selected is None:
                    return outcome
                route, generation = selected
                local = route is c._session

                def continuous():
                    if loop.time() >= deadline or _generation(route) != generation:
                        return False
                    if local:
                        if route is not c._session or not route.is_connected or not route.authenticated:
                            return False
                    elif route is not c._entry.runtime_data.sharing.get(c.mac) or not route.available:
                        return False
                    return authorize(self.binding()) is True

                outcome = 'uncertain'
                try:
                    # Adapters must propagate cancellation and never retry a handoff.
                    loop = asyncio.get_running_loop()
                    deadline = loop.time() + ACK_TIMEOUT_S
                    async with asyncio.timeout_at(deadline):
                        acknowledged = await send(route)
                        if not continuous():
                            return outcome
                        if acknowledged is True and readback is not None:
                            verified = await readback(route)
                            if not continuous() or verified is not True:
                                return outcome
                except Exception:
                    # No retry, alternate route, or disclosure of transport details.
                    return outcome
                finally:
                    # Renew before releasing the lock, including on cancellation.
                    if route is c._session and route.is_connected:
                        c._reset_idle_timer()
                if acknowledged is True:
                    outcome = 'accepted'
                elif acknowledged is False:
                    outcome = 'rejected'
                return outcome
            finally:
                c._op_lock.release()
        finally:
            # Includes cancellation, which must propagate to the caller.
            c.record_command_outcome(outcome)
