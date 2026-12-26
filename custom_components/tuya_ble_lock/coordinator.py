"""DataUpdateCoordinator for Tuya BLE lock."""

from __future__ import annotations

import asyncio
import logging
import random
import struct
import time
from collections import deque
from datetime import UTC, datetime, timedelta
from typing import Any

from homeassistant.const import EVENT_HOMEASSISTANT_STOP
from homeassistant.core import HomeAssistant, callback
from homeassistant.config_entries import ConfigEntry
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .device_profiles import parse_dp_value
from .dispatch import Dispatcher
from .observations import CURRENT_FIELDS, REPORT_TIMES, Evidence, Observation
from .settings import BLOCKED, Change, load_settings

_LOGGER = logging.getLogger(__name__)

# Check code — SYD8811 does NOT validate, H8 Pro rejects all-zeros.
DEFAULT_CHECK_CODE = b"12345678"

# Keep BLE connection alive for this long after last operation
IDLE_DISCONNECT_SECONDS = 60

# Cooldown: don't retry connection if last failure was within this window
CONNECT_COOLDOWN_SECONDS = 600  # 10 minutes

# A sleeping lock cannot report a fingerprint, key or handle, so its last position goes stale
STATE_LIFETIME = timedelta(minutes=5)
STATE_RECHECK_SECONDS = 60


