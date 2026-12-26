"""Lock settings: how each profile value is stored on the lock and in Tuya's cache."""

from dataclasses import dataclass
import struct

BOOL, VALUE, ENUM = 1, 2, 4

# On another Tuya Bluetooth lock, muting also stopped the motor. Show it, never send it.
BLOCKED = ('mute',)


@dataclass(frozen=True)
class Setting:
    key: str
    dp: int
    code: str
    kind: int
    options: tuple[str, ...] = ()
    minimum: int = 0
    maximum: int = 0
    inverted: bool = False
    writable: bool = True

    def encode(self, value) -> bytes:
        """Raise ValueError for anything this product does not list."""
        if not self.writable or value in BLOCKED or not self._valid(value):
            raise ValueError(self.key)
        if self.kind == BOOL:
            return bytes([value is not self.inverted])
        if self.kind == VALUE:
            return struct.pack('>I', value)
        return bytes([self.options.index(value)])

    def decode(self, raw: bytes):
        """Value reported by the lock, or None if it is malformed."""
        if self.kind == VALUE:
            value = int.from_bytes(raw, 'big') if len(raw) == 4 else None
        elif len(raw) != 1:
            return None
        elif self.kind == BOOL:
            value = raw[0] if raw[0] > 1 else bool(raw[0]) is not self.inverted
        else:
            value = self.options[raw[0]] if raw[0] < len(self.options) else None
        return self.valid(value)

    def from_tuya(self, value):
        """The same value as the official Tuya integration caches it, or None."""
        if self.kind == BOOL and type(value) is bool:
            value = value is not self.inverted
        return self.valid(value)

    def valid(self, value):
        return value if self._valid(value) else None

    def _valid(self, value) -> bool:
        if self.kind == BOOL:
            return type(value) is bool
        if self.kind == VALUE:
            return type(value) is int and self.minimum <= value <= self.maximum
        return isinstance(value, str) and value in self.options


@dataclass(frozen=True)
class Change:
    """One validated setting write."""

    dp: int
    kind: int
    raw: bytes


def load_settings(profile: dict) -> dict[str, Setting]:
    settings = {}
    for key, row in profile.get('settings', {}).items():
        row = dict(row, kind={'bool': BOOL, 'value': VALUE, 'enum': ENUM}[row['kind']],
                   options=tuple(row.get('options', ())))
        settings[key] = Setting(key, **row)
    return settings
