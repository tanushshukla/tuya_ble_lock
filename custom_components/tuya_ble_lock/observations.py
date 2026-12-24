"""Per-device, in-memory evidence from trusted decoders only."""

from dataclasses import dataclass, field
from datetime import datetime, timedelta

CURRENT_FIELDS = ('mechanism', 'handle', 'door')


@dataclass(frozen=True, slots=True)
class Observation:
    target: str = field(repr=False)
    source: str
    field: str
    value: object = field(repr=False)
    observed_at: datetime | None
    received_at: datetime


class Evidence:
    """Separate last readings from time-limited physical observations."""

    def __init__(self, target: str, freshness: timedelta | None = None):
        self._target = target
        self._freshness = freshness
        self._reports: dict[str, Observation] = {}
        self._require_newer: dict[str, datetime] = {}

    def accept(self, report: Observation) -> bool:
        """Return true when a reading changes or becomes indeterminate."""
        if report.target != self._target or report.source not in ('ble', 'tuya'):
            return False
        key, value = report.field, report.value
        seen, received = report.observed_at, report.received_at
        if received.utcoffset() is None or (
            seen is not None and (seen.utcoffset() is None or seen > received)
        ):
            return False
        previous = self._reports.get(key)
        if previous and received < previous.received_at:
            return False
        if key in CURRENT_FIELDS:
            if type(value) is not bool or not self._freshness:
                return False
            if seen is not None and received - seen >= self._freshness:
                return False
            if seen is None:
                # Even a first undated report prevents a delayed observation
                # from establishing state. Never use receipt time as event time.
                self._require_newer[key] = max(received, self._require_newer.get(key, received))
                if previous and value == previous.value:
                    return False
                return self._reports.pop(key, None) is not None
            if key in self._require_newer:
                if seen <= self._require_newer[key]:
                    if previous and seen >= previous.observed_at and value != previous.value:
                        del self._reports[key]
                        return True
                    return False
                del self._require_newer[key]
            if previous:
                if seen < previous.observed_at:
                    return False
                if seen == previous.observed_at:
                    if value == previous.value:
                        return False
                    self._require_newer[key] = seen
                    del self._reports[key]
                    return True
        elif key in ('battery_percent', 'motor_report'):
            maximum = 100 if key == 'battery_percent' else 1
            if type(value) is not int or not 0 <= value <= maximum:
                return False
            if previous and seen is not None:
                # An undated reading sets a receipt barrier for delayed events.
                if seen <= (previous.observed_at or previous.received_at):
                    return False
            elif previous:
                # Last reports can resume in receipt order without claiming
                # that receipt time establishes physical state.
                if received <= previous.received_at:
                    return False
                if previous.value == value:
                    # Retain the ordering barrier without publishing a duplicate.
                    self._reports[key] = report
                    return False
        else:
            return False
        self._reports[key] = report
        return True

    def value(self, key: str, now: datetime) -> object | None:
        report = self._reports.get(key)
        if not report:
            return None
        if key in CURRENT_FIELDS and not (
            report.received_at <= now < report.observed_at + self._freshness
        ):
            return None
        return report.value

    def locked(self, now: datetime) -> bool | None:
        value = self.value('mechanism', now)
        return value if isinstance(value, bool) else None

    def next_expiry(self, now: datetime) -> datetime | None:
        return min((self._reports[key].observed_at + self._freshness
                    for key in CURRENT_FIELDS if self.value(key, now) is not None),
                   default=None)
