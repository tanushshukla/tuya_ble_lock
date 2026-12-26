# Lock and Unlock for B208APRO and H01

Since 0.4.0b7 both products support Lock and Unlock over the authenticated
Bluetooth Security V2 session. There is no cloud control route. Fingerprint
and PIN changes remain disabled; use Smart Life.

## Commands

The registered [B208APRO (`0w6ulw3t`)](../custom_components/tuya_ble_lock/device_profiles/0w6ulw3t.json)
and [H01 (`wzgi63aj`)](../custom_components/tuya_ble_lock/device_profiles/wzgi63aj.json)
models use the same data points from Tuya's
[Data Point Reference](https://developer.tuya.com/en/docs/iot/ble?id=K9ow3vcpn71ua).

| Action | DP | Payload | Accepted when |
| --- | --- | --- | --- |
| Lock | 46 `manual_lock` | Boolean, fixed `1` | The lock acknowledges the command |
| Unlock | 71 `ble_unlock_check` | Phone number, lock number, code, action, time | The reply matches the request and reports result `0` |

DP47 `lock_motor_state` reports the mechanism: `1` unlocked, `0` locked. The
lock entity shows the newest report while the connection that delivered it is
open, and otherwise for five minutes. After that it shows **Unknown**, because a
sleeping lock cannot report a fingerprint, key or handle use. Lock and Unlock
work in every state. Automations must treat Unknown as neither locked nor
unlocked. The state never shows whether the door is closed.

## Unlock code

The lock accepts DP71 only with the lock number and 8-character code issued to
the phone when it was paired. Smart Life relays each unlock reply to Tuya, so
Home Assistant reads both values from the last successful unlock in your own
Tuya Developer project ([`control.py`](../custom_components/tuya_ble_lock/control.py)).

- Set up Developer monitoring, then unlock each door once in Smart Life.
- The values are kept in `.storage/tuya_ble_lock.control.<entry_id>`, so Unlock
  keeps working without internet. Anyone with this file and the Bluetooth keys
  could open the door. Protect backups and never post storage files.
- Removing a lock's Bluetooth keys deletes its code on the next hub load.
  Removing the hub deletes the file. Older backups still contain it.
- Pairing a lock again changes the code. If the lock refuses the stored code,
  Home Assistant reads the current one and tries once more.

## Sending rules

- One request runs at a time per lock. It waits up to 20 seconds for its turn
  and tries up to three connections in 45 seconds before giving up.
- A command is sent once. If no clear answer arrives within 10 seconds the
  outcome is uncertain and nothing is resent. Check the door.
- The only second attempt is Unlock after an explicit refusal of the code.
- The lock entity uses Home Assistant's normal entity permissions. Lock manager
  asks for confirmation before Unlock.
- If a command fails, close Smart Life: a lock accepts one Bluetooth
  connection at a time.

## Tested

Offline tests run Home Assistant services against a simulated lock that checks
the encrypted payloads. On hardware, one B208APRO accepted Lock while already
locked, and the owner confirmed that Unlock works. All four registered locks
(two of each model) authenticated. Not every action has been tried on each lock.

## Manual Tuya availability check

An administrator can select **Check Tuya availability** on Locks or Credentials
for a lock already opted into a valid Developer monitor. This uses the existing
project and its rate limit. Each check reads fresh device detail to verify the
binding, then consults the [Smart Door Lock API](https://developer.tuya.com/en/docs/cloud/smart-door-lock?id=K9jgsgd4cgysr)
using `GET /v1.0/devices/{device_id}/door-lock/remote-unlocks` and
`GET /v1.0/devices/{device_id}/users`. There is no scheduled check or retry.
The panel shows only cloud status, remote method status and whether the user
list was empty or nonempty, or a sanitized error. Code `28841101` indicates
subscription coverage is missing for the request that returned it. A failed
prerequisite is reported separately; skipped endpoints show **not checked**.
User records are discarded. Last-check results are historical and survive
routine telemetry. They clear when the registration, eligible monitor,
session or hub changes.

An enabled method can coexist with an offline cloud report and an empty user
list. None of these proves reachability, physical state, credential presence
or absence, or permission to operate the lock. Existing fingerprints need no
re-enrollment. Bluetooth monitoring cannot establish cloud access or verify
credential slots. Tuya's [remote operation documentation](https://developer.tuya.com/en/docs/cloud/doorlock-api-remoteopen?id=Kbe2nm6j9hcsj)
limits remote locking to all-in-one Wi-Fi locks. Lock and Unlock
for both models use Bluetooth, not this API.

## Credential operations still disabled

Listing, adding and removing fingerprints or PINs needs vendor documentation for
the exact operation plus the confirmation below. Until then
[`dispatch.py`](../custom_components/tuya_ble_lock/dispatch.py) resolves no grant
for them.

| Action | Missing permission and contract | Required confirmation |
| --- | --- | --- |
| `list_credentials` | Read inventory by type and device slot | Fresh complete authoritative inventory for this registration |
| `enroll_fingerprint` | Add fingerprint with device-guided enrollment | Final result and fresh readback of assigned fingerprint slot and member link |
| `remove_fingerprint` | Delete a verified fingerprint slot | Fresh complete readback confirming removal of that fingerprint |
| `enroll_pin` | Add PIN through a safe vendor input path | Final result and fresh readback of PIN slot and member link without PIN value |
| `remove_pin` | Delete a verified PIN slot | Fresh complete readback confirming removal of that PIN credential |

Existing fingerprints need no re-enrollment. Keep PINs and biometric material
out of Home Assistant storage and logs.
