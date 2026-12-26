"""Private household names and local intentions, independent of lock credentials."""

import asyncio
from copy import deepcopy
import json
import logging
from pathlib import Path
import re
from uuid import uuid4

from homeassistant.helpers.storage import Store

from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)
_FIELDS = {
    'create': {'op', 'name'},
    'rename': {'op', 'member_id', 'name'},
    'delete': {'op', 'member_id'},
    'assign': {'op', 'member_id', 'target'},
    'unlink': {'op', 'assignment_id'},
}


class DirectoryStore:
    """Check the envelope before HA can move corrupt files or auto-migrate."""

    def __init__(self, hass, key):
        self.hass = hass
        self.key = key

    def _read_disk(self):
        try:
            envelope = json.loads(Path(self._store.path).read_bytes())
        except FileNotFoundError:
            return None
        if (not isinstance(envelope, dict)
                or any(type(envelope.get(key)) is not int or envelope[key] != 1
                       for key in ('version', 'minor_version'))
                or envelope['key'] != self.key or not isinstance(envelope['data'], dict)):
            raise ValueError('Invalid directory storage')
        return envelope['data']

    async def async_load(self):
        self._store = Store(self.hass, 1, self.key, private=True, atomic_writes=True)
        expected = await self.hass.async_add_executor_job(self._read_disk)
        data = await self._store.async_load()
        if data != expected:
            raise ValueError('Directory storage unavailable')
        return data

    async def async_check_new_inventory(self):
        """The shared inventory may have links even before any entry is loaded."""
        def registration_keys():
            try:
                return [path.name for path in Path(self._store.path).parent.iterdir()
                        if path.match(f'{DOMAIN}.directory.*.registrations')]
            except FileNotFoundError:
                return []  # First installation, before HA creates storage.

        for key in await self.hass.async_add_executor_job(registration_keys):
            if await DirectoryStore(self.hass, key).async_load():
                raise ValueError('Missing device inventory')

    async def async_save(self, data):
        # Store can log a write failure and return normally.
        # Cancellation cannot stop an executor write. Keep the directory lock
        # until it settles so a reload cannot race the file replacement.
        write = asyncio.create_task(self._store.async_save(data))
        try:
            await asyncio.shield(write)
        except asyncio.CancelledError:
            # Shield each wait from further cancellations. Collect any write
            # failure without replacing the caller's original cancellation.
            settled = asyncio.gather(write, return_exceptions=True)
            while not settled.done():
                try:
                    await asyncio.shield(settled)
                except asyncio.CancelledError:
                    continue
            raise
        if await self.hass.async_add_executor_job(self._read_disk) != data:
            raise OSError('Directory save failed')


def _valid_id(value):
    return isinstance(value, str) and re.fullmatch('[0-9a-f]{32}', value)


def _name(value):
    if not isinstance(value, str) or not 1 <= len(value.strip()) <= 100 or not value.strip().isprintable():
        raise ValueError('Invalid display name')
    return value.strip()


def _validate(data):
    if (not isinstance(data, dict) or data.keys() != {'revision', 'members', 'assignments'}
            or type(data['revision']) is not int or data['revision'] < 0
            or not isinstance(data['members'], list) or not isinstance(data['assignments'], list)):
        raise ValueError('Invalid directory')
    members = set()
    for row in data['members']:
        if (not isinstance(row, dict) or row.keys() != {'member_id', 'name'}
                or not _valid_id(row['member_id']) or row['member_id'] in members
                or _name(row['name']) != row['name']):
            raise ValueError('Invalid member')
        members.add(row['member_id'])
    assignments = set()
    links = set()
    for row in data['assignments']:
        if (not isinstance(row, dict) or row.keys() != {'assignment_id', 'member_id', 'target'}
                or not _valid_id(row['assignment_id']) or row['assignment_id'] in assignments
                or not _valid_id(row['target']) or row['member_id'] not in members
                or (row['member_id'], row['target']) in links):
            raise ValueError('Invalid assignment')
        assignments.add(row['assignment_id'])
        links.add((row['member_id'], row['target']))


