# TODO: B208APRO and H01 features

What Smart Life offers for these locks and where Home Assistant stands. Data
point (DP) numbers come from the official Tuya integration's diagnostics for
both models. "Built" means covered by simulated-lock tests only.

## Built, waiting for a test on a real door

- [ ] **Passage mode** (Normally Open Mode), DP33 `automatic_lock`, inverted. Both models.
  - [ ] Confirm the lock reports DP33 back after a write. If it only acknowledges, the change shows an error.
  - [ ] B208APRO: DP32 `reverse_lock` changed together with DP33 in Smart Life. Check that writing DP33 alone is enough.
  - [ ] Check whether Lock ends passage mode or only locks until the next unlock.
- [ ] **Auto-lock delay**, DP36 `auto_lock_time`. B208APRO 5–20 s, H01 1–1800 s.
- [ ] **Keypad sound**, DP31 `beep_volume`: mute, low, normal, high. Low and high confirmed on one B208APRO.
  - [ ] Mute: check that Lock (DP46) still moves the bolt. On another Tuya lock it did not. A muted B208APRO opened and relocked; H01 is unchecked.
- [ ] **Voice language**, DP28 `language`. B208APRO only.
- [ ] **Unlock method** (single or two credentials), DP34 `unlock_switch`. B208APRO only, shown but not changeable.

## Next: needs a capture from a real lock

- [ ] **Who unlocked**: method and user number. DP12 fingerprint, 13 PIN, 14 one-time code, 15 card, 19 Bluetooth, 55 temporary code, 62 remote.
- [ ] **Alerts**, DP21 `alarm_lock`: wrong finger, PIN or card and low battery. H01 lists ten more, such as pry and tongue not out.

Both need to tell a new event from an old value the lock repeats on connection.
Without that, Home Assistant could log an unlock that never happened. To
capture: turn on debug logging and the persistent connection, reconnect, then
unlock once with a known fingerprint. The log lists reported DP numbers only.

## Later: separate project

- [ ] **Temporary codes**, DP51–53. B208APRO only; H01 lists none.
- [ ] **Members, fingerprints, PINs and cards**, DP1–3 and 54. See [credential limits](docs/lock-authorization.md#credential-operations-still-disabled).
- [ ] **Offline codes**, DP64–67.

The payload formats are not verified for these models.

## Not planned

- **Door open or closed**: B208APRO has no sensor. H01 lists DP40 `closed_opened`, but both locks report `unknown`.
- **Smart Scenes**: use Home Assistant automations.
