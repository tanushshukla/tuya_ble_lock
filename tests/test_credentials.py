"""Synthetic credential proofs; no vendor access or credential material."""

import asyncio
from unittest.mock import AsyncMock

import pytest
from test_dispatch import Route
from test_management import connection, offline, request
from test_upgrade import installation

from custom_components.tuya_ble_lock import authorization, dispatch, management_ws
from custom_components.tuya_ble_lock.credentials import reconcile


LINK = dict(target='front', member_id='jo', credential_type='fingerprint', slot=2,
            credential_id='original', verified=True)
RECORD = dict(LINK, authoritative=True, present=True)


@pytest.mark.parametrize('change', [dict(credential_id='replacement'), dict(credential_id=None),
                                    dict(target='back'), dict(slot=True), dict(credential_type='pin'),
                                    dict(authoritative=False), dict(present=False), dict(stale=True),
                                    dict(member_id='other')])
def test_reused_slot(change):
    link, = reconcile([LINK], [dict(RECORD, **change)], 'front')
    assert link['verified'] is False
    assert not reconcile([link], [RECORD], 'front')[0]['verified']


def test_other_lock():
    sibling = dict(LINK, target='back')
    link, other = reconcile([dict(LINK, verified=False), sibling], [RECORD], 'front')
    assert link['verified'] is True and other == sibling
    assert not reconcile([LINK], [RECORD, RECORD], 'front')[0]['verified']
    assert not reconcile([LINK], [], 'front')[0]['verified']
    assert not any(row['verified'] for row in reconcile([LINK, dict(LINK, member_id='other')], [RECORD], 'front'))


async def prepare(hass, entry, monkeypatch):
    conn = await connection(hass)
    manager = entry.runtime_data.management
    target = manager.snapshot()['locks'][0]['target']
    c = manager.resolve(target)
    data = await manager.directory.async_apply(0, dict(op='create', name='Jo'))
    member = data['members'][0]['member_id']
    data = await manager.directory.async_apply(1, dict(op='assign', member_id=member, target=target))
    assignment, = data['assignments']
    fields = dict(target=target, assignment_id=assignment['assignment_id'], revision=2,
                  action='remove_fingerprint')
    route = Route('ble')
    monkeypatch.setattr(c, '_session', route)
    proof = dict(RECORD, **assignment)
    route.credential_link = lambda key: proof.copy()
    route.async_change_credential = AsyncMock(return_value=True)
    route.async_read_credential = AsyncMock(return_value=None)
    product = c.profile['product_id']
    binding = dict(product_id=product, registration=manager.data.device_store.registration(c.mac),
                   account_stamp='original', grant=True)
    monkeypatch.setattr(dispatch, '_binding', lambda _: binding.copy())
    monkeypatch.setattr(management_ws, '_human_origin', lambda _: True)
    monkeypatch.setattr(management_ws, '_permitted_entity', lambda *_: 'lock.fixture')
    request(hass, entry, conn, 'credential_confirm', **fields)
    assert not conn.sent[-1]['success']
    monkeypatch.setattr(authorization, '_VERIFIERS', {
        (product, action, 'ble'): lambda _: True
        for action in ('remove_fingerprint', 'list_credentials', 'enroll_fingerprint', 'enroll_pin')})
    return conn, fields, route, proof, c, binding


@offline
async def test_sensitive_input(tmp_path, monkeypatch, caplog):
    async with installation(tmp_path) as (hass, entry, *_):
        conn, fields, route, *_ = await prepare(hass, entry, monkeypatch)
        services = []
        hass.bus.async_listen('call_service', lambda event: services.append(event.data))
        for field in ('pin', 'template'):
            request(hass, entry, conn, 'credential_confirm', **fields, **{field: 'fixture-sensitive'})
            assert not conn.sent[-1]['success']
            request(hass, entry, conn, 'edit', revision=2,
                    change={'op': 'create', 'name': 'Jo', field: 'fixture-sensitive'})
            await hass.async_block_till_done()
            assert not conn.sent[-1]['success']
        route.async_change_credential.assert_not_called()
        assert 'fixture-sensitive' not in str((caplog.text, conn.logger.mock_calls, conn.sent, services,
                                               entry.runtime_data.management.snapshot()))
        conn.async_handle_close()