class Directory:
    """Serialize local edits. Only the backend can issue or retire registrations."""

    def __init__(self, store):
        self._store = store
        self._lock = asyncio.Lock()
        self._targets: set[str] = set()
        self._registrations: dict[str, str] = {}
        self._data = {'revision': 0, 'members': [], 'assignments': []}
        self.editable = False

    def register(self) -> str:
        """Issue once per proven registration lifetime; never restore by address."""
        target = uuid4().hex
        self._targets.add(target)
        return target

    def invalidate(self, target: str) -> None:
        self._targets.discard(target)

    def is_registered(self, target: str) -> bool:
        return isinstance(target, str) and target in self._targets

    async def async_load(self) -> None:
        async with self._lock:
            self.editable = False
            self._targets.clear()
            try:
                data = await self._store.async_load()
                if data is None:
                    data = {'revision': 0, 'members': [], 'assignments': []}
                _validate(data)
            except Exception:
                _LOGGER.error('Household directory unavailable; editing disabled')
                return
            self._data = deepcopy(data)
            self.editable = True

    async def async_bind(self, identities: set[str], *, inventory_missing=False) -> dict[str, str]:
        """Reconcile at hub setup. Retired identities cannot reclaim old links."""
        async with self._lock:
            if not self.editable:
                return {}
            self.editable = False
            self._targets.clear()
            try:
                hass = self._store.hass
                store = DirectoryStore(hass, self._store.key + '.registrations')
                self._registration_store = store
                self._retirement_store = DirectoryStore(hass, store.key + '.retired')
                pending = hass.data.setdefault(DOMAIN, {}).setdefault('pending_retirements', {})
                self._retired = pending.setdefault(store.key, set())
                retired = await self._retirement_store.async_load()
                if retired is not None:
                    if any(not _valid_id(k) or v is not True for k, v in retired.items()):
                        raise ValueError('Invalid retirements')
                    self._retired.update(retired)
                saved = await store.async_load()
                # A missing file is normal on first setup, but existing registrations
                # require an explicit inventory before we can infer removals.
                if inventory_missing and saved:
                    raise ValueError('Missing device inventory')
                if saved is None:
                    saved = {}
                if (any(not re.fullmatch('[0-9a-f]{64}', k) or not _valid_id(v)
                        for k, v in saved.items()) or len(set(saved.values())) != len(saved)):
                    raise ValueError('Invalid registrations')
                current = {key: saved[key] if key in saved and saved[key] not in self._retired
                           else uuid4().hex for key in identities}
                await self._persist_registrations(saved, current)
            except Exception:
                _LOGGER.error('Registration storage unavailable; editing disabled')
                return {}
            self._registrations = current
            self._targets = set(current.values())
            self.editable = True
            return current.copy()

    async def _persist_registrations(self, previous, current):
        """Journal retirements before replacing the map. Retain the HA guard on any failure."""
        self._retired.update(set(previous.values()) - set(current.values()))
        if self._retired:
            await self._retirement_store.async_save(dict.fromkeys(self._retired, True))
        if current != previous:
            await self._registration_store.async_save(current)
        if self._retired:
            await self._retirement_store.async_save({})
            self._retired.clear()

    async def async_drain(self):
        async with self._lock:
            self.editable = False
            remaining = {key: value for key, value in self._registrations.items()
                         if value in self._targets}
            self._targets.clear()
            if remaining != self._registrations:
                try:
                    await self._persist_registrations(self._registrations, remaining)
                except Exception:
                    _LOGGER.error('Could not persist retired registrations')
            self._registrations = {}

    def snapshot(self) -> dict:
        return deepcopy(self._data)

    def assignment(self, revision, target, assignment_id):
        """Only committed local intent can anchor a separate credential proof."""
        if (not self.editable or self._lock.locked() or type(revision) is not int
                or revision != self._data['revision'] or not self.is_registered(target)):
            raise ValueError('Directory unavailable or stale revision')
        for row in self._data['assignments']:
            if row['target'] == target and row['assignment_id'] == assignment_id:
                return row.copy()
        raise ValueError('Unknown assignment')

    async def async_apply(self, revision: int, change: dict, *, check=None) -> dict:
        async with self._lock:
            if check:
                check()
            if not self.editable or type(revision) is not int or revision != self._data['revision']:
                raise ValueError('Directory unavailable or stale revision')
            if (not isinstance(change, dict) or not isinstance(change.get('op'), str)
                    or change.keys() != _FIELDS.get(change['op'])):
                raise ValueError('Invalid change')
            data = self.snapshot()
            self._apply(data, change)
            _validate(data)
            data['revision'] += 1
            try:
                await self._store.async_save(data)
            except (Exception, asyncio.CancelledError):
                # Disk may already contain this edit. Only async_load can
                # establish a safe revision for the next writer.
                self.editable = False
                raise
            self._data = data
            return self.snapshot()

    def _apply(self, data, change):
        members, links = data['members'], data['assignments']
        op = change['op']
        if op == 'create':
            members.append({'member_id': uuid4().hex, 'name': _name(change['name'])})
            return
        if op == 'unlink':
            for link in links:
                if link['assignment_id'] == change['assignment_id']:
                    links.remove(link)
                    return
            raise ValueError('Unknown assignment')
        member_id = change['member_id']
        member = next((row for row in members if row['member_id'] == member_id), None)
        if member is None:
            raise ValueError('Unknown member')
        if op == 'rename':
            member['name'] = _name(change['name'])
        elif op == 'delete':
            if any(link['member_id'] == member_id for link in links):
                raise ValueError('Member still linked')
            members.remove(member)
        elif op == 'assign':
            if not self.is_registered(change['target']):
                raise ValueError('Unknown registration')
            links.append({'assignment_id': uuid4().hex, 'member_id': member_id,
                          'target': change['target']})
