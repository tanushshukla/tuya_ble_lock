"""Offline B208APRO and H01 manual Lock contract. No transport or grant supplied."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import ClassVar

from .dispatch import _generation

# Independently confirmed DP46 schemas; monitor eligibility alone is insufficient.
_MANUAL_LOCK_PRODUCTS = ('0w6ulw3t', 'wzgi63aj')


@dataclass(frozen=True, eq=False)
class Request:
    """Identity is local to one exchange; no wire identifier is implied."""

    generation: int
    dp: ClassVar[int] = 46
    dp_type: ClassVar[str] = 'bool'
    value: ClassVar[bool] = True


@dataclass(frozen=True)
class Response:
    """Decoded candidate; the exchange must independently establish attribution."""

    request: Request
    generation: int
    dp: int
    dp_type: str
    value: bool
    kind: str


class ManualLock:
    def __init__(self, product: str, session,
                 exchange: Callable[[Request], Awaitable[tuple[Response, ...]]]):
        self._product = product
        self._session = session
        self._exchange = exchange

    def _current(self) -> int | None:
        product = getattr(self._session, 'product_id', None)
        if (type(product) is str and product == self._product
                and self._session.is_connected is True and self._session.authenticated is True):
            return _generation(self._session)
        return None

    async def async_control(self, action: str) -> bool | None:
        """Called under Dispatcher guards; only a definitive reply yields a bool."""
        if (type(self._product) is not str or self._product not in _MANUAL_LOCK_PRODUCTS
                or type(action) is not str or action != 'lock'):
            return False
        generation = self._current()
        if generation is None:
            return False

        request = Request(generation)
        replies = await self._exchange(request)
        if self._current() != generation or type(replies) is not tuple or len(replies) != 1:
            return None
        reply = replies[0]
        if (type(reply) is not Response or reply.request is not request
                or type(reply.generation) is not int or reply.generation != generation
                or type(reply.kind) is not str or reply.kind != 'response'
                or type(reply.dp) is not int or reply.dp != request.dp
                or type(reply.dp_type) is not str or reply.dp_type != request.dp_type
                or type(reply.value) is not bool):
            return None
        return reply.value
