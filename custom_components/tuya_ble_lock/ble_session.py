"""BLE session management for Tuya BLE lock integration.

Adapted from lock_control.py LockSession + connect_and_setup().
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import secrets
import struct
import time
from typing import Callable

from bleak import BleakClient
from bleak_retry_connector import BleakClientWithServiceCache, establish_connection
from homeassistant.components import bluetooth
from homeassistant.core import HomeAssistant

from . import ble_protocol
from .ble_protocol import parse_dp_report, parse_dp_report_v3, parse_frames
from .capabilities import Capabilities, imported_material, v2_material
from .cloud_identity import resolve_device_id
from .control import DP_LOCK, DP_MOTOR, DP_UNLOCK, REFUSALS, STALE_KEY_RESULTS, Refused, StaleControlKey
from .settings import Change
from .device_profiles import H01, MONITOR_PRODUCTS, valid_address
from .device_store import DeviceStore
from .const import (
    SERVICE_UUID,
    WRITE_UUID,
    NOTIFY_UUID,
    CMD_DEVICE_INFO,
    CMD_PAIR,
    CMD_DP_WRITE_V3,
    CMD_DP_WRITE_V4,
    CMD_DEVICE_STATUS,
    CMD_TIME_V1,
    CMD_TIME_V2,
    CMD_RECV_DP,
    CMD_DP_REPORT_V4,
    SEC_NONE,
    SEC_AUTH_KEY,
    SEC_AUTH_SESSION,
    SEC_LOGIN_KEY,
    SEC_SESSION_KEY,
    SEC_V2_LOGIN,
    SEC_V2_SESSION,
)

_LOGGER = logging.getLogger(__name__)
_REPLY_TIMEOUT = 6.0
_CLOSE_TIMEOUT = 2.0  # per transport operation
_REPORT_TIMEOUT = 6.0  # maximum lifetime of an incomplete passive frame


def confirmed_reconnect(frames, request_sn):
    return any(f.get('cmd') == CMD_PAIR and f.get('sec_flag') == SEC_SESSION_KEY
               and f.get('ack_sn') == request_sn and f.get('data') == b'\x00'
               for f in frames)


class DeviceAlreadyBoundError(Exception):
    """Raised when device is already bound and needs existing credentials or factory reset."""


class _MonitorClient(BleakClientWithServiceCache):
    """Limit the connector's independent transient-error retries to one backend call."""

    _attempted = False

    async def connect(self, **kwargs) -> None:
        if self._attempted:
            raise RuntimeError('Monitor connection already attempted')
        self._attempted = True
        await super().connect(**kwargs)


