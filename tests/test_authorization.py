"""Offline authorization checks for monitor registrations."""

import pytest

from custom_components.tuya_ble_lock.authorization import allowed


@pytest.fixture(params=['0w6ulw3t', 'wzgi63aj'])
def product(request):
    return request.param


@pytest.fixture
def monitor_binding(product):
    return dict(product_id=product, account_stamp='current', device_id='registered',
                ble_authenticated=True, binding_matches=True)


@pytest.mark.parametrize('route', ['ble', 'tuya'])
@pytest.mark.parametrize('action', [
    'lock', 'unlock', 'list_credentials', 'enroll_fingerprint',
    'remove_fingerprint', 'enroll_pin', 'remove_pin',
])
def test_authenticated_read_only(product, action, route, monitor_binding):
    assert not allowed(product, action, route, monitor_binding)


@pytest.mark.parametrize('change', [
    {'account_stamp': 'foreign'}, {'device_id': 'other'}, {'expires_at': 0},
    {'route': 'tuya'}, {'action': 'lock'}, {'product_id': 'other'}, {},
])
def test_grant_claims_cannot_authorize_unverified_route(product, monitor_binding, change):
    grant = dict(product_id=product, account_stamp='current', device_id='registered',
                 action='unlock', route='ble', expires_at=4102444800, verified=True)
    assert not allowed(product, 'unlock', 'ble', monitor_binding | {'grant': grant | change})


def test_unknown_scope_and_missing_binding(product, monitor_binding):
    assert not allowed('unknown', 'lock', 'ble', monitor_binding)
    assert not allowed(product, 'toggle', 'ble', monitor_binding)
    assert not allowed(product, 'unlock', 'unknown', monitor_binding)
    assert not allowed(product, 'unlock', 'tuya', {})


def test_guards_before_synthetic_verifier(monkeypatch, product, monitor_binding):
    from custom_components.tuya_ble_lock import authorization

    calls = []

    def verify(binding):
        calls.append(binding)
        return True

    monkeypatch.setattr(authorization, '_VERIFIERS', {
        (product, 'unlock', 'ble'): verify, ('unknown', 'unlock', 'ble'): verify,
        (product, 'toggle', 'ble'): verify, (product, 'unlock', 'other'): verify})
    binding = monitor_binding | {'grant': True}
    assert not allowed(product, 'unlock', 'ble', monitor_binding)
    assert not allowed(product, 'unlock', 'ble', binding | {'product_id': 'foreign'})
    assert not allowed('unknown', 'unlock', 'ble', binding | {'product_id': 'unknown'})
    assert not allowed(product, 'toggle', 'ble', binding)
    assert not allowed(product, 'unlock', 'other', binding)
    assert not calls
    assert allowed(product, 'unlock', 'ble', binding)
    assert calls == [binding]
