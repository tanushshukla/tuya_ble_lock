from unittest.mock import patch

import pytest

from custom_components.tuya_ble_lock.confirmation import Confirmations


@pytest.mark.parametrize('index,wrong', list(enumerate(['other', 'second', 'lock', 3, None])))
def test_exact_request(index, wrong):
    session = Confirmations()
    args = ['user', 'target', 'unlock', 2, 'assignment']
    token = session.issue(*args)
    changed = args.copy()
    changed[index] = wrong
    assert not session.consume(token, *changed)
    assert not session.consume(token, *args)


def test_session_and_deadline():
    session = Confirmations()
    args = ('user', 'target', 'lock', 1)
    with patch('custom_components.tuya_ble_lock.confirmation.monotonic', return_value=0) as clock:
        token = session.issue(*args)
        assert not Confirmations().consume(token, *args)
        clock.return_value = 30
        assert not session.consume(token, *args)
        token = session.issue(*args)
        clock.return_value = 59
        assert session.consume(token, *args)
        assert not session.consume(token, *args)
