# Lock settings for B208APRO and H01

These entities appear once the lock's Bluetooth keys are imported.

| Entity | B208APRO | H01 |
| --- | --- | --- |
| Passage mode (switch) | Yes | Yes |
| Auto-lock delay (number) | 5–20 s | 1–1800 s |
| Keypad sound (select) | Mute, low, normal, high | Mute, low, normal, high |
| Voice language (select) | Yes | No |
| Unlock method (sensor, read-only) | Yes | No |

Changing the keypad sound between low and high was confirmed by one real
B208APRO. The rest has been tested against a simulated lock only. See the
[TODO](../TODO.md) for what still needs a real door.

## Mute

On another Tuya lock model, muting also stopped the motor from answering the
Lock command used here. A B208APRO that was already muted still opened and
relocked, so this does not seem to affect that model. H01 has not been checked.

After muting a lock, press Lock with the door open and check that the bolt
moves. If it does not, choose another volume.

## Passage mode

Smart Life calls this Normally Open Mode. When it is on, the lock stops locking
itself, so the door stays open after the next unlock.

> **Security:** Home Assistant sends no Lock when you turn passage mode off. The
> door can still be unlocked. Press Lock and check it.

Turning it on sends no Unlock.

The switch is a configuration entity, so turning on a whole room or area leaves
it alone and voice assistants do not get it by default. Expose it only to people
who may leave the door open.

## Where values come from

Each change is sent once. The new value appears only after the lock reports it
back; otherwise the action fails and the old value stays. Nothing is resent.

The `source` attribute shows the origin of the current value:

- `lock`: reported over Bluetooth.
- `smart_life`: relayed by the Smart Life app through the official Tuya integration.
- `restored`: the last value before Home Assistant restarted. A change made in
  Smart Life while Home Assistant was off is missed until the next report.
