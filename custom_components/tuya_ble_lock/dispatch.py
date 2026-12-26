"""One confirmed monitor request, at most one transport handoff."""

import asyncio

from . import authorization

ACK_TIMEOUT_S = 10.0


def _binding(coordinator) -> dict | None:
    """No verified live vendor account/registration/grant resolver exists yet."""
    return None


def _generation(route) -> int | None:
    """Control adapters must advance this counter on every loss of continuity."""
    value = getattr(route, 'connection_generation', None)
    return value if type(value) is int and value >= 0 else None


class Dispatcher:
    def __init__(self, coordinator):
        self._coordinator = coordinator

    def binding(self):
        return _binding(self._coordinator)

    def _route(self, action: str, binding):
        c = self._coordinator
        if c._stopping or action not in ('lock', 'unlock') or not binding:
            return None
        product = c.profile['product_id']
        ble = c._session
        # A conflicting target invalidates both routes, even when BLE is offline.
        session_product = getattr(ble, 'product_id', None)
        if type(session_product) is not str or session_product != product:
            return None
        if ble.authenticated and authorization.allowed(product, action, 'ble', binding):
            if (generation := _generation(ble)) is not None:
                return ble, generation
        cloud = c._entry.runtime_data.sharing.get(c.mac)
        if cloud is not None and cloud.available and authorization.allowed(product, action, 'tuya', binding):
            if (generation := _generation(cloud)) is not None:
                return cloud, generation
        return None

    def eligible(self, action: str) -> bool:
        return self._route(action, self.binding()) is not None

    async def async_request(self, action: str, *, authorize=None) -> str:
        def select():
            binding = self.binding()
            if not binding or authorize(binding) is not True:
                return None
            return self._route(action, binding)

        return await self._async_guarded(select, lambda route: route.async_control(action), authorize)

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
