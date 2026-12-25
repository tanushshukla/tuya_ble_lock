"""Per-device, in-memory evidence from trusted decoders only."""

from dataclasses import dataclass, field
from datetime import datetime, timedelta

CURRENT_FIELDS = ('mechanism', 'handle', 'door')
REPORT_TIMES = {'battery_percent': 'battery_report_time', 'motor_report': 'motor_report_time'}


@dataclass(frozen=True, slots=True)
class Observation:
    target: str = field(repr=False)
    source: str
    field: str
    value: object = field(repr=False)
    observed_at: datetime | None
    received_at: datetime


@dataclass(slots=True)
class _Reading:
    latest: Observation
    conflicted: bool = False

    def update(self, report: Observation) -> None:
        previous = self.latest
        seen = report.observed_at
        if report.source != 'developer' and report.received_at < previous.received_at:
            return
        if seen is None:
            if report.received_at <= previous.received_at:
                return
        elif seen <= (previous.observed_at or previous.received_at):
            if seen == previous.observed_at and report.value != previous.value:
                self.conflicted = True
            return
        else:
            self.conflicted = False
        self.latest = report


class Evidence:
    """Separate last readings from time-limited physical observations."""

    def __init__(self, target: str, freshness: timedelta | None = None):
        self._target = target
        self._freshness = freshness
        self._reports: dict[str, Observation] = {}
        self._require_newer: dict[str, datetime] = {}
        self._local: dict[str, _Reading] = {}
        self._developer: dict[str, _Reading] = {}
        self._conflicts: dict[str, datetime] = {}

    def accept(self, report: Observation) -> bool:
        """Signal BLE changes locally, even when cloud reconciliation hides them."""
        if report.target != self._target or report.source not in ('ble', 'tuya', 'developer'):
            return False
        key, value = report.field, report.value
        seen, received = report.observed_at, report.received_at
        if received.utcoffset() is None or (
            seen is not None and (seen.utcoffset() is None or seen > received)
        ):
            return False
        if report.source == 'developer' and (key not in REPORT_TIMES or seen is None):
            return False
        if key in REPORT_TIMES:
            maximum = 100 if key == 'battery_percent' else 1
            if type(value) is not int or not 0 <= value <= maximum:
                return False
            return self._accept_reading(report)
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
        else:
            return False
        self._reports[key] = report
        return True

    def _local_report(self, key: str) -> Observation | None:
        reading = self._local.get(key)
        return reading.latest if reading and not reading.conflicted else None

    def _accept_reading(self, report: Observation) -> bool:
        key = report.field
        readings = self._developer if report.source == 'developer' else self._local
        lookup = self._local_report if report.source == 'ble' else self.report
        previous = lookup(key)
        if key in readings:
            readings[key].update(report)
        else:
            readings[key] = _Reading(report)
        self._reconcile(key)
        current = lookup(key)
        if previous is None or current is None:
            return previous is not current
        return previous.value != current.value or (
            current.observed_at is not None and current.observed_at != previous.observed_at
        )

    def _reconcile(self, key: str) -> None:
        local, cloud = self._local.get(key), self._developer.get(key)
        self._reports.pop(key, None)
        if not local or not cloud:
            reading = local or cloud
            if reading and not reading.conflicted:
                self._reports[key] = reading.latest
            return

        # Receipt bounds an undated observation but never dates the reading.
        left, right = local.latest, cloud.latest
        bound = left.observed_at or left.received_at
        tied = left.observed_at == right.observed_at
        unordered = left.observed_at is None and right.observed_at <= bound
        if (tied or unordered) and (left.value != right.value or local.conflicted or cloud.conflicted):
            self._conflicts[key] = bound
        winner = local if left.observed_at and left.observed_at >= right.observed_at else cloud
        if key in self._conflicts:
            if winner.latest.observed_at <= self._conflicts[key]:
                return
            del self._conflicts[key]
        if not winner.conflicted:
            self._reports[key] = winner.latest

    def report(self, key: str) -> Observation | None:
        """Return reconciled historical evidence, without inferring physical state."""
        return self._reports.get(key) if key in REPORT_TIMES else None

    def clear_developer(self) -> None:
        self._developer.clear()
        self._conflicts.clear()
        for key in REPORT_TIMES:
            self._reconcile(key)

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
