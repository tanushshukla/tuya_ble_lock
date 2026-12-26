"""Optional, account-bound background reads for registered B208APRO locks."""

import asyncio
from copy import deepcopy
from hashlib import sha256
from secrets import token_urlsafe
from time import monotonic

from homeassistant.config_entries import ConfigEntryChange, SIGNAL_CONFIG_ENTRY_CHANGED
from homeassistant.const import EVENT_HOMEASSISTANT_STOP
from homeassistant.core import callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.device_registry import EVENT_DEVICE_REGISTRY_UPDATED
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.util.dt import utcnow

from .cloud_api import CloudAPI, CloudError, PrerequisiteError
from .cloud_identity import Binding, resolve_device_id, verify_binding
from .cloud_reports import ActivityWindow, decode_shadow
from .const import DOMAIN
from .device_profiles import selected_device


class _Project:
    """Check cooldown inside the gate, including after waiting for a token read."""

    def __init__(self):
        self.gate = asyncio.Lock()
        self.until = 0.0

    def check(self):
        if monotonic() < self.until:
            raise CloudError('rate_limit')

    def limit(self, error, delay=0):
        if error.kind == 'rate_limit':
            seconds = max(delay, error.retry_after or 60)
            self.until = max(self.until, monotonic() + min(seconds, 2**53))


def project_gate(hass, client_id):
    """Share the deadline across validation, hub reloads and secret rotations."""
    projects = hass.data[DOMAIN].setdefault('cloud_projects', {})
    return projects.setdefault(sha256(client_id.encode()).digest(), _Project())


def project_client(hass, entry, client_id, secret):
    """Borrow the live project client for validation and new siblings."""
    config = entry.data.get('cloud_monitor', {})
    if (config.get('client_id'), config.get('secret')) == (client_id, secret):
        for monitor in entry.runtime_data.cloud_monitors.values():
            if monitor._api is not None:
                return monitor._api
    return CloudAPI(async_get_clientsession(hass, verify_ssl=True), client_id, secret)


_SUSPEND = ('permission', 'plan')


def call_later(seconds, fn):
    return asyncio.get_running_loop().call_later(seconds, fn)


def _configured(config, mac):
    row = config['bindings'][mac]
    binding = Binding(mac, row['entry_id'], row['device_id'], row['uid'])
    minutes = row.get('minutes', 15)
    if (type(minutes) is not int or minutes not in (0, 5, 15, 30, 60)
            or not all(isinstance(v, str) and v.strip() for v in
                       (binding.entry_id, binding.device_id, binding.uid))):
        raise ValueError
    return binding, minutes


def build_monitors(hass, entry):
    """Populate runtime data before platform setup. No network or timers here."""
    config = getattr(entry, 'data', {}).get('cloud_monitor')
    if not isinstance(config, dict) or not isinstance(config.get('bindings'), dict):
        return
    data = entry.runtime_data
    api = None
    for mac, coordinator in data.coordinators.items():
        if mac not in config['bindings'] or data.device_store.devices[mac].get('product_id') != '0w6ulw3t':
            continue
        try:
            binding, minutes = _configured(config, mac)
        except (KeyError, TypeError, ValueError, AttributeError):
            continue
        if api is None:
            try:
                api = CloudAPI(async_get_clientsession(hass, verify_ssl=True),
                               config.get('client_id'), config.get('secret'))
            except CloudError:
                return
        data.cloud_monitors[mac] = CloudMonitor(hass, entry, coordinator, api, binding, minutes)
        coordinator.clear_cloud_reports(data.cloud_monitors[mac]._suspended or 'idle')


def replace_monitor(hass, entry, mac, config, candidate):
    """Commit the staged monitor and config synchronously."""
    data = entry.runtime_data
    updated = dict(entry.data)
    if config:
        updated['cloud_monitor'] = config
    else:
        updated.pop('cloud_monitor')
    # No await from here. Drain cancelled reads separately; a late response
    # cannot publish after withdrawal, even if its transport ignores cancellation.
    hass.config_entries.async_update_entry(entry, data=updated)
    # An enable followed by disable restores the same values but invalidates older flows.
    data.cloud_revision += 1
    for invalidate in list(data.cloud_flows.values()):
        invalidate(mac)
    old = data.cloud_monitors.pop(mac, None)
    if old:
        old.retire()
    if candidate:
        data.cloud_monitors[mac] = candidate
        data.coordinators[mac].clear_cloud_reports('idle')
        candidate.start()

    def schedule(coro):
        task = entry.async_create_task(hass, coro, 'tuya_ble_lock cloud update', eager_start=False)
        data.cloud_tasks.add(task)
        task.add_done_callback(data.cloud_tasks.discard)

    if old:
        schedule(old.async_close())
    if mac in data.coordinators:
        for reconcile in data.cloud_platforms:
            schedule(reconcile(mac))