class TuyaBLELockCoordinator(DataUpdateCoordinator):
    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        mac: str,
        device_name: str,
        device_data: dict,
        ble_device,
        session,
        profile: dict,
    ):
        super().__init__(
            hass,
            _LOGGER,
            name=f"Tuya BLE Lock {device_name}",
            config_entry=entry,
            update_interval=timedelta(hours=12),
        )
        self._entry = entry
        self._mac = mac
        self._device_name = device_name
        self._device_data = device_data
        self._session = session
        self._ble_device = ble_device
        self._op_lock = asyncio.Lock()
        self._profile = profile
        self._idle_timer: asyncio.TimerHandle | None = None
        self._listener_task: asyncio.Task | None = None
        self._persistent_connection: bool = False
        self._keepalive_task: asyncio.Task | None = None
        self._last_connect_failure: float = 0.0  # monotonic timestamp
        self._stopping: bool = False
        self._closed = False

        # Listen for HA shutdown to cancel background tasks
        entry.async_on_unload(hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, self._on_ha_stop))

        # Build state dict from profile's state_map
        self.state: dict[str, Any] = {}
        for dp_str, mapping in profile.get("state_map", {}).items():
            key = mapping.get("key", "")
            if key and key != "_ignore" and key not in self.state:
                self.state[key] = None

        self._monitor = profile.get('monitor_only', False)
        self.settings = load_settings(profile)
        self.setting_values: dict[str, tuple[Any, str]] = {}  # key: (value, source)
        self._expiry_timer: asyncio.TimerHandle | None = None
        self._state_timer: asyncio.TimerHandle | None = None
        self._motor_link = None  # Session key (new per handshake) behind the last motor report
        if self._monitor:
            self._persistence_lock = asyncio.Lock()
            self.dispatcher = Dispatcher(self)
            # No verified lifetime or decoder for physical B208APRO state.
            self.evidence = Evidence(mac)
            self.motor_receipts: deque[tuple[int, datetime]] = deque(maxlen=20)
            self.state.update(dict.fromkeys(REPORT_TIMES.values()))
            diagnostics = {
                **dict.fromkeys(CURRENT_FIELDS),
                'ble_transport': 'disconnected',
                'ble_motor_report': None,
                'ble_motor_received': None,
                'ble_battery_percent': None,
                'ble_battery_received': None,
                'tuya_transport': 'unavailable',
                'failure_stage': None,
                'last_contact': None,
                'command_outcome': None,
            }
            self.diagnostic_keys = tuple(diagnostics)
            self.state.update(diagnostics)

        # Register push callback so DP reports update state in real-time
        self._session.set_dp_report_callback(self._process_dp_reports)

    @property
    def mac(self) -> str:
        return self._mac

    @property
    def device_name(self) -> str:
        return self._device_name

    @property
    def device_data(self) -> dict:
        return self._device_data

    @property
    def profile(self) -> dict:
        return self._profile

    @property
    def device_id(self) -> str | None:
        """The key import verified this ID. Older registrations do not store it."""
        row = self._entry.data.get('ble_bindings', {}).get(self._mac)
        return row.get('device_id') if isinstance(row, dict) else None

    @property
    def control_keys(self):
        return self._entry.runtime_data.control

    @property
    def control_key(self):
        return self.control_keys.get(self._mac, self.device_id)

    async def async_refresh_control_key(self) -> bool:
        return await self.control_keys.async_refresh(self._mac, self.device_id)

    def _motor_state(self) -> tuple[int | None, timedelta]:
        """Newest motor report and how much longer it counts as current without a connection."""
        value, seen = self.state['ble_motor_report'], self.state['ble_motor_received']
        cloud = self.evidence.report('motor_report')
        live = (self._motor_link is not None and self._session.authenticated
                and self._session._session_key is self._motor_link)
        if cloud and cloud.source == 'developer' and (seen is None or cloud.observed_at > seen):
            value, seen, live = cloud.value, cloud.observed_at, False
        if value is None:
            return None, timedelta()
        left = seen + STATE_LIFETIME - datetime.now(UTC)
        return (value if live or left > timedelta() else None), left

    @property
    def locked(self) -> bool | None:
        """Recent motor position, else None. Says nothing about the door itself."""
        value, _ = self._motor_state()
        return None if value is None else value == 0

    @callback
    def _watch_state(self) -> None:
        """Publish the moment a position stops being current. A dropped link sends no event."""
        if self._state_timer:
            self._state_timer.cancel()
            self._state_timer = None
        value, left = self._motor_state()
        if value is None or self._stopping:
            return
        delay = left.total_seconds()
        self._state_timer = self.hass.loop.call_later(
            delay if delay > 0 else STATE_RECHECK_SECONDS, self._recheck_state)

    @callback
    def _recheck_state(self) -> None:
        self._state_timer = None
        if not self._stopping:
            self.async_update_listeners()
            self._watch_state()

    @callback
    def on_tuya_report(self, report: dict) -> None:
        """Ignore dispatcher arguments and cached data: no validated report format."""

    @callback
    def record_command_outcome(self, outcome: str) -> None:
        """Publish only the dispatcher's result; never infer physical state."""
        if self._monitor and not self._stopping:
            self.state['command_outcome'] = (
                outcome if outcome in ('accepted', 'rejected', 'uncertain') else None
            )
            self.async_update_listeners()

    @callback
    def _publish_transport(self, *, contact: bool = False) -> None:
        if not self._monitor or self._stopping:
            return
        authenticated = self._session.authenticated
        stage = self._session.failure_stage
        if stage not in (None, 'discovery', 'identity', 'connect', 'characteristics',
                         'subscribe', 'device info', 'reauthentication', 'disconnect',
                         'security v2 required', 'security v2 credentials'):
            stage = 'other'
        self.state['failure_stage'] = stage
        self.state['ble_transport'] = 'authenticated' if authenticated else 'disconnected'
        if authenticated and contact:
            self.state['last_contact'] = datetime.now(UTC)
        self.async_update_listeners()

    @callback
    def _accept_observation(self, report: Observation) -> None:
        """Only for observations already verified by their transport decoder."""
        if not self._monitor or self._stopping:
            return
        changed = self.evidence.accept(report)
        if report.field in CURRENT_FIELDS and changed:
            self._refresh_physical_state()
        elif report.field in REPORT_TIMES:
            published_changed = self._sync_reports()
            if report.source == 'ble' and changed:
                self._publish_transport(contact=True)
            elif published_changed:
                self.async_update_listeners()

    @callback
    def accept_cloud_batch(self, reports) -> bool:
        """Reconcile before the cycle's single notification, including equal-time ties."""
        values = {}
        for report in reports:
            self.evidence.accept(report)
            values.setdefault((report.field, report.observed_at), set()).add(report.value)
        self._sync_reports()
        self._watch_state()
        return ({field for field, _ in values} == REPORT_TIMES.keys()
                and all(len(group) == 1 for group in values.values()))

    def _sync_reports(self) -> bool:
        """A repeated BLE value can still withdraw a previous timestamp."""
        changed = False
        for key, timestamp in REPORT_TIMES.items():
            reading = self.evidence.report(key)
            pair = (reading.value, reading.observed_at) if reading else (None, None)
            if (self.state[key], self.state[timestamp]) != pair:
                self.state[key], self.state[timestamp] = pair
                changed = True
        return changed

    @callback
    def clear_cloud_reports(self, status: str = 'unavailable') -> None:
        """Withdraw cloud data while preserving independent local readings."""
        if self._monitor:
            self.evidence.clear_developer()
            self._sync_reports()
            self.state.update(cloud_status=status, cloud_coverage='unavailable',
                              cloud_last_sync=None, cloud_activity=0)
            if not self._stopping:
                self.async_update_listeners()

    @callback
    def _refresh_physical_state(self) -> None:
        if self._expiry_timer:
            self._expiry_timer.cancel()
            self._expiry_timer = None
        if self._stopping:
            return
        now = datetime.now(UTC)
        for key in CURRENT_FIELDS:
            self.state[key] = self.evidence.value(key, now)
        if deadline := self.evidence.next_expiry(now):
            self._expiry_timer = self.hass.loop.call_later(
                (deadline - now).total_seconds(), self._refresh_physical_state,
            )
        self.async_update_listeners()

    @callback
    def accept_setting(self, key: str, value, source: str) -> None:
        if value is not None and not self._stopping and self.setting_values.get(key) != (value, source):
            self.setting_values[key] = value, source
            self.async_update_listeners()

    def _accept_settings(self, dps: list[dict]) -> None:
        for dp in dps:
            for setting in self.settings.values():
                if dp.get('id') == setting.dp and isinstance(dp.get('raw'), bytes):
                    self.accept_setting(setting.key, setting.decode(dp['raw']), 'lock')

    def tuya_setting(self, key: str):
        """Smart Life's last relayed value, only from the account bound to this lock."""
        try:
            if self._session._v2_material() is None:
                return None
            account = self._entry.data['ble_bindings'][self._mac]['entry_id']
            entry = next(e for e in self.hass.config_entries.async_entries('tuya') if e.entry_id == account)
            status = entry.runtime_data.manager.device_map[self.device_id].status
            return self.settings[key].from_tuya(status.get(self.settings[key].code))
        except (AttributeError, LookupError, StopIteration, TypeError, ValueError, RuntimeError):
            return None  # The official integration is optional and can reload at any time.

    async def async_change_setting(self, key: str, value) -> None:
        setting = self.settings[key]
        try:
            change = Change(setting.dp, setting.kind, setting.encode(value))
        except ValueError:
            raise HomeAssistantError(
                'Mute is not sent because it can stop the motor of some Tuya locks' if value in BLOCKED
                else 'This lock does not support that value') from None
        # The confirming report updates the entity. Nothing is shown on trust.
        await self._async_request_control('set', change)

    def _process_dp_reports(self, dps: list[dict]) -> None:
        """Update state from DP reports using profile's state_map."""
        if self._monitor:
            if self._stopping or not self._session.authenticated:
                return
            _LOGGER.debug('Reported data points: %s', [dp.get('id') for dp in dps])
            received = datetime.now(UTC)
            self._accept_settings(dps)
            # Frames within one callback are ordered but share a receipt time.
            latest: dict[str, int] = {}
            for dp in dps:
                key = {8: 'battery_percent', 47: 'motor_report'}.get(dp.get('id'))
                raw = dp.get('raw')
                if key and isinstance(raw, bytes):
                    value = parse_dp_value(raw, key)
                    if value is not None:
                        if key == 'motor_report':
                            self.motor_receipts.append((value, received))
                        latest[key] = value
            changed = False
            for key, value in latest.items():
                # Local receipt is independent of event-time reconciliation.
                self.state[f'ble_{key}'] = value
                receipt = 'ble_motor_received' if key == 'motor_report' else 'ble_battery_received'
                self.state[receipt] = received
                changed |= self.evidence.accept(Observation(
                    self._mac, 'ble', key, value, None, received,
                ))
            if 'motor_report' in latest:
                self._motor_link = getattr(self._session, '_session_key', None)
                self._watch_state()
            if latest:
                self._sync_reports()
                self._publish_transport(contact=changed)
            return
        _LOGGER.debug("Processing %d DPs", len(dps))
        state_map = self._profile.get("state_map", {})
        changed = False
        for dp in dps:
            dp_id_str = str(dp["id"])
            mapping = state_map.get(dp_id_str)
            if not mapping:
                continue
            key = mapping.get("key", "")
            parse_type = mapping.get("parse", "raw_byte")
            if not key or key == "_ignore" or parse_type == "ignore":
                continue
            new_val = parse_dp_value(dp["raw"], parse_type)
            if self.state.get(key) != new_val:
                self.state[key] = new_val
                changed = True
        if changed:
            self.async_set_updated_data(self.state)

    def _reset_idle_timer(self) -> None:
        """Reset the idle disconnect timer. Call after every operation."""
        if self._stopping:
            return
        if self._idle_timer is not None:
            self._idle_timer.cancel()
            self._idle_timer = None
        if not self._persistent_connection:
            loop = self.hass.loop

            def expired() -> None:
                loop.create_task(self._idle_disconnect(timer))

            timer = loop.call_later(IDLE_DISCONNECT_SECONDS, expired)
            self._idle_timer = timer
        # Start background listener if not already running
        self._start_listener()

    def _start_listener(self) -> None:
        """Start background task that processes incoming BLE notifications."""
        if self._listener_task and not self._listener_task.done():
            return
        if self._monitor:
            self._listener_task = self._entry.async_create_background_task(
                self.hass, self._notification_listener(), 'tuya_ble_lock_listener',
            )
        else:
            self._listener_task = self.hass.async_create_task(self._notification_listener())

    async def _notification_listener(self) -> None:
        """Periodically drain notification buffer while BLE is connected.

        This catches unsolicited DP pushes (auto-lock motor_state, physical
        lock/unlock events, etc.) that arrive between explicit operations.
        """
        _LOGGER.debug("Notification listener started")
        try:
            while self._session.is_connected:
                await asyncio.sleep(2.0)
                if not self._session.is_connected:
                    break
                # Only drain if no operation is in progress (don't steal their data)
                if self._op_lock.locked():
                    continue
                if self._session._notif_buf:
                    async with self._session._lock:
                        raw = list(self._session._notif_buf)
                        self._session._notif_buf.clear()
                    if raw:
                        from .ble_protocol import parse_frames
                        frames = parse_frames(self._session._keys, raw)
                        if frames:
                            _LOGGER.debug("Listener: %d frames from %d notifications",
                                            len(frames), len(raw))
                            self._session._dispatch_dp_reports(frames)
        except Exception as exc:
            _LOGGER.debug("Notification listener error: %s", type(exc).__name__)
        finally:
            self._publish_transport()
        _LOGGER.debug("Notification listener stopped")

    async def _idle_disconnect(self, timer: asyncio.TimerHandle) -> None:
        """A fired deadline may already be queued when BLE use renews it."""
        if not self._monitor:
            await self._disconnect_if_idle()
            return
        async with self._op_lock:
            if self._stopping or self._idle_timer is not timer or timer.cancelled():
                return
            await self._disconnect_if_idle()

    async def _disconnect_if_idle(self) -> None:
        """Disconnect after idle timeout."""
        self._idle_timer = None
        if self._persistent_connection:
            return  # persistent mode — don't disconnect
        if self._session.is_connected:
            _LOGGER.debug("Idle timeout (%ds), disconnecting BLE", IDLE_DISCONNECT_SECONDS)
            await self._session.async_disconnect()
            self._publish_transport()
        # Listener will exit on its own when is_connected becomes False

    @property
    def persistent_connection(self) -> bool:
        return self._persistent_connection

    async def _on_ha_stop(self, event) -> None:
        """Close the session on HA shutdown as well as entry unload."""
        await self.async_shutdown()

    async def async_shutdown(self) -> None:
        """Drain in-flight work before the final disconnect, once per entry."""
        self._stopping = True
        if self._monitor:
            self.motor_receipts.clear()
        self._persistent_connection = False
        if self._idle_timer is not None:
            self._idle_timer.cancel()
        if self._expiry_timer:
            self._expiry_timer.cancel()
        if self._state_timer:
            self._state_timer.cancel()
        await self._stop_background_tasks(self._keepalive_task, self._listener_task)

        async with self._op_lock:
            if self._closed:
                return
            await super().async_shutdown()
            await self._session.async_disconnect()
            self._closed = True

    async def _stop_background_tasks(self, *candidates: asyncio.Task | None) -> None:
        tasks = [task for task in candidates
                 if task and not task.done() and task is not asyncio.current_task()]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    async def async_set_persistent_connection(self, enabled: bool) -> None:
        """Enable or disable persistent BLE connection."""
        if self._monitor:
            async with self._persistence_lock:
                if self._stopping:
                    return
                enabled = enabled and self._session.can_persist
                if enabled == self._persistent_connection:
                    return
                self._persistent_connection = enabled
                if enabled:
                    if self._idle_timer:
                        self._idle_timer.cancel()
                        self._idle_timer = None
                    if self._session.is_connected:
                        self._start_listener()
                    self._start_keepalive()
                else:
                    # Keepalive can hold the operation lock or initiate disable itself.
                    await self._stop_background_tasks(self._keepalive_task)
                    async with self._op_lock:
                        # An in-flight refresh may have renewed both while we waited.
                        if self._idle_timer is not None:
                            self._idle_timer.cancel()
                            self._idle_timer = None
                        await self._stop_background_tasks(self._listener_task)
                        if not self._stopping:
                            await self._session.async_disconnect()
                            self._publish_transport()
            return
        if self._stopping:
            return
        self._persistent_connection = enabled
        if enabled:
            # Cancel any pending idle disconnect
            if self._idle_timer is not None:
                self._idle_timer.cancel()
                self._idle_timer = None
            # Start keepalive loop
            self._start_keepalive()
        else:
            # Stop keepalive loop
            if self._keepalive_task and not self._keepalive_task.done():
                self._keepalive_task.cancel()
                self._keepalive_task = None
            # If connected, start idle timer so it disconnects normally
            if self._session.is_connected:
                self._reset_idle_timer()

    def _start_keepalive(self) -> None:
        """Start the keepalive loop that reconnects when BLE drops."""
        if self._keepalive_task and not self._keepalive_task.done():
            return
        # Use background task so it doesn't block HA startup
        self._keepalive_task = self._entry.async_create_background_task(
            self.hass, self._keepalive_loop(),
            f"tuya_ble_lock_keepalive_{self._mac}",
        )

    async def _keepalive_loop(self) -> None:
        """Periodically check connection and reconnect if needed."""
        backoff = 60
        # Stagger startup: wait a random 10-60s before first attempt
        await asyncio.sleep(random.uniform(10, 60))
        _LOGGER.debug("Persistent connection keepalive started")
        try:
            while self._persistent_connection and not self._stopping:
                if self._monitor and not self._session.can_persist:
                    await self.async_set_persistent_connection(False)
                    return
                if not self._session.is_connected:
                    _LOGGER.debug("Persistent connection: reconnecting")
                    async with self._op_lock:
                        try:
                            await self._async_ensure_connected()
                            if not self._monitor:
                                await self._fetch_status()
                            self._start_listener()
                            backoff = 60  # reset on success
                        except Exception as exc:
                            _LOGGER.debug("Persistent reconnect failed: %s", type(exc).__name__)
                            backoff = min(backoff * 2, 600)  # max 10min
                elif self._monitor:
                    self._start_listener()
                    backoff = 60
                # Add jitter to prevent thundering herd with multiple devices
                jitter = random.uniform(0.8, 1.2)
                await asyncio.sleep(backoff * jitter)
        except asyncio.CancelledError:
            pass
        _LOGGER.debug("Persistent connection keepalive stopped")

    async def _fetch_status(self) -> None:
        """Collect DP reports from the lock. Call while connected.

        CMD_DEVICE_STATUS returns 0 DPs on tested firmwares, so we rely on:
        - Battery trigger DP for devices that need it (SYD8811: DP 69 → DP 520)
        - Passive collect for auto-pushed DPs (H8 Pro pushes DP 8 after commands)
        - State restoration (RestoreEntity) for settings between restarts
        """
        battery_cfg = self._profile.get("entities", {}).get("battery_sensor")
        if battery_cfg:
            trigger_dp = battery_cfg.get("trigger_dp")
            trigger_hex = battery_cfg.get("trigger_payload")
            try:
                if trigger_dp and trigger_hex and not self._monitor:
                    trigger_payload = bytes.fromhex(trigger_hex)
                    await self._session.async_send_dp_raw(trigger_dp, trigger_payload)
                # Collect any pushed DPs (triggered or auto-pushed after commands)
                extra = await self._session._collect(timeout=3.0)
                _LOGGER.debug("Status collect: %d frames", len(extra))
                self._session._dispatch_dp_reports(extra)
            except Exception as exc:
                _LOGGER.warning("Status fetch failed: %s", type(exc).__name__)

    async def async_one_shot_status(self) -> None:
        """Single-attempt status fetch at startup. No retries."""
        async with self._op_lock:
            if self._stopping:
                return
            reused = self._monitor and self._session.authenticated
            try:
                if not await self._session.async_connect_single_attempt():
                    _LOGGER.debug("One-shot status: lock not responding, skipping")
                    return
                if self._stopping:
                    return
                self._publish_transport(contact=not reused)
                await self._fetch_status()
                self._reset_idle_timer()
            except Exception as exc:
                _LOGGER.debug("One-shot status failed: %s", type(exc).__name__)
                await self._session.async_disconnect()
            finally:
                self._publish_transport()

    async def _async_update_data(self) -> dict[str, Any]:
        """Connect to the lock and refresh all status DPs."""
        # Skip if we recently failed — don't spam BLE on every 12h poll
        since_fail = time.monotonic() - self._last_connect_failure
        if not self._session.is_connected and since_fail < CONNECT_COOLDOWN_SECONDS:
            _LOGGER.debug(
                "Poll: last connect failed %ds ago (cooldown %ds)",
                int(since_fail), CONNECT_COOLDOWN_SECONDS,
            )
            return self.state
        async with self._op_lock:
            if self._stopping:
                return self.state
            try:
                await self._async_ensure_connected()
                await self._fetch_status()
                self._reset_idle_timer()
            except UpdateFailed:
                _LOGGER.debug("Poll: BLE connect failed, retaining last reports")
            except Exception as exc:
                _LOGGER.debug("Poll error: %s", type(exc).__name__)
        return self.state

    async def _async_ensure_connected(self) -> None:
        if self._stopping:
            raise UpdateFailed('Coordinator stopping')
        if not self._session.is_connected:
            try:
                if not await self._session.async_connect():
                    self._last_connect_failure = time.monotonic()
                    raise UpdateFailed("BLE connection to lock failed")
            finally:
                self._publish_transport(contact=True)
            if self._stopping:
                raise UpdateFailed('Coordinator stopping')

    def _build_unlock_payload(self, action_unlock: bool) -> bytes:
        """Build unlock/lock DP RAW payload.

        Format (19 bytes, standard Tuya BLE lock):
          [00 01]       version (2B)
          [ff ff]       member_id (2B, 0xFFFF = admin)
          [8B ASCII]    check code
          [01/00]       action: 01=unlock, 00=lock
          [4B BE]       Unix timestamp
          [00 00]       padding
        """
        code = (DEFAULT_CHECK_CODE + b"\x00" * 8)[:8]
        ts = int(time.time())
        payload = struct.pack(">HH", 1, 0xFFFF)
        payload += code
        payload += bytes([0x01 if action_unlock else 0x00])
        payload += struct.pack(">I", ts)
        payload += b"\x00\x00"
        return payload

    def _get_unlock_dp(self) -> int:
        """Get the unlock DP ID from profile."""
        lock_cfg = self._profile.get("entities", {}).get("lock", {})
        return lock_cfg.get("unlock_dp", 71)

    async def _async_request_control(self, action: str, change: Change | None = None) -> None:
        outcome = await self.dispatcher.async_request(action, change=change)
        if outcome != 'accepted':
            raise HomeAssistantError(self.dispatcher.reason or 'The lock did not accept the command')

    async def async_lock(self) -> None:
        if self._monitor:
            return await self._async_request_control('lock')
        async with self._op_lock:
            await self._async_ensure_connected()
            unlock_dp = self._get_unlock_dp()
            payload = self._build_unlock_payload(action_unlock=False)
            _LOGGER.debug("Sending lock command")
            try:
                await self._session.async_send_dp_fire_and_forget(unlock_dp, 0, payload)
            except Exception as exc:
                _LOGGER.warning("Lock command failed, reconnecting: %s", exc)
                self._session.is_connected = False
                await self._async_ensure_connected()
                payload = self._build_unlock_payload(action_unlock=False)
                await self._session.async_send_dp_fire_and_forget(unlock_dp, 0, payload)
            await self._fetch_status()
            self.async_set_updated_data(self.state)
            self._reset_idle_timer()

    async def async_unlock(self) -> None:
        if self._monitor:
            return await self._async_request_control('unlock')
        async with self._op_lock:
            await self._async_ensure_connected()
            unlock_dp = self._get_unlock_dp()
            payload = self._build_unlock_payload(action_unlock=True)
            _LOGGER.debug("Sending unlock command")
            try:
                await self._session.async_send_dp_fire_and_forget(unlock_dp, 0, payload)
            except Exception as exc:
                _LOGGER.warning("Unlock command failed, reconnecting: %s", exc)
                self._session.is_connected = False
                await self._async_ensure_connected()
                payload = self._build_unlock_payload(action_unlock=True)
                await self._session.async_send_dp_fire_and_forget(unlock_dp, 0, payload)
            await self._fetch_status()
            self.async_set_updated_data(self.state)
            self._reset_idle_timer()

    async def async_set_double_lock(self, enabled: bool) -> None:
        dl_cfg = self._profile.get("entities", {}).get("double_lock_switch")
        if self._monitor or not dl_cfg:
            _LOGGER.warning("Double lock not supported by this device profile")
            return
        dp = dl_cfg["dp"]
        async with self._op_lock:
            await self._async_ensure_connected()
            await self._session.async_send_dp_bool(dp, enabled)
            self.state["double_lock"] = enabled
            await self._fetch_status()
            self.async_set_updated_data(self.state)
            self._reset_idle_timer()

    async def async_set_volume(self, volume: int) -> None:
        vol_cfg = self._profile.get("entities", {}).get("volume_select")
        if self._monitor or not vol_cfg:
            _LOGGER.warning("Volume control not supported by this device profile")
            return
        dp = vol_cfg["dp"]
        async with self._op_lock:
            await self._async_ensure_connected()
            await self._session.async_send_dp(dp, 4, bytes([volume]))  # type=4 (ENUM)
            self.state["volume"] = volume
            await self._fetch_status()
            self.async_set_updated_data(self.state)
            self._reset_idle_timer()

    async def async_set_passage_mode(self, passage_on: bool) -> None:
        """Toggle passage mode. Inverted from DP 33 (auto_lock).

        passage_on=True  → auto_lock=False → lock stays open
        passage_on=False → auto_lock=True  → lock auto-locks normally
        """
        pm_cfg = self._profile.get("entities", {}).get("passage_mode_switch")
        if self._monitor or not pm_cfg:
            _LOGGER.warning("Passage mode not supported by this device profile")
            return
        dp = pm_cfg["dp"]
        auto_lock_val = not passage_on
        async with self._op_lock:
            await self._async_ensure_connected()
            await self._session.async_send_dp_bool(dp, auto_lock_val)
            self.state["auto_lock"] = auto_lock_val
            await self._fetch_status()
            self.async_set_updated_data(self.state)
            self._reset_idle_timer()

    async def async_set_auto_lock_time(self, seconds: int) -> None:
        alt_cfg = self._profile.get("entities", {}).get("auto_lock_time_number")
        if self._monitor or not alt_cfg:
            _LOGGER.warning("Auto-lock time not supported by this device profile")
            return
        dp = alt_cfg["dp"]
        async with self._op_lock:
            await self._async_ensure_connected()
            await self._session.async_send_dp(dp, 2, struct.pack(">I", seconds))  # type=2 (VALUE)
            self.state["auto_lock_time"] = seconds
            await self._fetch_status()
            self.async_set_updated_data(self.state)
            self._reset_idle_timer()
