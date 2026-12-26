"""Credential identity and conditional changes. No real adapter implements this contract."""

from secrets import token_hex
from typing import NamedTuple

from . import authorization, dispatch


class Credential(NamedTuple):
    target: str
    member_id: str
    assignment_id: str
    credential_type: str
    slot: int
    credential_id: str


def _identity(row):
    kind, slot, identity = row.get('credential_type'), row.get('slot'), row.get('credential_id')
    if (kind in ('pin', 'fingerprint') and type(slot) is int and slot >= 0
            and isinstance(identity, str) and identity.strip()):
        return kind, slot, identity
    return None


def _matches(link, record, present):
    return (record.get('authoritative') is True and not record.get('stale') and not record.get('orphaned')
            and record.get('present') is present and record.get('target') == link['target']
            and all(record[k] == link.get(k) for k in ('member_id', 'assignment_id') if k in record)
            and _identity(link) is not None and _identity(record) == _identity(link))


def reconcile(links: list[dict], records: list[dict], target: str) -> list[dict]:
    """Reconcile explicit links, never assign by slot. A failed match needs a new link."""
    result = []
    for original in links:
        link = original.copy()
        result.append(link)
        if link.get('target') != target:
            continue

        def claims_slot_or_identity(row):
            return (row.get('target') == target and row.get('credential_type') == link.get('credential_type')
                    and (row.get('slot') == link.get('slot')
                         or row.get('credential_id') == link.get('credential_id')))

        matches = list(filter(claims_slot_or_identity, records))
        link['verified'] = bool(target and link.get('member_id') and not link.get('stale')
                                and not link.get('orphaned') and sum(map(claims_slot_or_identity, links)) == 1
                                and len(matches) == 1 and _matches(link, matches[0], True))
        if not link['verified']:
            link['stale'] = True
    return result


class CredentialChanges:
    """One socket request. Only a trusted adapter can resolve a confirmed link or reservation."""

    def __init__(self, coordinator, directory, revision, current, user_id, pending=None):
        self.c = coordinator
        self.directory = directory
        self.revision = revision
        self.current = current
        self.user_id = user_id
        self.pending = pending

    def _authorized_scope(self, action, binding):
        c = self.c
        scope = self.current(binding)
        if c._stopping or not all(authorization.allowed(c.profile['product_id'], op, 'ble', binding)
                                  for op in (action, 'list_credentials')):
            raise PermissionError
        return scope

    def resolve(self, target, assignment_id, action):
        c = self.c
        scope = self._authorized_scope(action, c.dispatcher.binding())
        route = c._session
        generation = dispatch._generation(route)
        if generation is None or not route.authenticated or not route.is_connected:
            raise PermissionError
        assignment = self.directory.assignment(self.revision, target, assignment_id)
        # Synchronous, private metadata only. A reservation for enrollment or an
        # explicitly linked stable identity for removal, never a slot lookup.
        proof = route.credential_link(assignment_id)
        identity = _identity(proof)
        if (not identity or proof.get('authoritative') is not True or proof.get('stale') or proof.get('orphaned')
                or any(proof.get(k) != v for k, v in assignment.items())
                or action not in ('enroll_' + identity[0], 'remove_' + identity[0])
                or proof.get('present') is not action.startswith('remove_')):
            raise ValueError
        return (scope, route, generation), Credential(target, assignment['member_id'], assignment_id, *identity)

    async def async_change(self, target: str, assignment_id: str, action: str, confirmation: str) -> str:
        if not self.pending or not self.pending[0].consume(
                confirmation, self.user_id, target, action, self.revision, assignment_id):
            raise ValueError
        (scope, confirmed_route, generation), key = self.pending[1]

        def select():
            (current, route, counter), resolved = self.resolve(target, assignment_id, action)
            if (route is not confirmed_route or counter != generation or current != scope or resolved != key):
                return None
            return route, counter

        def authorize(binding):
            return (self._authorized_scope(action, binding) == scope
                    and self.directory.assignment(self.revision, target, assignment_id)['member_id'] == key.member_id)

        async def readback(route):
            challenge = token_hex(16)
            record = await route.async_read_credential(key, challenge)
            if (not isinstance(record, dict) or record.get('challenge') != challenge
                    or record.get('complete') is not True):
                return False
            if action.startswith('enroll_'):
                link, = reconcile([key._asdict()], [record], target)
                return link['verified']
            # Require explicit removal of the same identity, never list absence.
            return _matches(key._asdict(), record, False)

        # Adapter must atomically compare the exact identity and send once.
        return await self.c.dispatcher._async_guarded(
            select, lambda route: route.async_change_credential(action, key), authorize, readback=readback)