@pytest.mark.parametrize('case', ['missing', 'partial', 'stale', 'reconnect', 'replaced', 'busy',
                                  'account', 'revision', 'other_assignment', 'removed', 'enrolled',
                                  'wrong_member', 'wrong_link', 'timeout', 'lost_account', 'cancel',
                                  'slot_changed', 'enroll_pin', 'orphaned'])
@offline
async def test_missing_readback(tmp_path, monkeypatch, case):
    async with installation(tmp_path) as (hass, entry, *_):
        conn, fields, route, proof, c, binding = await prepare(hass, entry, monkeypatch)
        enrolling = case in ('enrolled', 'enroll_pin')
        if enrolling:
            proof['credential_type'] = 'pin' if case == 'enroll_pin' else 'fingerprint'
            fields['action'] = 'enroll_' + proof['credential_type']
            proof['present'] = False
        request(hass, entry, conn, 'credential_confirm', **fields)
        fields['token'] = conn.sent[-1]['result']['token']
        timed_out = asyncio.Event()

        async def readback(key, challenge):
            assert c._op_lock.locked()
            if case == 'missing':
                return None
            if case == 'reconnect':
                route.connection_generation += 1
            elif case == 'wrong_member':
                proof['member_id'] = 'different'
            elif case == 'wrong_link':
                proof['assignment_id'] = 'different'
            elif case == 'lost_account':
                binding['account_stamp'] = 'different'
            elif case == 'timeout':
                try:
                    await asyncio.Event().wait()
                finally:
                    timed_out.set()
            elif case == 'cancel':
                raise asyncio.CancelledError
            return dict(proof, present=enrolling, complete=case != 'partial',
                        challenge='old' if case == 'stale' else challenge)

        route.async_read_credential.side_effect = readback
        if case == 'replaced':
            proof['credential_id'] = 'replacement'
        elif case == 'slot_changed':
            proof['slot'] += 1
        elif case == 'orphaned':
            proof['orphaned'] = True
        elif case == 'busy':
            await c._op_lock.acquire()
        elif case == 'account':
            binding['account_stamp'] = 'different'
        elif case == 'revision':
            await entry.runtime_data.directory.async_apply(2, dict(op='create', name='Other'))
        elif case == 'other_assignment':
            fields['assignment_id'] = '0' * 32
        elif case == 'timeout':
            monkeypatch.setattr(dispatch, 'ACK_TIMEOUT_S', 0.02)
        request(hass, entry, conn, 'credential_change', **fields)
        if case == 'timeout':
            await asyncio.wait_for(timed_out.wait(), 1)
        await hass.async_block_till_done()
        if case == 'busy':
            c._op_lock.release()
        outcome = conn.sent[-1].get('result', {}).get('outcome', 'rejected')
        if case in ('replaced', 'busy', 'account', 'revision', 'other_assignment', 'slot_changed', 'orphaned'):
            assert outcome == 'rejected'
            route.async_change_credential.assert_not_called()
        else:
            if case == 'cancel':
                assert c.state['command_outcome'] == 'uncertain'
            elif enrolling or case == 'removed':
                assert outcome == 'accepted'
            else:
                assert outcome == 'uncertain'
            request(hass, entry, conn, 'credential_change', **fields)
            assert not conn.sent[-1]['success']
            route.async_change_credential.assert_awaited_once()
            action, key = route.async_change_credential.await_args.args
            assert action == fields['action'] and key.slot == 2 and key.credential_id == 'original'
            assert key.assignment_id == fields['assignment_id'] and key.target == fields['target']
            assert not c._op_lock.locked()
        assert 'credential_id' not in str(conn.sent)
        conn.async_handle_close()
