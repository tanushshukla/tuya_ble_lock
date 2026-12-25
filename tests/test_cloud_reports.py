"""Synthetic cloud snapshots and rolling activity."""

from datetime import UTC, datetime, timedelta, timezone

import pytest

from custom_components.tuya_ble_lock.cloud_reports import ActivityWindow, decode_shadow
from custom_components.tuya_ble_lock.observations import Observation

NOW = datetime(2026, 1, 1, tzinfo=UTC)
END = 1767225600000
START = END - 86400000
MS = timedelta(milliseconds=1)
BATTERY = dict(dp_id=8, code='residual_electricity', value=0, time=END - 1)
MOTOR = dict(dp_id=47, code='lock_motor_state', value=False, time=END)


@pytest.mark.parametrize('battery,motor', [(0, False), (100, True)])
def test_shadow_types(battery, motor):
    result = {'properties': [dict(BATTERY, value=battery), dict(MOTOR, value=motor)]}
    reports = decode_shadow('target', result, NOW.astimezone(timezone(timedelta(hours=2))))
    assert reports == (
        Observation('target', 'developer', 'battery_percent', battery, NOW - MS, NOW),
        Observation('target', 'developer', 'motor_report', int(motor), NOW, NOW),
    )
    assert type(reports[1].value) is int
    assert all(r.observed_at.tzinfo is UTC and r.received_at.tzinfo is UTC for r in reports)


def test_invalid_shadow_fields():
    invalid = [dict(BATTERY, value=v) for v in (True, '1', 1.0, -1, 101, None)]
    invalid += [dict(MOTOR, value=v) for v in (0, 1, 'false', None)]
    invalid += [dict(MOTOR, time=t) for t in (
        END // 1000, END + 1, 10**100, -1, None, True, str(END), float(END),
    )]
    invalid += [None, {}, dict(BATTERY, dp_id=47), dict(MOTOR, dp_id=47.0),
                dict(MOTOR, code='residual_electricity')]
    for result in ({}, {'properties': None}, {'properties': invalid}):
        assert decode_shadow('target', result, NOW) == ()
    assert decode_shadow('target', {'properties': [BATTERY]}, NOW.replace(tzinfo=None)) == ()
    reports = decode_shadow('target', {'properties': invalid + [MOTOR]}, NOW)
    assert [r.field for r in reports] == ['motor_report']


def page(*logs):
    return {'device_id': 'example', 'logs': list(logs)}


def event(code, time=END):
    return {'code': code, 'event_time': time, 'value': 'discard-me'}


def motor(value, time=END):
    return dict(event('lock_motor_state', time), value=value)


@pytest.mark.parametrize('bad', [True, False, 1, 0, 'True', ' false', '1', None, [], {}])
def test_motor_validation(bad):
    window = ActivityWindow()
    window.merge('example', page(motor(bad)), START, END)
    assert window.page_status == 'partial'
    window.merge('example', page(motor('true', END+1), motor('false', START-1),
                                 dict(motor('false'), device_id='other')), START, END)
    assert window.motor_reports(NOW) == []


def test_motor_conflict_across_pages_and_replays():
    window = ActivityWindow()
    locked = motor('false', START+1)
    window.merge('example', page(locked, locked, motor('true')), START, END)
    assert window.page_status == 'complete'
    assert window.motor_reports(NOW) == [(NOW, 'unlocked'), (NOW-timedelta(days=1)+MS, 'locked')]
    assert not window.rows(NOW) and window.latest_method(NOW) == (None, None)
    assert window.latest_alarm(NOW) is None
    for row in (motor('true', START+1), locked):
        window.merge('example', page(row), START, END)
        assert window.page_status == 'complete' and window.has_motor_conflicts
        assert window.motor_reports(NOW) == [(NOW, 'unlocked')]
    assert window.next_expiry(NOW) == NOW + MS
    window.merge('example', page(), START+1, END+1)
    assert window.page_status == 'complete' and not window.has_motor_conflicts
    assert window.motor_reports(NOW+timedelta(days=1)) == []
    assert window.next_expiry(NOW+timedelta(days=1)) is None


def test_history_window():
    window = ActivityWindow()
    assert window.page_status == 'unavailable'
    for result in ({}, {'logs': []}, dict(page(), logs=None),
                   dict(page(event('unlock_card')), device_id='foreign')):
        window.merge('example', result, START, END)
        assert window.page_status == 'unavailable'
        assert window.rows(NOW) == []
    window.merge('example', page(), START, END)
    assert window.page_status == 'complete'
    assert window.rows(NOW) == []

    card = event('unlock_card')
    ble = event('unlock_ble')
    window.merge('example', page(
        None, {}, event('unknown'), event([]), event('alarm_lock', END + 1),
        event('alarm_lock', END - 11), event('alarm_lock', str(END)),
        dict(event('alarm_lock'), device_id='foreign'), card, ble, card,
    ), END - 10, END)
    assert window.page_status == 'partial'
    window.merge('example', page(card), START, END)
    assert window.page_status == 'complete'
    assert window.rows(NOW) == [
        {'type': 'unlock_ble', 'timestamp': NOW.isoformat()},
        {'type': 'unlock_card', 'timestamp': NOW.isoformat()},
    ]
    assert 'discard-me' not in repr(vars(window))
    assert window.latest_method(NOW) == ('unlock_ble', NOW)
    assert window.latest_alarm(NOW) is None


@pytest.mark.parametrize('older,newer', [('alarm_lock', 'unlock_password'),
                                         ('unlock_fingerprint', 'alarm_lock')])
def test_full_window_and_expiry(older, newer):
    window = ActivityWindow()
    logs = [event(newer, END - i) for i in range(21)]
    window.merge('example', page(event(older, START), event(older, START + 1), *logs), START, END)
    assert window.rows(NOW) == [
        {'type': newer, 'timestamp': (NOW - i * MS).isoformat()} for i in range(20)
    ]
    first = NOW - timedelta(days=1) + MS
    assert window.latest_method(NOW) == ((older, first) if newer == 'alarm_lock' else (newer, NOW))
    assert window.latest_alarm(NOW) == (first if older == 'alarm_lock' else NOW)
    assert window.next_expiry(NOW) == NOW + MS
    tomorrow = NOW + timedelta(days=1)
    assert window.next_expiry(NOW + MS) == tomorrow - 20 * MS
    assert window.rows(tomorrow) == []
    assert window.next_expiry(tomorrow) is None
    assert window.latest_method(tomorrow) == (None, None)
    assert window.latest_alarm(tomorrow) is None
