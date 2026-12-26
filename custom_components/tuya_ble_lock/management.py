"""Private, read-only projections of the hub and local household edits."""

from datetime import datetime
import re
from unicodedata import normalize

from .cloud_api import HISTORY_CODES
from .device_profiles import H01, MONITOR_PRODUCTS
from .observations import REPORT_TIMES

_FAILURES = ('discovery', 'identity', 'connect', 'characteristics', 'subscribe', 'device info',
             'reauthentication', 'disconnect', 'security v2 required', 'security v2 credentials', 'other')


def _compact(value):
    return re.sub(r'[\s:.\-_]', '', normalize('NFKC', value).casefold())


def _display_name(coordinator, model):
    name = coordinator.device_name
    if not isinstance(name, str) or not name.strip() or not name.isprintable():
        return model
    record = coordinator.device_data
    private = [coordinator.mac,
               *(record.get(k) for k in ('uuid', 'virtual_id', 'device_id', 'login_key',
                                          'auth_key', 'product_id', 'tuya_entry_id'))]
    for key in ('virtual_id', 'login_key', 'auth_key'):
        try:
            raw = bytes.fromhex(record.get(key, '')).rstrip(b'\0')
            private.extend((raw.hex(), raw.decode('utf-8', errors='replace')))
        except (ValueError, TypeError):
            continue
    compact = _compact(name)
    for value in private:
        if isinstance(value, str) and value and _compact(value) in compact:
            return model
    return name


def _activity(target, reports, outcome):
    """Project only dated rows from the validated private history view."""
    rows = []
    for field, kind, allowed in (('motors', 'motor', ('locked', 'unlocked')),
                                 ('reports', 'access', HISTORY_CODES)):
        for line in (reports or {}).get(field, '').splitlines():
            value, _, stamp = line.partition(' · ')
            if value not in allowed:
                continue
            try:
                observed = datetime.fromisoformat(stamp)
            except ValueError:
                continue
            rows.append(dict(target=target, kind=kind, value=value, source='developer',
                             observed_at=observed.isoformat(), received_at=None))
    if outcome in ('accepted', 'rejected', 'uncertain'):
        rows.append(dict(target=target, kind='command', value=outcome, source='dispatcher',
                         observed_at=None, received_at=None))
    return rows


class Management:
    """Bind a loaded coordinator to exactly one registration for this hub lifetime."""

    def __init__(self, entry):
        self.entry = entry
        self.data = entry.runtime_data
        self.directory = self.data.directory
        self.closed = False
        self._bindings = {}
        self._subscriptions = {}
        self.confirmations = {}

    async def async_start(self):
        if not self.directory.editable or not hasattr(self.data.device_store, 'registration'):
            return
        candidates = {}
        for mac, coordinator in self.data.coordinators.items():
            identity = self._identity(mac, coordinator)
            if identity:
                candidates[identity] = (mac, coordinator)
        targets = await self.directory.async_bind(
            set(candidates), inventory_missing=self.data.device_store.inventory_missing
        )
        for identity, target in targets.items():
            self._bindings[target] = (*candidates[identity], identity)

    def _identity(self, mac, coordinator):
        store = self.data.device_store
        record = store.devices.get(mac)
        if (not isinstance(record, dict) or record is not coordinator.device_data
                or self.data.coordinators.get(mac) is not coordinator or coordinator.mac != mac
                or coordinator._stopping or record.get('product_id') not in MONITOR_PRODUCTS
                or coordinator.profile.get('monitor_only') is not True
                or coordinator.profile.get('product_id') != record['product_id']):
            return None
        return store.registration(mac)

    def resolve(self, target: str) -> object:
        if (self.closed or self.entry.runtime_data is not self.data
                or not self.directory.is_registered(target) or target not in self._bindings):
            raise ValueError('Unknown registration')
        mac, coordinator, identity = self._bindings[target]
        if identity != self._identity(mac, coordinator):
            coordinator.motor_receipts.clear()
            self.directory.invalidate(target)
            del self._bindings[target]
            raise ValueError('Changed registration')
        return coordinator

    def snapshot(self) -> dict:
        if self.closed or self.entry.runtime_data is not self.data:
            raise ValueError('Hub unavailable')
        result = self.directory.snapshot()
        locks, activity = [], []
        for target in tuple(self._bindings):
            try:
                coordinator = self.resolve(target)
            except ValueError:
                continue
            model = {'0w6ulw3t': 'B208APRO', H01: 'H01'}[coordinator.profile['product_id']]
            monitor = self.data.cloud_monitors.get(coordinator.mac)
            reports = monitor.private_reports() if monitor else None
            state = coordinator.state
            readings = {}
            for key in REPORT_TIMES:
                report = coordinator.evidence.report(key)
                readings[key] = None if not report else dict(
                    value=report.value, source=report.source, received_at=report.received_at.isoformat(),
                    observed_at=report.observed_at.isoformat() if report.observed_at else None)
            actions = {key: dict(supported=False, reason='Use Smart Life for fingerprints and PINs')
                       for key in ('enroll', 'revoke', 'read_credentials')}
            actions.update({key: dict(supported=False, reason='Import the Bluetooth keys in the integration options')
                            for key in ('lock', 'unlock')})
            actions['refresh'] = dict(supported=True, reason=None)
            coverage = state.get('cloud_coverage') if reports else None
            stage = state.get('failure_stage')
            outcome = state.get('command_outcome')
            locks.append(dict(target=target, name=_display_name(coordinator, model), model=model,
                              handle=None if coordinator.locked is None else not coordinator.locked,
                              door=None,  # No verified door-position mapping on either model.
                              outcome=outcome if outcome in ('accepted', 'rejected', 'uncertain') else None,
                              available=state.get('ble_transport') == 'authenticated',
                              failure_stage=stage if stage in _FAILURES else None,
                              coverage=coverage if coverage in ('partial', 'complete') else 'unavailable',
                              readings=readings, actions=actions))
            activity.extend({'target': target, 'kind': 'motor', 'value': value, 'source': 'ble',
                             'observed_at': None, 'received_at': received.isoformat()}
                            for value, received in coordinator.motor_receipts)
            activity.extend(_activity(target, reports, outcome))
        live = {lock['target'] for lock in locks}
        for assignment in result['assignments']:
            assignment['orphaned'] = assignment['target'] not in live
            # Local intent is never promoted by a command or history report.
            assignment['verified'] = False
        return dict(result, editable=self.directory.editable, locks=locks, activity=activity)

    def subscribe(self, update, retire):
        listeners = [coordinator.async_add_listener(update)
                     for _, coordinator, _ in self._bindings.values()]
        self._subscriptions[update] = retire

        def unsubscribe():
            self._subscriptions.pop(update, None)
            while listeners:
                listeners.pop()()

        return unsubscribe

    async def async_edit(self, revision, change, authorize):
        def check():
            authorize()
            if change.get('op') == 'assign':
                self.resolve(change.get('target'))

        try:
            await self.directory.async_apply(revision, change, check=check)
        finally:
            if not self.closed:
                for update in tuple(self._subscriptions):
                    update()

    async def async_close(self) -> None:
        self.closed = True
        for connection in self.confirmations:
            connection.subscriptions.pop(self, None)
        self.confirmations.clear()
        for retire in tuple(self._subscriptions.values()):
            retire()
        self._bindings.clear()
        await self.directory.async_drain()
