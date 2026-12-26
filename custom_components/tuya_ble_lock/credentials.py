"""Credential identity and conditional changes. No real adapter implements this contract."""

import asyncio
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

        def same_slot(row):
            return all(row.get(k) == link.get(k) for k in ('target', 'credential_type', 'slot'))

        matches = list(filter(same_slot, records))
        link['verified'] = bool(target and link.get('member_id') and not link.get('stale')
                                and not link.get('orphaned') and sum(map(same_slot, links)) == 1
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

    def _session(self, action):
        c = self.c
        route = c._session
        binding = c.dispatcher.binding()
        scope = self.current(binding)
        generation = dispatch._generation(route)
        if (c._stopping or generation is None or not route.authenticated or not route.is_connected
                or not all(authorization.allowed(c.profile['product_id'], op, 'ble', binding)
                           for op in (action, 'list_credentials'))):
            raise PermissionError
        return scope, route, generation

    def resolve(self, target, assignment_id, action):
        session = self._session(action)
        assignment = self.directory.assignment(self.revision, target, assignment_id)
        # Synchronous, private metadata only. A reservation for enrollment or an
        # explicitly linked stable identity for removal, never a slot lookup.
        proof = session[1].credential_link(assignment_id)
        identity = _identity(proof)
        if (not identity or proof.get('authoritative') is not True or proof.get('stale') or proof.get('orphaned')
                or any(proof.get(k) != v for k, v in assignment.items())
                or action not in ('enroll_' + identity[0], 'remove_' + identity[0])
                or proof.get('present') is not action.startswith('remove_')):
            raise ValueError
        return session, Credential(target, assignment['member_id'], assignment_id, *identity)

    async def async_change(self, target: str, assignment_id: str, action: str, confirmation: str) -> str:
        if not self.pending or not self.pending[0].consume(
                confirmation, self.user_id, target, action, self.revision, assignment_id):
            raise ValueError
        c = self.c
        outcome = 'rejected'
        try:
            async with asyncio.timeout(0):
                await c._op_lock.acquire()
        except TimeoutError:
            return outcome
        try:
            session, key = self.resolve(target, assignment_id, action)
            if (session, key) != self.pending[1]:
                return outcome
            route = session[1]
            loop = asyncio.get_running_loop()
            deadline = loop.time() + dispatch.ACK_TIMEOUT_S

            def continuous():
                return (loop.time() < deadline and route is c._session and self._session(action) == session
                        and self.directory.assignment(self.revision, target, assignment_id)['member_id'] == key.member_id)

            outcome = 'uncertain'
            try:
                async with asyncio.timeout_at(deadline):
                    # Adapter must atomically compare the exact identity and send once.
                    ack = await route.async_change_credential(action, key)
                    if not continuous():
                        return outcome
                    if ack is False:
                        outcome = 'rejected'
                    if ack is not True:
                        return outcome
                    challenge = token_hex(16)
                    record = await route.async_read_credential(key, challenge)
                    if (not continuous() or not isinstance(record, dict) or record.get('challenge') != challenge
                            or record.get('complete') is not True):
                        return outcome
                    if action.startswith('enroll_'):
                        link, = reconcile([key._asdict()], [record], target)
                        if link['verified']:
                            outcome = 'accepted'
                    elif _matches(key._asdict(), record, False):
                        # Require explicit removal of the same identity, never list absence.
                        outcome = 'accepted'
            finally:
                if route is c._session and route.is_connected:
                    c._reset_idle_timer()
        except Exception:
            # No transport details, resend or fallback. Cancellation propagates.
            pass
        finally:
            c._op_lock.release()
            c.record_command_outcome(outcome)
        return outcome
