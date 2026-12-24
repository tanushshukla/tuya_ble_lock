"""One explicit B208APRO request, at most one transport handoff."""

import asyncio


class Dispatcher:
    def __init__(self, coordinator):
        self._coordinator = coordinator

    def _route(self, action: str):
        c = self._coordinator
        if c._stopping or action not in ('lock', 'unlock'):
            return None
        ble = c._session
        if ble.authenticated and ble._capabilities.allows('ble', action):
            return ble
        cloud = c._entry.runtime_data.sharing.get(c.mac)
        if cloud is not None and cloud.available and cloud._allowed(action):
            return cloud
        return None

    def eligible(self, action: str) -> bool:
        return self._route(action) is not None

    async def async_request(self, action: str) -> str:
        c = self._coordinator
        outcome = 'rejected'
        try:
            if c._stopping or c._op_lock.locked():
                return outcome
            # Even an unlocked asyncio.Lock may have an earlier waiter waking.
            # Acquire only if this can finish without yielding to the loop.
            try:
                async with asyncio.timeout(0):
                    await c._op_lock.acquire()
            except TimeoutError:
                return outcome
            try:
                route = self._route(action)
                if route is None:
                    return outcome
                outcome = 'uncertain'
                try:
                    acknowledged = await route.async_control(action)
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