class CloudMonitor:
    """One generation per selected MAC; a withdrawn monitor cannot restart."""

    def __init__(self, hass, entry, coordinator, api, binding: Binding, minutes: int, config=None):
        self._hass, self._entry, self._coordinator = hass, entry, coordinator
        self._api, self._binding = api, binding
        config = config or entry.data['cloud_monitor']
        self._project = project_gate(hass, config['client_id'])
        self._interval = self._delay = minutes * 60
        self._window = ActivityWindow()
        self._task = self._poll = self._expiry = None
        self._retired = set()
        reason = config['bindings'][binding.mac].get('suspended')
        self._suspended = reason if reason in _SUSPEND else None
        self._remove = []
        self._started = self._ready = False
        self._generation = token_urlsafe(16)
        self._identity = None
        self._credentials = self._project_stamp(config)

    @staticmethod
    def _project_stamp(config):
        return sha256(repr((config['client_id'], config['secret'])).encode()).digest()

    def start(self) -> None:
        if self._started or self._api is None:
            return
        self._started = True
        self._remove.append(async_dispatcher_connect(
            self._hass, SIGNAL_CONFIG_ENTRY_CHANGED, self._changed))
        self._remove.append(self._hass.bus.async_listen(EVENT_HOMEASSISTANT_STOP, self._stop))
        self._remove.append(self._hass.bus.async_listen(EVENT_DEVICE_REGISTRY_UPDATED, self._registry))
        self._check_start()

    @callback
    def _registry(self, event):
        # Registry IDs are local to HA. Recheck the pinned SDK mapping on removal.
        if event.data['action'] == 'remove':
            self._valid()

    async def _stop(self, event):
        await self.async_close()

    @callback
    def _changed(self, change, entry):
        if change == ConfigEntryChange.REMOVED and entry.entry_id == self._binding.entry_id:
            self._withdraw('identity')
            return
        if entry is self._entry or entry.entry_id == self._binding.entry_id:
            self._check_start()

    def _check_start(self):
        if not self._valid() or self._ready:
            return
        self._ready = True
        automatic = [m for m in self._entry.runtime_data.cloud_monitors.values() if m._interval]
        if self._interval and not self._suspended:
            self._schedule(automatic.index(self) * 2)

    def _valid(self, detail=None) -> bool:
        """Re-resolve every time control returns from the network and on expiry."""
        if self._api is None:
            return False
        if self._task and self._task.cancelling():
            # A transport may suppress CancelledError and return a response.
            self._withdraw('unavailable')
            return False
        b = self._binding
        try:
            data = self._entry.runtime_data
            config = self._entry.data['cloud_monitor']
            if (self._coordinator._stopping or data.cloud_monitors.get(b.mac) is not self
                    or data.coordinators.get(b.mac) is not self._coordinator
                    or _configured(config, b.mac) != (b, self._interval // 60)
                    or self._project_stamp(config) != self._credentials):
                raise ValueError
            entries = self._hass.config_entries.async_entries('tuya')
            accounts = [e for e in entries if e.entry_id == b.entry_id]
            if len(accounts) == 1:
                state = accounts[0].state
                if getattr(state, 'value', state) != 'loaded':
                    if self._ready:
                        self._pause(self._suspended or 'unavailable')
                    return False  # Recheck the pinned identity on the next loaded signal.
            devices = data.device_store.devices
            if resolve_device_id(entries, devices, b.mac, b.entry_id) != b.device_id:
                raise ValueError
            official = selected_device(entries, b.entry_id, b.device_id)
            identity = sha256((official['uuid'] + official['local_key']).encode()).digest()
            if self._identity is not None and identity != self._identity:
                raise ValueError
            self._identity = identity
            if detail is not None and verify_binding(
                    entries, devices, b.mac, b.entry_id, detail, b.uid) != b:
                raise ValueError
        except (AttributeError, LookupError, TypeError, ValueError, RuntimeError, PermissionError):
            self._withdraw('identity')
            return False
        return True

    def _withdraw(self, status):
        if self._api is None:
            return
        self._api = self._identity = self._credentials = None
        for remove in self._remove:
            remove()
        self._remove.clear()
        self._pause(status)

    def _pause(self, status):
        """Retire this generation even if cancellation races a quick reload."""
        self._generation = token_urlsafe(16)
        for invalidate in list(self._entry.runtime_data.cloud_flows.values()):
            invalidate(self._binding.mac)
        self._ready = False
        for timer in (self._poll, self._expiry):
            if timer:
                timer.cancel()
        self._poll = self._expiry = None
        if task := self._task:
            self._task = None
            self._retired.add(task)
            if task is not asyncio.current_task():
                task.cancel()
        self._window = ActivityWindow()
        self._coordinator.clear_cloud_reports(status)

    def retire(self) -> None:
        self._withdraw('unavailable')

    async def async_close(self) -> None:
        self.retire()
        if self._retired:
            await asyncio.gather(*self._retired, return_exceptions=True)

    def private_reports(self, *, now=None):
        """Read only the selected, still valid generation's unexpired window."""
        if not self._valid():
            return None
        now = now or utcnow()
        method, seen = self._window.latest_method(now)
        alarm = self._window.latest_alarm(now)
        rows = self._window.rows(now)
        motors = self._window.motor_reports(now)
        latest = {}
        for stamp, direction in motors:
            latest.setdefault(direction, stamp)
        return {
            **{key: latest[key].isoformat() if key in latest else '—' for key in ('locked', 'unlocked')},
            'motors': '\n\n'.join(f'{value} · {t.isoformat()}' for t, value in motors[:20]) or '—',
            'latest': f'{method} · {seen.isoformat()}' if seen else '—',
            'alert': alarm.isoformat() if alarm else '—',
            'reports': '\n\n'.join(f"{r['type']} · {r['timestamp']}" for r in rows) or '—',
        }

    def report_lifetime(self, now):
        deadline = self._window.next_expiry(now)
        return max(0, min(300, (deadline - utcnow()).total_seconds())) if deadline else 300

    def _schedule(self, delay):
        if self._interval:
            self._poll = call_later(delay, self._begin)

    def _begin(self):
        if not self._started or not self._valid():
            return None
        if self._task and not self._task.done():
            return self._task
        if self._poll:
            self._poll.cancel()
            self._poll = None
        self._task = self._entry.async_create_background_task(
            self._hass, self._cycle(), 'tuya_ble_lock_cloud', eager_start=False)
        self._task.add_done_callback(self._finished)
        return self._task

    def _finished(self, task):
        self._retired.discard(task)
        if task is self._task:
            self._task = None
            if task.cancelled():
                self._withdraw('unavailable')

    async def async_refresh(self) -> None:
        if task := self._begin():
            await asyncio.shield(asyncio.gather(task, return_exceptions=True))

    @property
    def can_check_availability(self):
        return self._ready and not self._suspended and self._api is not None

    @property
    def availability_generation(self):
        return self._generation if self.can_check_availability else None

    async def async_availability(self, authorize):
        """One manual check, isolated from monitoring state and scheduling."""
        generation = self._generation

        def guard():
            authorize()
            if (generation != self.availability_generation
                    or not self._valid() or asyncio.current_task().cancelling()):
                raise ValueError

        guard()
        results = {'cloud': 'unknown', 'remote': 'not_checked', 'users': 'not_checked'}
        for kind in ('detail', 'remote', 'users'):
            async with self._project.gate:
                guard()
                try:
                    self._project.check()
                except CloudError:
                    return dict(results, prerequisite='rate_limit')
                try:
                    value = await self._api.availability_read(self._binding.device_id, kind, guard)
                except CloudError as exc:
                    self._project.limit(exc, self._delay)
                    guard()
                    status = exc.kind if exc.kind in ('plan', 'malformed', 'rate_limit') else 'error'
                    if kind == 'detail' or isinstance(exc, PrerequisiteError):
                        return dict(results, prerequisite=status)
                    results[kind] = status
                    if exc.kind in ('rate_limit', 'token'):
                        return results
                    continue
                guard()
                if kind == 'detail':
                    if not self._valid(value):
                        raise ValueError
                    online = value.get('online')
                    if type(online) is bool:
                        results['cloud'] = 'online' if online else 'offline'
                    del value
                else:
                    results[kind] = value
        return results

    async def _read(self, method, *args):
        async with self._project.gate:
            if asyncio.current_task() is not self._task or not self._valid():
                raise asyncio.CancelledError
            self._project.check()
            failure = None
            try:
                result = await method(self._binding.device_id, *args)
            except CloudError as exc:
                failure = CloudError(exc.kind, exc.retry_after)
            except Exception:
                # Never let an unexpected transport exception reach HA's task logger.
                failure = CloudError('network')
            # A 429 still applies to siblings even if the caller was retired.
            if failure:
                self._project.limit(failure, self._delay)
            if asyncio.current_task() is not self._task or not self._valid():
                raise asyncio.CancelledError
            if failure:
                raise failure
            if not isinstance(result, dict):
                raise CloudError('malformed')
            return result

    async def _history(self, window, errors):
        end = int(utcnow().timestamp() * 1000)
        start = end - 86400000
        cursor = None
        complete = True
        for page in range(2):
            try:
                result = await self._read(self._api.history, start, end, cursor)
            except CloudError as exc:
                errors.append(exc.kind)
                return 'partial' if page else 'unavailable'
            window.merge(self._binding.device_id, result, start, end)
            if window.page_status != 'complete':
                errors.append('malformed')
            if window.page_status == 'unavailable':
                return 'partial' if page else 'unavailable'
            complete &= window.page_status == 'complete'
            if result.get('has_more') is False:
                return 'complete' if complete and not window.has_motor_conflicts else 'partial'
            if page and result.get('has_more') is True:
                break  # No third request: its cursor is irrelevant.
            key = result.get('last_row_key')
            if (result.get('has_more') is not True or not isinstance(key, str)
                    or not key.strip() or not key.isprintable()):
                errors.append('cursor')
                return 'partial'
            cursor = key
            del result
        return 'partial'

    def _set_suspension(self, reason):
        """Called synchronously after ownership validation. Copy only the changed row."""
        if self._suspended == reason:
            return
        self._generation = token_urlsafe(16)
        config = self._entry.data['cloud_monitor']
        rows = dict(config['bindings'])
        mac = self._binding.mac
        row = rows[mac] = dict(rows[mac])
        if reason in _SUSPEND:
            row['suspended'] = reason
        else:
            row.pop('suspended', None)
        self._suspended = reason
        self._hass.config_entries.async_update_entry(
            self._entry, data=dict(self._entry.data, cloud_monitor=dict(config, bindings=rows)))

    async def _cycle(self):
        errors = []
        reports = ()
        coverage = 'unavailable'
        window = deepcopy(self._window)
        try:
            detail = await self._read(self._api.detail)
            if not self._valid(detail):
                return
            del detail
            try:
                shadow = await self._read(self._api.shadow)
                reports = decode_shadow(self._binding.mac, shadow, utcnow())
                del shadow
            except CloudError as exc:
                if exc.kind in _SUSPEND:
                    raise
                errors.append(exc.kind)
            coverage = await self._history(window, errors)
        except CloudError as exc:
            errors.append(exc.kind)
        if not self._valid():
            return
        self._window = window
        state = self._coordinator.state
        shadow_ok = self._coordinator.accept_cloud_batch(reports)
        self._set_suspension(next((kind for kind in errors if kind in _SUSPEND), None))
        # Hitting the page budget alone is expected on a busy lock.
        self._delay = self._interval if shadow_ok and not errors else min(3600, self._delay * 2)
        if coverage == 'complete' and shadow_ok:
            state['cloud_last_sync'] = utcnow()
            status = 'ok'
        else:
            status = self._suspended or ('compatibility' if 'compatibility' in errors else
                                         'rate_limit' if 'rate_limit' in errors else
                                         'partial' if reports or coverage != 'unavailable' else 'unavailable')
        state.update(cloud_status=status, cloud_coverage=coverage)
        self._publish_activity()
        if not self._suspended and self._api is not None:
            self._schedule(max(self._delay, self._project.until - monotonic()))

    def _publish_activity(self):
        if not self._valid():
            return
        if self._expiry:
            self._expiry.cancel()
            self._expiry = None
        now = utcnow()
        self._coordinator.state['cloud_activity'] = len(self._window.rows(now))
        if deadline := self._window.next_expiry(now):
            self._expiry = call_later((deadline - now).total_seconds(), self._publish_activity)
        self._coordinator.async_update_listeners()