class TuyaBLELockSession:
    """Manage a BLE connection and protocol state with a Tuya lock."""

    def __init__(
        self,
        hass: HomeAssistant,
        ble_device,
        login_key: bytes,
        virtual_id: bytes,
        device_uuid: str,
        auth_key: bytes | None = None,
        protocol_version: int = 4,
        monitor_only: bool = False,
        *,
        address: str | None = None,
        record: dict | None = None,
        profile: dict | None = None,
        device_store: DeviceStore | None = None,
        hub_entry=None,
    ):
        self._monitor_only = monitor_only
        self._controlling = False
        self._address = (address or '').upper()
        # Keep the original binding independent of in-place store updates.
        self._record = dict(record or {})
        self._device_store = device_store
        self._profile = profile or {}
        self._generation = 0
        self._hub_entry = hub_entry
        self.provisioned = monitor_only and self._address in self._ble_bindings
        self._requires_v2 = self.provisioned or self._record.get('product_id') == H01
        self._v2_fingerprint: bytes | None = None
        self._binding_retired = False
        self._login_flag = SEC_LOGIN_KEY
        self._session_flag = SEC_SESSION_KEY
        self._pending_monitor_io: asyncio.Task | None = None
        self.failure_stage: str | None = None
        self._capabilities = Capabilities()
        self._hass = hass
        self._ble_device = ble_device
        self._login_key = login_key
        self._virtual_id = virtual_id
        self._device_uuid = device_uuid
        self._auth_key = auth_key
        self._protocol_version = protocol_version
        self._client: BleakClientWithServiceCache | None = None
        self._seq = ble_protocol.SequenceCounter()
        self._keys: dict[int, bytes] = {}
        if login_key:
            self._keys[SEC_LOGIN_KEY] = hashlib.md5(login_key).digest()
        if auth_key:
            self._keys[SEC_AUTH_KEY] = auth_key
        self._session_key: bytes | None = None
        self._notif_buf: list[bytes] = []
        self._report_parts: list[bytes] = []
        self._report_remaining = 0
        self._report_timer: asyncio.TimerHandle | None = None
        self.is_connected = False
        self._lock = asyncio.Lock()
        self._connect_lock = asyncio.Lock()
        self._dp_report_callback: Callable[[list[dict]], None] | None = None
        self._write_uuid: str = WRITE_UUID
        self._notify_uuid: str = NOTIFY_UUID

    @property
    def requires_v2(self) -> bool:
        return self._requires_v2

    @property
    def _ble_bindings(self):
        return getattr(self._hub_entry, 'data', {}).get('ble_bindings', {})

    @property
    def missing_v2_account(self) -> bool:
        if self._binding_retired:
            return True
        if self.provisioned:
            row = self._ble_bindings.get(self._address)
            return not isinstance(row, dict) or not row.get('entry_id')
        entry_id = self._record.get('tuya_entry_id')
        return self._requires_v2 and not (isinstance(entry_id, str) and entry_id.strip())

    def _v2_material(self) -> bytes | None:
        if self._record.get('product_id') == H01 and not self.provisioned:
            return None
        if self.missing_v2_account or self._device_store is None or (
                not self.provisioned and not self._record.get('tuya_entry_id')):
            return None
        devices = self._device_store.devices
        if not isinstance(devices, dict) or devices.get(self._address) != self._record:
            return None
        entries = self._hass.config_entries.async_entries('tuya')
        if self.provisioned:
            return imported_material(entries, devices, self._address, self._ble_bindings.get(self._address))
        try:
            device_id = resolve_device_id(entries, devices, self._address, self._record['tuya_entry_id'])
        except ValueError:
            return None
        if device_id != self._record.get('device_id'):
            return None
        return v2_material(entries, self._record, self._address, self._profile)

    def _binding_fingerprint(self, material):
        # The registration snapshot is fixed for this session. A legacy device
        # can switch official accounts while retaining identical key material.
        row = self._ble_bindings.get(self._address) if self.provisioned else self._record
        identity = (self._address, self._device_uuid, self._virtual_id,
                    row.get('entry_id') if self.provisioned else row.get('tuya_entry_id'),
                    row.get('account_stamp'))
        return hashlib.sha256(repr(identity).encode() + material).digest()

    def _same_v2_binding(self):
        material = self._v2_material()
        return material is not None and self._v2_fingerprint == self._binding_fingerprint(material)

    def invalidate_binding(self):
        """Retire the old session before reload, even if reload is interrupted."""
        self._binding_retired = True
        self._requires_v2 = True
        self._invalidate_monitor()
        if self._pending_monitor_io is not None:
            self._pending_monitor_io.cancel()

    def observe_fd50(self, data: bytes) -> bool:
        """Latch bound v4 with V2 enabled; return whether an idle link needs closing."""
        if (not self._monitor_only or self._requires_v2 or len(data) < 4
                or data[0] & 0xF9 != 0x49 or not data[1] & 0x08):
            return False
        self._requires_v2 = True
        self.failure_stage = 'security v2 required'
        if self.missing_v2_account and not self._connect_lock.locked():
            self.failure_stage = 'security v2 credentials'
        self._invalidate_monitor()
        if self._pending_monitor_io is not None:
            self._pending_monitor_io.cancel()
        # An in-flight reconnect owns its cleanup, including late clients.
        return self._client is not None and not self._connect_lock.locked()

    def set_ble_device(self, ble_device) -> bool:
        """Update proxy routing and flag the first late advertisement."""
        if self._monitor_only and ble_device.address.upper() != self._address:
            return False
        first = self._ble_device is None
        self._ble_device = ble_device
        return first

    def _resolve_gatt_uuids(self) -> tuple[str | None, str | None]:
        """Find write and notify characteristic UUIDs from discovered services.

        Tries FD50 characteristics first, then falls back to scanning all services
        for any write-without-response + notify characteristic pair.
        Returns (write_uuid, notify_uuid) or (None, None) if not found.
        """
        if not self._client or not self._client.services:
            return None, None

        # Check if FD50 characteristics exist (get_characteristic returns None if not found)
        write_char = self._client.services.get_characteristic(WRITE_UUID)
        notify_char = self._client.services.get_characteristic(NOTIFY_UUID)
        if write_char is not None and notify_char is not None:
            if self._monitor_only and (
                write_char.service_uuid != SERVICE_UUID or notify_char.service_uuid != SERVICE_UUID
                or 'write-without-response' not in write_char.properties
                or 'notify' not in notify_char.properties
            ):
                return None, None
            self._write_uuid = WRITE_UUID
            self._notify_uuid = NOTIFY_UUID
            _LOGGER.debug("Using FD50 GATT characteristics")
            return WRITE_UUID, NOTIFY_UUID
        if self._monitor_only:
            return None, None

        # Fall back: scan all services for write-without-response + notify chars
        write_uuid = None
        notify_uuid = None
        for svc in self._client.services:
            for char in svc.characteristics:
                if "write-without-response" in char.properties and not write_uuid:
                    write_uuid = char.uuid
                if "notify" in char.properties and not notify_uuid:
                    notify_uuid = char.uuid
        if write_uuid and notify_uuid:
            self._write_uuid = write_uuid
            self._notify_uuid = notify_uuid
            _LOGGER.debug(
                "Using discovered GATT characteristics for %s: write=%s notify=%s",
                self._ble_device.address, write_uuid, notify_uuid,
            )
            return write_uuid, notify_uuid

        return None, None

    def set_dp_report_callback(self, callback: Callable[[list[dict]], None]) -> None:
        """Set a callback for unsolicited DP reports (push-based updates)."""
        self._dp_report_callback = callback

    # ---------- internal helpers ----------
    def _on_disconnect(self, client):
        if client is not self._client:
            return
        _LOGGER.debug("BLE disconnected")
        self.is_connected = False

    def _on_notify(self, sender, data):
        _LOGGER.debug("BLE notification: %d bytes", len(data))
        self._notif_buf.append(bytes(data))

    def _derive_session(self, srand: bytes) -> None:
        """Derive session keys from srand.

        keys[5] = MD5(login_key + srand) — for bound device reconnect
        keys[2] = MD5(auth_key_hex + srand) — for first activation
        """
        self._session_key = hashlib.md5(self._login_key + srand).digest()
        self._keys[SEC_SESSION_KEY] = self._session_key
        if self._auth_key:
            combined = self._auth_key.hex().encode("ascii") + srand
            self._keys[SEC_AUTH_SESSION] = hashlib.md5(combined).digest()

    async def _send_encrypted(self, cmd: int, data: bytes, sec_flag: int, ack_sn: int = 0, *, material=None):
        """Build encrypted fragments and write via GATT."""
        if self._monitor_only and (cmd, sec_flag) not in (
            (CMD_DEVICE_INFO, self._login_flag), (CMD_PAIR, self._session_flag)
        ) and not (self._controlling and (cmd, sec_flag) == (CMD_DP_WRITE_V4, SEC_V2_SESSION)):
            raise PermissionError('Monitoring only')
        key = self._keys.get(sec_flag)
        if sec_flag != SEC_NONE and not key:
            raise RuntimeError(
                f"No key available for sec_flag={sec_flag}. "
                f"Available: {list(self._keys.keys())}. Session not established?"
            )
        if sec_flag == SEC_NONE:
            # Unencrypted: manually build frame + fragment
            frame = ble_protocol.TuyaBleFrame(
                sn=self._seq.next(), ack_sn=ack_sn, code=cmd, data=data
            )
            raw = frame.to_bytes()
            payload = bytes([SEC_NONE]) + raw
            writes = ble_protocol.fragment(payload, mtu=20, protocol_version=self._protocol_version)
        else:
            frame = ble_protocol.TuyaBleFrame(
                sn=self._seq.next(), ack_sn=ack_sn, code=cmd, data=data
            )
            raw = frame.to_bytes()
            encrypted = ble_protocol.encrypt_frame(key, sec_flag, raw)
            writes = ble_protocol.fragment(encrypted, mtu=20, protocol_version=self._protocol_version)
        generation = self._generation
        for w in writes:
            if self._monitor_only and (generation != self._generation
                                       or not self._client.is_connected):
                raise ConnectionError
            if self._monitor_only and self._requires_v2:
                if sec_flag not in (SEC_V2_LOGIN, SEC_V2_SESSION) or not material or not self._same_v2_binding():
                    raise PermissionError
            await self._client.write_gatt_char(self._write_uuid, w, response=False)
            if self._monitor_only and asyncio.current_task().cancelling():
                # A backend may consume cancellation while completing a fragment.
                raise asyncio.CancelledError
            await asyncio.sleep(0.05)
        return frame.sn

    async def _send_recv(self, cmd: int, data: bytes, sec_flag: int, wait: float = 8.0) -> list[dict]:
        """Send command and wait for response with proper fragment reassembly."""
        async with self._lock:
            self._notif_buf.clear()
            await self._send_encrypted(cmd, data, sec_flag)
            # Wait for notifications to arrive
            deadline = time.monotonic() + wait
            while time.monotonic() < deadline:
                await asyncio.sleep(0.15)
                if self._notif_buf:
                    await asyncio.sleep(0.3)
                    break
                if not self._client or not self._client.is_connected:
                    _LOGGER.debug("Client disconnected while waiting for response")
                    return []
            raw = list(self._notif_buf)
            self._notif_buf.clear()
            if not raw:
                _LOGGER.debug("No BLE notifications received for cmd=0x%04x (waited %.1fs)", cmd, wait)
                return []
            _LOGGER.debug("Got %d raw notifications for cmd=0x%04x", len(raw), cmd)
            # Reassemble and decrypt all notifications at once
            frames = parse_frames(self._keys, raw)
            _LOGGER.debug("Parsed %d frames for cmd=0x%04x", len(frames), cmd)
            return frames

    async def _handle_time_requests(self, frames: list[dict]) -> None:
        """Respond to device time sync requests."""
        if self._monitor_only:
            return
        for f in frames:
            cmd = f["cmd"]
            if cmd == CMD_TIME_V1:
                ts = str(int(time.time() * 1000)).encode()
                tz = struct.pack(">h", -int(time.timezone / 36))
                await self._send_encrypted(cmd, ts + tz, SEC_SESSION_KEY, ack_sn=f["sn"])
            elif cmd == CMD_TIME_V2:
                t = time.localtime()
                tz = -int(time.timezone / 36)
                td = struct.pack(">BBBBBBBh", t.tm_year % 100, t.tm_mon, t.tm_mday,
                                 t.tm_hour, t.tm_min, t.tm_sec, t.tm_wday, tz)
                await self._send_encrypted(cmd, td, SEC_SESSION_KEY, ack_sn=f["sn"])

    async def _collect(self, timeout: float = 3.0) -> list[dict]:
        """Collect unsolicited reports (DP reports, time requests).

        Does NOT clear buffer at start — processes any pending data first.
        """
        generation = self._generation
        async with self._lock:
            if self._monitor_only and (not self.authenticated or generation != self._generation):
                return []
            frames: list[dict] = []
            # Process any already-buffered notifications first
            if self._notif_buf:
                raw = list(self._notif_buf)
                self._notif_buf.clear()
                parsed = parse_frames(self._keys, raw)
                frames.extend(parsed)
                await self._handle_time_requests(parsed)
            # Then wait for more
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                await asyncio.sleep(0.2)
                if self._monitor_only and generation != self._generation:
                    return []
                if self._notif_buf:
                    await asyncio.sleep(0.3)
                    if self._monitor_only and generation != self._generation:
                        return []
                    raw = list(self._notif_buf)
                    self._notif_buf.clear()
                    parsed = parse_frames(self._keys, raw)
                    frames.extend(parsed)
                    await self._handle_time_requests(parsed)
            return frames

    @staticmethod
    def _extract_dps_from_frame(f: dict) -> list[dict]:
        """Extract DPs from a single frame (V4 or V3 format)."""
        if f["cmd"] == CMD_DP_REPORT_V4:
            return parse_dp_report(f["data"])
        if f["cmd"] == CMD_RECV_DP:
            return parse_dp_report_v3(f["data"])
        return []

    def _dispatch_dp_reports(self, frames: list[dict]) -> None:
        """Extract DP reports from frames and push to coordinator callback."""
        if not self._dp_report_callback:
            return
        all_dps = []
        for f in frames:
            if self._monitor_only and (not self.authenticated or f.get('sec_flag') != self._session_flag):
                continue
            dps = self._extract_dps_from_frame(f)
            all_dps.extend(dps)
        if all_dps:
            self._dp_report_callback(all_dps)

    # ---------- public API ----------
    async def async_connect_single_attempt(self) -> bool:
        """One-shot connect: single attempt, no retries. For startup battery fetch."""
        async with self._connect_lock:
            return await self._async_connect_inner(max_attempts=1)

    async def async_connect(self) -> bool:
        """Connect to the lock using stored login_key (bound device reconnect).

        Retry logic mirrors the pairing flow — device may be asleep between ads.
        Uses _connect_lock to prevent concurrent connection attempts.
        """
        async with self._connect_lock:
            return await self._async_connect_inner()

    @property
    def authenticated(self) -> bool:
        """True only for a live, acknowledged monitor connection."""
        return bool(self._monitor_only and self.is_connected and self._client
                    and (not self._requires_v2 or self._session_flag == SEC_V2_SESSION)
                    and (not self._requires_v2 or self._same_v2_binding())
                    and self._client.is_connected and self._session_key
                    and self._capabilities.allows('ble', 'read'))

    async def async_control(self, action: str, key=None) -> bool | None:
        """Send Lock, Unlock or one setting once and wait for the lock's own answer.

        True means the lock confirmed it. None means the command may have been
        received but nothing confirmed it, so the caller must not repeat it.
        """
        timestamp = int(time.time())
        if action == 'lock':
            dp, dp_type, value = DP_LOCK, 1, b'\x01'
        elif action == 'unlock' and key is not None:
            dp, dp_type, value = DP_UNLOCK, 0, key.unlock_payload(timestamp)
        elif action == 'set' and isinstance(key, Change):
            dp, dp_type, value = key.dp, key.kind, key.raw
        else:
            raise ValueError(action)
        async with self._lock:
            if not self.authenticated or not self._requires_v2:
                raise ConnectionError
            generation = self._generation
            # Reports already received describe the time before this command.
            self._take_reports()
            self._controlling = True
            try:
                sn = await self._send_encrypted(
                    CMD_DP_WRITE_V4, ble_protocol.build_v4_dp(dp, dp_type, value),
                    SEC_V2_SESSION, material=self._v2_material())
            finally:
                self._controlling = False
            received = False
            while generation == self._generation and self.authenticated:
                for frame in self._take_reports():
                    if frame['cmd'] == CMD_DP_WRITE_V4 and frame['ack_sn'] == sn:
                        if any(frame['data']):
                            raise Refused('The lock did not accept the command')
                        received = True
                    for report in self._extract_dps_from_frame(frame):
                        raw = report['raw']
                        if action == 'set':
                            # Some Tuya locks acknowledge a setting and then ignore it.
                            if report['id'] == dp and raw == value:
                                return True
                            if report['id'] == dp and received:
                                raise Refused('The lock kept its old setting')
                        elif report['id'] == DP_UNLOCK and action == 'unlock':
                            result = key.unlock_result(raw, timestamp)
                            if result == 0:
                                return True
                            if result in STALE_KEY_RESULTS:
                                raise StaleControlKey
                            if result is not None:
                                raise Refused(REFUSALS.get(result, 'The lock reported a failure'))
                        elif report['id'] == DP_LOCK and action == 'lock' and raw in (b'\x00', b'\x01'):
                            if raw == b'\x01':
                                return True
                            if received:
                                raise Refused('The lock reported a failure')
                        elif report['id'] == DP_MOTOR and received and raw == (
                                b'\x00' if action == 'lock' else b'\x01'):
                            return True
                await asyncio.sleep(0.05)
            return None

    def _take_reports(self) -> list[dict]:
        """Drain complete session frames, publishing their readings on the way."""
        raw, self._notif_buf = self._notif_buf, []
        frames = [f for f in parse_frames(self._keys, raw) if f['sec_flag'] == self._session_flag]
        self._dispatch_dp_reports(frames)
        return frames

    def _discard_report(self) -> None:
        if self._report_timer:
            self._report_timer.cancel()
            self._report_timer = None
        self._report_parts.clear()
        self._report_remaining = 0

    def _monitor_fragment(self, part: bytes) -> None:
        """Expose only complete, ordered monitor frames to either drain."""
        seq, pos = ble_protocol.decode_varint(part)
        if seq == 0:
            self._discard_report()
            size, pos = ble_protocol.decode_varint(part, pos)
            if not 0 < size <= 65536 or pos >= len(part) or part[pos] >> 4 != self._protocol_version:
                return
            pos += 1
            if part[pos:pos + 1] != bytes([self._session_flag]):
                return
            self._report_remaining = size
            self._report_timer = asyncio.get_running_loop().call_later(_REPORT_TIMEOUT, self._discard_report)
        if seq != len(self._report_parts) or not 0 < len(part) - pos <= self._report_remaining:
            self._discard_report()
            return
        self._report_parts.append(part)
        self._report_remaining -= len(part) - pos
        if not self._report_remaining:
            self._notif_buf.extend(self._report_parts)
            self._discard_report()

    def _invalidate_monitor(self) -> None:
        self._generation += 1
        self._v2_fingerprint = None
        self.is_connected = False
        self._session_key = None
        self._keys.pop(SEC_SESSION_KEY, None)
        self._keys.pop(SEC_AUTH_SESSION, None)
        self._keys.pop(SEC_V2_LOGIN, None)
        self._keys.pop(SEC_V2_SESSION, None)
        self._discard_report()
        self._notif_buf.clear()
        self._capabilities = Capabilities()

    async def _monitor_io(self, operation, timeout=None):
        """Cancel just the pending BLE operation when the advertisement changes."""
        task = self._pending_monitor_io = asyncio.create_task(operation)
        try:
            if timeout is not None:
                done, _ = await asyncio.wait([task], timeout=timeout)
                if not done:
                    raise TimeoutError
            result = await task
            if asyncio.current_task().cancelling():
                raise asyncio.CancelledError
            return result
        except asyncio.CancelledError:
            if self._requires_v2 and not asyncio.current_task().cancelling():
                raise ConnectionError from None
            raise
        except Exception:
            if asyncio.current_task().cancelling():
                raise asyncio.CancelledError from None
            raise
        finally:
            self._pending_monitor_io = None
            if not task.done():
                task.cancel()
                task.add_done_callback(lambda t: None if t.cancelled() else t.exception())

    async def _reconnect_once(self) -> bool:
        """Attempt only the existing bound FD50 exchange."""
        stage = 'connect'
        self.failure_stage = None
        previous = self._detach_client()
        generation = self._generation
        use_v2 = self._requires_v2
        try:
            await self._close_client(previous)
            if generation != self._generation:
                raise ConnectionError

            material = None
            if use_v2:
                stage = 'security v2 credentials'
                self._login_flag, self._session_flag = SEC_V2_LOGIN, SEC_V2_SESSION
                material = self._v2_material()
                if not material:
                    self.failure_stage = stage
                    return False
                self._v2_fingerprint = self._binding_fingerprint(material)
                self._keys[SEC_V2_LOGIN] = hashlib.md5(material).digest()
                stage = 'connect'

            def check_binding():
                nonlocal stage
                if material and not self._same_v2_binding():
                    stage = 'security v2 credentials'
                    raise PermissionError

            def disconnected(source):
                if generation == self._generation and source is self._client:
                    self.failure_stage = 'disconnect'
                    self._invalidate_monitor()

            async def connect():
                check_binding()
                # Take ownership in the child before cancellation can interrupt
                # the parent's await. The reconnect finally block owns cleanup.
                self._client = await establish_connection(
                    client_class=_MonitorClient, device=self._ble_device,
                    name='tuya_ble_lock', disconnected_callback=disconnected,
                    max_attempts=1, use_services_cache=True,
                    ble_device_callback=lambda: self._ble_device,
                )
                return self._client

            client = await self._monitor_io(connect())

            def active():
                return (generation == self._generation and client is self._client
                        and client.is_connected)

            def notified(sender, data):
                if active():
                    if self.is_connected:
                        self._monitor_fragment(bytes(data))
                    else:
                        self._notif_buf.append(bytes(data))

            if not active() or client.address.upper() != self._address:
                raise ConnectionError
            check_binding()
            stage = 'characteristics'
            if self._resolve_gatt_uuids() != (WRITE_UUID, NOTIFY_UUID):
                raise ValueError

            async def subscribe():
                if not active():
                    raise ConnectionError
                check_binding()
                await client.start_notify(NOTIFY_UUID, notified)

            stage = 'subscribe'
            await self._monitor_io(subscribe(), _REPLY_TIMEOUT)
            if not active():
                raise ConnectionError
            check_binding()
            stage = 'device info'
            info = await self._monitor_io(
                self._monitor_exchange(CMD_DEVICE_INFO, struct.pack('>H', 20), self._login_flag, material)
            )
            if not active() or len(info) < 12 or info[5] != 1:
                raise ValueError
            stage = 'reauthentication'
            if material:
                check_binding()
                self._session_key = hashlib.md5(material + info[6:12]).digest()
                self._keys[SEC_V2_SESSION] = self._session_key
                self._keys.pop(SEC_V2_LOGIN, None)
            else:
                self._derive_session(info[6:12])
            payload = self._device_uuid.encode() + self._login_key + self._virtual_id
            await self._monitor_io(self._monitor_exchange(CMD_PAIR, payload, self._session_flag, material))
            if not active():
                raise ConnectionError
            check_binding()
            self._capabilities = Capabilities.for_target(
                self._record, self._address, (), self._profile,
                ble_authenticated=True, ble_available=True,
            )
            if not self._capabilities.allows('ble', 'read'):
                raise PermissionError
            # Reports may already follow the pair reply in the same BLE burst.
            pending, self._notif_buf = self._notif_buf, []
            for part in pending:
                self._monitor_fragment(part)
            self.is_connected = True
            return True
        except asyncio.CancelledError:
            if use_v2 == self._requires_v2:
                self.failure_stage = stage
            raise
        except Exception as exc:
            if use_v2 != self._requires_v2:
                return False
            self.failure_stage = stage
            _LOGGER.warning('BLE check: stopped at %s (%s)', stage, type(exc).__name__)
            return False
        finally:
            if not self.is_connected:
                await self.async_disconnect()

    async def _monitor_exchange(self, command, data, flag, material=None) -> bytes:
        """Consume one complete reply, leaving subsequent reports for collection."""
        generation = self._generation
        self._notif_buf.clear()
        async with asyncio.timeout(_REPLY_TIMEOUT):
            sn = await self._send_encrypted(command, data, flag, material=material)
            payload = bytearray()
            index = 0
            while True:
                if generation != self._generation or not self._client.is_connected:
                    raise ConnectionError
                if not self._notif_buf:
                    await asyncio.sleep(0.05)
                    continue
                part = self._notif_buf.pop(0)
                seq, pos = ble_protocol.decode_varint(part)
                if seq != index:
                    raise ValueError
                if index == 0:
                    size, pos = ble_protocol.decode_varint(part, pos)
                    if part[pos] >> 4 != self._protocol_version:
                        raise ValueError
                    pos += 1
                if pos >= len(part):
                    raise ValueError
                payload.extend(part[pos:])
                index += 1
                if len(payload) >= size:
                    break
            if len(payload) != size or payload[0] != flag:
                raise ValueError
            raw = ble_protocol.decrypt_frame(self._keys[flag], bytes(payload))
            frame = ble_protocol.TuyaBleFrame.from_bytes(raw)
            if command == CMD_PAIR and flag == SEC_V2_SESSION:
                if frame.code != CMD_PAIR or frame.ack_sn != sn or frame.data != b'\x02':
                    raise PermissionError
            elif command == CMD_PAIR:
                reply = dict(cmd=frame.code, ack_sn=frame.ack_sn, sec_flag=flag, data=frame.data)
                if not confirmed_reconnect([reply], sn):
                    raise PermissionError
            elif frame.code != command or frame.ack_sn != sn:
                raise ValueError
            return frame.data

    @property
    def can_persist(self) -> bool:
        """Require a current imported binding, even before discovery."""
        return self.provisioned and self._matches_monitor_record() and self._v2_material() is not None

    def _matches_monitor_record(self) -> bool:
        """Allow older passive records without account metadata, never conflicts."""
        device_id = self._record.get('device_id')
        return (
            valid_address(self._address)
            and self._record.get('address', self._address) == self._address
            and self._record.get('product_id') in MONITOR_PRODUCTS
            and self._profile.get('product_id', '0w6ulw3t') == self._record['product_id']
            and (self._record['product_id'] != H01 or (self._record.get('tuya_entry_id')
                 and device_id and self._record.get('address') == self._address
                 and self._record.get('category') == 'jtmspro'))
            and self._record.get('category', 'jtmspro') == 'jtmspro'
            and self._record.get('uuid') == self._device_uuid
            and isinstance(self._device_uuid, str) and self._device_uuid.isascii()
            and len(self._device_uuid) == 16 and len(self._login_key) == 6
            and len(self._virtual_id) == 22 and bool(self._virtual_id.rstrip(b'\0'))
            and (device_id is None or (isinstance(device_id, str) and device_id.isascii()
                 and device_id.isprintable() and device_id.encode().ljust(22, b'\0') == self._virtual_id))
            and self._record.get('login_key') == self._login_key.hex()
            and self._record.get('virtual_id') == self._virtual_id.hex()
        )

    async def _async_connect_inner(self, max_attempts: int = 3) -> bool:
        if self._monitor_only:
            if self.missing_v2_account:
                self.failure_stage = 'security v2 credentials'
                await self.async_disconnect()
                return False
            if self._ble_device is None or self._ble_device.address.upper() != self._address:
                self.failure_stage = 'discovery'
                await self.async_disconnect()
                return False
            if not self._matches_monitor_record():
                self.failure_stage = 'identity'
                await self.async_disconnect()
                return False
            if self.authenticated:
                return True
            return await self._reconnect_once()
        if self.is_connected:
            return True

        mtu_data = struct.pack(">H", 20)
        srand = None

        for attempt in range(max_attempts):
            try:
                await self.async_disconnect()
                # BLE device is kept fresh by bluetooth callback in __init__.py
                # Log which BLE adapter/source will be used
                _details = getattr(self._ble_device, 'details', None) or {}
                _source = _details.get('source') if isinstance(_details, dict) else getattr(_details, 'source', None)
                _LOGGER.debug("Reconnect attempt %d/%d for %s (source=%s, rssi=%s): connecting...",
                              attempt + 1, max_attempts, self._ble_device.address,
                              _source, getattr(self._ble_device, 'rssi', '?'))
                self._client = await establish_connection(
                    client_class=BleakClientWithServiceCache,
                    device=self._ble_device,
                    name="tuya_ble_lock",
                    disconnected_callback=self._on_disconnect,
                    max_attempts=2,
                    use_services_cache=True,
                    ble_device_callback=lambda: self._ble_device,
                )
                # Log discovered services on first successful connection
                if self._client.services:
                    for svc in self._client.services:
                        chars = [f"{c.uuid}({','.join(c.properties)})" for c in svc.characteristics]
                        _LOGGER.debug("  GATT Service %s: %s", svc.uuid, chars)
                else:
                    _LOGGER.debug("No GATT services discovered for %s", self._ble_device.address)
                # Resolve write/notify UUIDs — try FD50 first, fall back to A201
                write_uuid, notify_uuid = self._resolve_gatt_uuids()
                if not write_uuid or not notify_uuid:
                    _LOGGER.error(
                        "No compatible GATT characteristics found for %s. "
                        "Services: %s",
                        self._ble_device.address,
                        [s.uuid for s in self._client.services] if self._client.services else "none",
                    )
                    await asyncio.sleep(2.0)
                    continue
                # Always try stop_notify first to release any stale subscription
                try:
                    await self._client.stop_notify(notify_uuid)
                    await asyncio.sleep(0.2)
                except Exception:
                    pass
                self._notif_buf.clear()
                _LOGGER.debug("Starting notify on %s for %s", notify_uuid, self._ble_device.address)
                try:
                    await self._client.start_notify(notify_uuid, self._on_notify)
                except Exception as notify_exc:
                    if "Notify acquired" in str(notify_exc):
                        # BlueZ kept stale subscription — disconnect fully and retry
                        _LOGGER.debug("Stale notify subscription, disconnecting to clear: %s", notify_exc)
                        try:
                            await self._client.disconnect()
                        except Exception:
                            pass
                        await asyncio.sleep(1.0)
                        continue
                    raise
                self.is_connected = True

                # Some devices (e.g. H8 Pro with service 1910) auto-push
                # DEVICE_INFO + PAIR + TIME + DPs after notification enable.
                # Wait for auto-push, then try explicit DEVICE_INFO if nothing arrived.
                # Note: some devices send PAIR/TIME BEFORE DEVICE_INFO, so we
                # wait the full timeout and try to parse what we have.
                deadline_auto = time.monotonic() + 5.0
                got_data = False
                while time.monotonic() < deadline_auto:
                    await asyncio.sleep(0.2)
                    if self._notif_buf:
                        got_data = True
                        # Try parsing what we have — break if we can decode DEVICE_INFO
                        raw_peek = list(self._notif_buf)
                        peek_frames = parse_frames(self._keys, raw_peek)
                        if any(f["cmd"] == CMD_DEVICE_INFO and len(f["data"]) >= 12
                               for f in peek_frames):
                            await asyncio.sleep(0.5)  # let remaining fragments arrive
                            break

                raw = list(self._notif_buf)
                self._notif_buf.clear()

                if not got_data:
                    # No auto-push: send DEVICE_INFO explicitly (FD50 devices)
                    _LOGGER.debug("No auto-push, sending device info (sec_flag=4)")
                    await self._send_encrypted(CMD_DEVICE_INFO, mtu_data, SEC_LOGIN_KEY)
                    deadline_di = time.monotonic() + 6.0
                    while time.monotonic() < deadline_di:
                        await asyncio.sleep(0.2)
                        if self._notif_buf:
                            await asyncio.sleep(0.3)
                            break
                    raw = list(self._notif_buf)
                    self._notif_buf.clear()

                if not raw:
                    _LOGGER.debug("No device info response on attempt %d", attempt + 1)
                    await asyncio.sleep(2.0)
                    continue

                _LOGGER.debug(
                    "Got %d raw notifications for device info, sizes=%s",
                    len(raw), [len(r) for r in raw[:10]],
                )
                frames = parse_frames(self._keys, raw)
                if not frames:
                    _LOGGER.debug("Could not decrypt device info response (attempt %d)", attempt + 1)
                    await asyncio.sleep(2.0)
                    continue
                # Dispatch any DP reports that arrived with device info
                self._dispatch_dp_reports(frames)

                for f in frames:
                    if f["cmd"] == CMD_DEVICE_INFO and len(f["data"]) >= 12:
                        srand = f["data"][6:12]
                        _LOGGER.debug("Device info received")
                        break
                if srand:
                    break
            except Exception as exc:
                _LOGGER.debug("Reconnect attempt %d for %s failed: %s",
                              attempt + 1, self._ble_device.address, exc)
                await asyncio.sleep(2.0)

        if not srand:
            _LOGGER.debug("No device info response from %s after %d reconnect attempt(s)",
                         self._ble_device.address, max_attempts)
            self.is_connected = False
            return False

        self._derive_session(srand)
        await self._handle_time_requests(frames)

        # After deriving session key, collect remaining auto-pushed data
        # (PAIR + TIME_REQUEST + DPs arrive ~0.3s after DEVICE_INFO)
        post_di = await self._collect(timeout=3.5)
        _LOGGER.debug("Post-DEVICE_INFO collect: %d frames: %s",
                      len(post_di), [(f["cmd"], f.get("sec_flag")) for f in post_di])
        all_frames = frames + post_di
        self._dispatch_dp_reports(post_di)

        # Check if PAIR was already auto-pushed (e.g. H8 Pro)
        pair_already = any(f["cmd"] == CMD_PAIR for f in all_frames)
        if pair_already:
            _LOGGER.debug("PAIR already received in auto-push, skipping pair command")
        else:
            # Pair/reauth: uuid(16) + login_key(6) + virtual_id(22) padded to 44
            uuid_bytes = self._device_uuid.encode()[:16]
            pair_data = uuid_bytes + self._login_key + self._virtual_id[:22]
            pair_data = (pair_data + b"\x00" * 44)[:44]

            self._notif_buf.clear()
            await self._send_encrypted(CMD_PAIR, pair_data, SEC_SESSION_KEY)
            # Poll until pair response arrives instead of flat 3s wait
            deadline_pr = time.monotonic() + 3.0
            while time.monotonic() < deadline_pr:
                await asyncio.sleep(0.2)
                if self._notif_buf:
                    await asyncio.sleep(0.3)
                    break

            raw = list(self._notif_buf)
            self._notif_buf.clear()
            if raw:
                pair_frames = parse_frames(self._keys, raw)
                await self._handle_time_requests(pair_frames)
                self._dispatch_dp_reports(pair_frames)
            else:
                _LOGGER.debug("No pair/reauth response (may be OK)")

        # Collect extra unsolicited reports (DP reports, time requests)
        extra = await self._collect(timeout=1.5)
        self._dispatch_dp_reports(extra)

        # Note: volume safety check removed — DP 71 (ble_unlock_check) works even with mute.
        # DP 46 (manual_lock) still requires volume=normal, but we no longer use it.

        _LOGGER.info("BLE session established with %s", self._ble_device.address)
        return True

    def _detach_client(self) -> BleakClient | None:
        """Retire the current connection atomically before any cleanup awaits."""
        if self._monitor_only:
            self._invalidate_monitor()
        else:
            self.is_connected = False
        client, self._client = self._client, None
        return client

    @staticmethod
    async def _close_stage(operation, *, finish_on_cancel=False) -> None:
        """Bound the wait even if a transport suppresses cancellation."""
        async def attempt():
            try:
                await operation
            except Exception:
                pass

        task = asyncio.create_task(attempt())
        deadline = asyncio.get_running_loop().time() + _CLOSE_TIMEOUT
        cancelled = None
        while not task.done():
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                task.cancel()
                break
            try:
                await asyncio.wait([task], timeout=remaining)
            except asyncio.CancelledError as exc:
                cancelled = exc
                if not finish_on_cancel:
                    task.cancel()
                    break
        if cancelled is not None:
            raise cancelled

    async def _close_client(self, client: BleakClient | None) -> None:
        if client is None:
            return
        try:
            await self._close_stage(client.stop_notify(self._notify_uuid))
        finally:
            # Cancellation may interrupt unsubscribe, but must not strand the link.
            await self._close_stage(client.disconnect(), finish_on_cancel=True)

    async def async_disconnect(self) -> None:
        await self._close_client(self._detach_client())

    def _build_dp_payload(self, dp_id: int, dp_type: int, value: bytes) -> tuple[int, bytes]:
        """Build DP write command + payload for the correct protocol version.

        V3 (service 1910): cmd=0x0002, KLV=[dp_id:1][type:1][len:1][val]
        V4 (service FD50): cmd=0x0027, KLV=[hdr:5][dp_id:1][type:1][len:2][val]
        """
        if self._protocol_version <= 3:
            return CMD_DP_WRITE_V3, ble_protocol.build_v3_dp(dp_id, dp_type, value)
        return CMD_DP_WRITE_V4, ble_protocol.build_v4_dp(dp_id, dp_type, value)

    async def async_send_dp_fire_and_forget(self, dp_id: int, dp_type: int, value: bytes) -> None:
        """Send a DP write without waiting for response. Used for lock/unlock."""
        cmd, payload = self._build_dp_payload(dp_id, dp_type, value)
        async with self._lock:
            await self._send_encrypted(cmd, payload, SEC_SESSION_KEY)
            # Brief wait to ensure BLE write completes before disconnect
            await asyncio.sleep(0.3)

    async def async_send_dp(self, dp_id: int, dp_type: int, value: bytes) -> dict | None:
        """Send a DP write and return the matching DP from the response."""
        cmd, payload = self._build_dp_payload(dp_id, dp_type, value)
        frames = await self._send_recv(cmd, payload, SEC_SESSION_KEY)
        await self._handle_time_requests(frames)
        self._dispatch_dp_reports(frames)
        for f in frames:
            for dp in self._extract_dps_from_frame(f):
                if dp["id"] == dp_id:
                    return dp
        # Also collect follow-up reports
        extra = await self._collect(timeout=1.0)
        self._dispatch_dp_reports(extra)
        for f in extra:
            for dp in self._extract_dps_from_frame(f):
                if dp["id"] == dp_id:
                    return dp
        return None

    async def async_send_dp_bool(self, dp_id: int, value: bool) -> bool:
        val = b"\x01" if value else b"\x00"
        dp = await self.async_send_dp(dp_id, 1, val)
        return dp is not None

    async def async_send_dp_raw(self, dp_id: int, payload: bytes) -> dict | None:
        return await self.async_send_dp(dp_id, 0, payload)

    async def async_query_status(self) -> list[dict]:
        """Send CMD_DEVICE_STATUS, collect all DP reports."""
        _LOGGER.debug("Sending status query (CMD=0x%04x, sec=%d)", CMD_DEVICE_STATUS, SEC_SESSION_KEY)
        frames = await self._send_recv(CMD_DEVICE_STATUS, b"", SEC_SESSION_KEY)
        await self._handle_time_requests(frames)
        results: list[dict] = []
        for f in frames:
            results.extend(self._extract_dps_from_frame(f))
        # Collect follow-up DP reports (5s like lock_control.py)
        extra = await self._collect(timeout=5.0)
        for f in extra:
            results.extend(self._extract_dps_from_frame(f))
        self._dispatch_dp_reports(frames + extra)
        return results

    async def async_send_dp_raw_long(
        self, dp_id: int, payload: bytes, timeout: float = 60.0
    ) -> list[dict]:
        """Send a RAW DP and collect all DP reports over an extended period.

        Used for fingerprint/card enrollment where the device sends multiple
        progress reports over 30-60 seconds.
        """
        cmd, initial_payload = self._build_dp_payload(dp_id, 0, payload)
        frames = await self._send_recv(cmd, initial_payload, SEC_SESSION_KEY, wait=10.0)
        await self._handle_time_requests(frames)
        results: list[dict] = []
        for f in frames:
            results.extend(self._extract_dps_from_frame(f))

        # Wait for multi-step enrollment reports
        deadline = time.monotonic() + timeout
        done = False
        while not done and time.monotonic() < deadline:
            extra = await self._collect(timeout=5.0)
            for f in extra:
                for dp in self._extract_dps_from_frame(f):
                    results.append(dp)
                    if dp["id"] == dp_id and dp["type"] == 0 and len(dp["raw"]) >= 2:
                        stage = dp["raw"][1]
                        if stage in (0xFF, 0xFD, 0xFE):  # COMPLETE, FAILED, CANCELLED
                            done = True
        self._dispatch_dp_reports(frames)
        return results

    async def async_pair_first_activation(self, auth_key_hex: str) -> tuple[bytes, bytes]:
        """Perform first-time pairing with the lock.

        Closely follows lock_control.py connect_and_setup() first-activation path.
        Returns (login_key, virtual_id) bytes on success.
        """
        if self._monitor_only:
            raise PermissionError('Monitoring only')
        auth_key_bytes = bytes.fromhex(auth_key_hex) if auth_key_hex else b""

        # Step 1: Device info with sec_flag=0 (unencrypted), with MTU
        # Retry with fresh BLE connection each attempt (device sleeps between ads)
        mtu_data = struct.pack(">H", 20)
        srand = None
        for attempt in range(5):
            _LOGGER.info("Pair attempt %d/5: connecting...", attempt + 1)
            try:
                await self.async_disconnect()
                self._client = await establish_connection(
                    client_class=BleakClientWithServiceCache,
                    device=self._ble_device,
                    name="tuya_ble_lock",
                    disconnected_callback=self._on_disconnect,
                    max_attempts=2,
                    use_services_cache=True,
                    ble_device_callback=lambda: self._ble_device,
                )
                # Log discovered services
                if self._client.services:
                    for svc in self._client.services:
                        chars = [f"{c.uuid}({','.join(c.properties)})" for c in svc.characteristics]
                        _LOGGER.info("  Service %s: %s", svc.uuid, chars)
                write_uuid, notify_uuid = self._resolve_gatt_uuids()
                if not write_uuid or not notify_uuid:
                    _LOGGER.error(
                        "No compatible GATT characteristics for %s",
                        self._ble_device.address,
                    )
                    await asyncio.sleep(2.0)
                    continue
                try:
                    await self._client.stop_notify(notify_uuid)
                    await asyncio.sleep(0.2)
                except Exception:
                    pass
                await self._client.start_notify(notify_uuid, self._on_notify)
                self.is_connected = True

                # Send device info unencrypted — matches lock_control.py exactly
                _LOGGER.info("Connected, sending device info (sec_flag=0)")
                self._notif_buf.clear()
                await self._send_encrypted(CMD_DEVICE_INFO, mtu_data, SEC_NONE)
                await asyncio.sleep(4.0)  # flat 4s wait like lock_control.py

                raw = list(self._notif_buf)
                self._notif_buf.clear()
                if not raw:
                    _LOGGER.debug("No device info response on attempt %d", attempt + 1)
                    await asyncio.sleep(2.0)
                    continue

                _LOGGER.info("Got %d raw notifications for device info", len(raw))
                frames = parse_frames(self._keys, raw)
                if not frames:
                    # Try parsing as unencrypted manually
                    payloads = ble_protocol.reassemble(raw)
                    for p in payloads:
                        if p and p[0] == 0:
                            try:
                                f = ble_protocol.TuyaBleFrame.from_bytes(p[1:])
                                frames = [{"cmd": f.code, "sn": f.sn, "ack_sn": f.ack_sn,
                                           "data": f.data, "sec_flag": 0}]
                            except Exception:
                                pass

                for f in frames:
                    if f["cmd"] == CMD_DEVICE_INFO and len(f["data"]) >= 12:
                        srand = f["data"][6:12]
                        bound = f["data"][5]
                        _LOGGER.info("Device bound=%s", bool(bound))
                        break
                if srand:
                    break
            except Exception as exc:
                _LOGGER.warning("Attempt %d failed: %s", attempt + 1, exc)
            await asyncio.sleep(2.0)

        if not srand:
            raise DeviceAlreadyBoundError(
                "No device info response after 5 attempts — "
                "device may be already bound or not in pairing mode."
            )

        # Derive session keys
        if auth_key_bytes:
            self._auth_key = auth_key_bytes
            self._keys[SEC_AUTH_KEY] = auth_key_bytes
        self._derive_session(srand)

        # Step 2: Generate new login_key and virtual_id
        new_login_key = secrets.token_bytes(6)
        new_virtual_id = secrets.token_bytes(22)
        uuid_bytes = self._device_uuid.encode()[:16]
        pair_data = uuid_bytes + new_login_key + new_virtual_id
        pair_data = (pair_data + b"\x00" * 44)[:44]


        # Build full trial key set (matches lock_control.py trial_keys)
        new_session_key = hashlib.md5(new_login_key + srand).digest()
        new_key4 = hashlib.md5(new_login_key).digest()
        self._keys[SEC_SESSION_KEY] = new_session_key
        self._keys[SEC_LOGIN_KEY] = new_key4
        # key 0 placeholder for unencrypted-response parsing (not used for AES)

        # Step 3: Try pairing — SEC_NONE first (correct for unbound/reset devices),
        # then encrypted variants as fallback
        pair_success = False
        for try_flag in [SEC_NONE, SEC_AUTH_SESSION, SEC_AUTH_KEY]:
            if try_flag != SEC_NONE and not self._keys.get(try_flag):
                _LOGGER.debug("Skipping sec_flag=%d (no key)", try_flag)
                continue

            # Reconnect if connection was lost during a previous attempt
            if not self._client or not self._client.is_connected:
                _LOGGER.info("Reconnecting before sec_flag=%d attempt...", try_flag)
                try:
                    await self.async_disconnect()
                    self._client = await establish_connection(
                        client_class=BleakClient,
                        device=self._ble_device,
                        name="tuya_ble_lock",
                        disconnected_callback=self._on_disconnect,
                        max_attempts=2,
                    )
                    write_uuid, notify_uuid = self._resolve_gatt_uuids()
                    if not write_uuid or not notify_uuid:
                        _LOGGER.warning("No compatible GATT characteristics after reconnect")
                        continue
                    try:
                        await self._client.stop_notify(notify_uuid)
                        await asyncio.sleep(0.2)
                    except Exception:
                        pass
                    await self._client.start_notify(notify_uuid, self._on_notify)
                    self.is_connected = True
                except Exception as exc:
                    _LOGGER.warning("Reconnect failed: %s", exc)
                    continue

            _LOGGER.info("Trying CMD_PAIR with sec_flag=%d", try_flag)

            if try_flag == SEC_NONE:
                # Unencrypted pair — manual send + long wait (matches lock_control.py)
                try:
                    self._notif_buf.clear()
                    await self._send_encrypted(CMD_PAIR, pair_data, SEC_NONE)
                    await asyncio.sleep(5.0)  # flat 5s wait like lock_control.py
                    raw_resp = list(self._notif_buf)
                    self._notif_buf.clear()
                except Exception as exc:
                    _LOGGER.warning("SEC_NONE pair send failed: %s", exc)
                    continue

                if not raw_resp:
                    _LOGGER.info("No response for sec_flag=0 pair")
                    continue

                _LOGGER.info("Got %d notifications for sec_flag=0 pair", len(raw_resp))
                p_msgs = ble_protocol.reassemble(raw_resp)
                _LOGGER.info("Reassembled %d messages", len(p_msgs))

                # Device may respond encrypted with new session key (sec_flag=5)
                # or unencrypted (sec_flag=0). Try all keys like lock_control.py.
                trial_keys = dict(self._keys)
                for mi, p0 in enumerate(p_msgs):
                    sec_byte = p0[0] if p0 else -1
                    _LOGGER.debug("Message %d: %d bytes", mi, len(p0))
                    if sec_byte == 0:
                        # Unencrypted response
                        try:
                            f = ble_protocol.TuyaBleFrame.from_bytes(p0[1:])
                            if f.code == CMD_PAIR and f.data and f.data[0] == 0x00:
                                pair_success = True
                        except Exception as exc:
                            _LOGGER.debug("    Unencrypted parse failed: %s", exc)
                    else:
                        key = trial_keys.get(sec_byte)
                        if key:
                            try:
                                raw_dec = ble_protocol.decrypt_frame(key, p0)
                                f = ble_protocol.TuyaBleFrame.from_bytes(raw_dec)
                                if f.code == CMD_PAIR and f.data and f.data[0] == 0x00:
                                    pair_success = True
                            except Exception as exc:
                                _LOGGER.debug("    Decrypt failed with key %d: %s", sec_byte, exc)
                        else:
                            _LOGGER.info("    No key for sec_flag=%d", sec_byte)
                if pair_success:
                    break
            else:
                # Encrypted pair attempt
                try:
                    pair_frames = await self._send_recv(CMD_PAIR, pair_data, try_flag, wait=8.0)
                except Exception as exc:
                    _LOGGER.warning("Pair with sec_flag=%d failed: %s", try_flag, exc)
                    continue
                if pair_frames:
                    for pf in pair_frames:
                        status = pf["data"][0] if pf.get("data") else -1
                        _LOGGER.info("  Pair response: cmd=0x%04X status=%d", pf["cmd"], status)
                        if pf["cmd"] == CMD_PAIR and status == 0x00:
                            pair_success = True
                            break
                    if pair_success:
                        await self._handle_time_requests(pair_frames)
                        break
                else:
                    _LOGGER.info("  No response for sec_flag=%d", try_flag)

        if not pair_success:
            raise Exception("Pairing failed — no successful response from device")

        _LOGGER.info("Pairing succeeded")

        # Update keys for the new credentials
        self._login_key = new_login_key
        self._virtual_id = new_virtual_id
        self._keys[SEC_LOGIN_KEY] = hashlib.md5(new_login_key).digest()
        self._derive_session(srand)

        # Collect any extra notifications
        extra = await self._collect(timeout=2.0)
        await self._handle_time_requests(extra)
        await self.async_disconnect()

        return new_login_key, new_virtual_id
