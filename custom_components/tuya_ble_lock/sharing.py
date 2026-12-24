"""Optional, per-lock access to the loaded Home Assistant Tuya integration."""

from collections.abc import Callable

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect

from .capabilities import Capabilities, resolve_target


class SharingAdapter:
    """Monitor the selected binding without opening another Tuya session."""

    def __init__(self, hass: HomeAssistant, address: str, record: dict, profile: dict):
        self._hass = hass
        self._address = address
        self._record = record
        self._profile = profile
        self._entry_id = record.get('tuya_entry_id')
        self._device_id = record.get('device_id')
        self._remove: Callable[[], None] | None = None
        self._on_report: Callable[[dict], None] | None = None

    def _capabilities(self) -> Capabilities:
        """Never retain the manager, device object or a previous grant."""
        try:
            entries = self._hass.config_entries.async_entries('tuya')
            if (self._record.get('tuya_entry_id') != self._entry_id
                    or self._record.get('device_id') != self._device_id
                    or resolve_target(entries, self._entry_id, self._device_id) is None):
                return Capabilities()
            return Capabilities.for_target(self._record, self._address, entries, self._profile)
        except (AttributeError, LookupError, TypeError, ValueError, RuntimeError, PermissionError):
            # Tuya runtime data is optional and can disappear during reload.
            return Capabilities()

    def _allowed(self, action: str) -> bool:
        if self._remove is None:
            return False
        caps = self._capabilities()
        if not caps.binding_matches:
            self._remove()
            return False
        return caps.allows('tuya', action)

    @callback
    def close(self) -> None:
        """Detach the current subscription, including any replacement."""
        if self._remove is not None:
            self._remove()

    def subscribe(self, on_report: Callable[[dict], None]) -> Callable[[], None]:
        """Replace the listener; only verified observations may reach on_report."""
        self.close()
        if not self._capabilities().binding_matches:
            return lambda: None

        @callback
        def remove() -> None:
            if self._remove is remove:
                self._remove = self._on_report = None
                disconnect()

        @callback
        def updated(properties, timestamps) -> None:
            if self._remove is not remove or not self._allowed('read'):
                return
            # No account or values in this signal. Never synthesize a report
            # from mutable SDK status, even if read permission is later added.

        try:
            # Only import after the selected integration has loaded its SDK.
            from homeassistant.components.tuya.const import TUYA_HA_SIGNAL_UPDATE_ENTITY

            disconnect = async_dispatcher_connect(
                self._hass, f'{TUYA_HA_SIGNAL_UPDATE_ENTITY}_{self._device_id}', updated,
            )
        except (ImportError, AttributeError, TypeError, RuntimeError):
            return lambda: None
        self._remove = remove
        self._on_report = on_report
        return remove

    @property
    def available(self) -> bool:
        """No verified live reachability signal exists for this model."""
        self._allowed('read')
        return False

    async def async_control(self, action: str) -> bool:
        """Reject before handoff: no supported single-dispatch acknowledgement."""
        if action in ('lock', 'unlock'):
            self._allowed(action)
        return False
