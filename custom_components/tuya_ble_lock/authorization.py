"""Fail closed until a product-specific operation has a trusted verifier."""

from collections.abc import Callable, Mapping
from types import MappingProxyType

from .capabilities import MANAGEMENT_ACTIONS, MANAGEMENT_ROUTES
from .device_profiles import MONITOR_PRODUCTS


# Each verifier must independently check the live account, registration and
# unexpired vendor grant for its exact (product, action, route). None confirmed.
_VERIFIERS: Mapping[tuple[str, str, str], Callable[[dict], bool]] = MappingProxyType({})


def allowed(product: str, action: str, route: str, binding: dict) -> bool:
    """Evaluate a server-resolved binding; caller claims cannot supply a verifier."""
    if (product not in MONITOR_PRODUCTS or action not in MANAGEMENT_ACTIONS
            or route not in MANAGEMENT_ROUTES or not isinstance(binding, dict)
            or binding.get('product_id') != product or not binding.get('grant')):
        return False
    verify = _VERIFIERS.get((product, action, route))
    return verify is not None and verify(binding) is True
