"""Validate dated developer reports and retain only sanitized activity."""

from datetime import UTC, datetime, timedelta
from itertools import chain

from .cloud_api import HISTORY_CODES
from .observations import Observation

_DAY = timedelta(days=1)
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


def _timestamp(ms: object) -> datetime | None:
    """Require a contemporary 13-digit millisecond timestamp, never seconds."""
    if type(ms) is not int or not 10**12 <= ms < 10**13:
        return None
    return _EPOCH + timedelta(milliseconds=ms)


def decode_shadow(mac: str, result: dict, received: datetime) -> tuple[Observation, ...]:
    """Decode each valid property independently, preserving observation times."""
    properties = result.get('properties')
    if not isinstance(properties, list) or received.utcoffset() is None:
        return ()
    received = received.astimezone(UTC)
    reports = []
    for prop in properties:
        if not isinstance(prop, dict) or type(prop.get('dp_id')) is not int:
            continue
        seen = _timestamp(prop.get('time'))
        if seen is None or seen > received:
            continue
        key = prop['dp_id'], prop.get('code')
        value = prop.get('value')
        if key == (8, 'residual_electricity') and type(value) is int and 0 <= value <= 100:
            field = 'battery_percent'
        elif key == (47, 'lock_motor_state') and type(value) is bool:
            field = 'motor_report'
            value = int(value)
        else:
            continue
        reports.append(Observation(mac, 'developer', field, value, seen, received))
    return tuple(reports)


class ActivityWindow:
    """One binding's rolling activity. Page status excludes pagination checks."""

    def __init__(self) -> None:
        self._events: set[tuple[str, datetime]] = set()
        self._motors: dict[datetime, str | None] = {}
        self.page_status = 'unavailable'

    def merge(self, device_id: str, result: dict, start_ms: int, end_ms: int) -> None:
        """Keep valid rows even on a partially malformed page."""
        self.page_status = 'unavailable'
        start, end = _timestamp(start_ms), _timestamp(end_ms)
        logs = result.get('logs')
        if (not device_id or result.get('device_id') != device_id
                or not isinstance(logs, list) or start is None or end is None or start > end):
            return
        self.page_status = 'complete'
        for row in logs:
            if not isinstance(row, dict) or row.get('device_id', device_id) != device_id:
                self.page_status = 'partial'
                continue
            code = row.get('code')
            seen = _timestamp(row.get('event_time'))
            if code not in HISTORY_CODES or seen is None or not start <= seen <= end:
                self.page_status = 'partial'
                continue
            if code == 'lock_motor_state':
                value = row.get('value')
                if value not in ('true', 'false'):
                    self.page_status = 'partial'
                    continue
                direction = 'unlocked' if value == 'true' else 'locked'
                # Keep conflicts until expiry so a replay cannot restore either side.
                if self._motors.setdefault(seen, direction) != direction:
                    self._motors[seen] = None
                continue
            self._events.add((code, seen))
        self._prune(end)

    @property
    def has_motor_conflicts(self) -> bool:
        """Retained contradictions affect coverage independently of page validity."""
        return None in self._motors.values()

    def _prune(self, now: datetime) -> None:
        cutoff = now - _DAY
        self._events = {event for event in self._events if event[1] > cutoff}
        self._motors = {t: value for t, value in self._motors.items() if t > cutoff}

    def motor_reports(self, now: datetime) -> list[tuple[datetime, str]]:
        """Newest first, before the private view's display limit."""
        self._prune(now)
        return sorted(((t, value) for t, value in self._motors.items() if value), reverse=True)

    def rows(self, now: datetime) -> list[dict]:
        """Return the newest twenty, breaking ties by ascending report code."""
        self._prune(now)
        ordered = sorted(self._events, key=lambda event: (now - event[1], event[0]))
        return [{'type': code, 'timestamp': seen.isoformat()} for code, seen in ordered[:20]]

    def latest_method(self, now: datetime) -> tuple[str | None, datetime | None]:
        """Return the latest unlock report code and time, independent of display limits."""
        self._prune(now)
        return min((event for event in self._events if event[0].startswith('unlock_')),
                   key=lambda event: (now - event[1], event[0]), default=(None, None))

    def latest_alarm(self, now: datetime) -> datetime | None:
        self._prune(now)
        return max((seen for code, seen in self._events if code == 'alarm_lock'), default=None)

    def next_expiry(self, now: datetime) -> datetime | None:
        self._prune(now)
        oldest = min(chain(self._motors, (seen for _, seen in self._events)), default=None)
        return oldest + _DAY if oldest else None
