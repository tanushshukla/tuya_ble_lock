# Lock operation authorization — 2026-12-26

Both products remain monitor-only. All seven operations below are outstanding
on both `ble` and `tuya`, including credential listing. Passive BLE reports
continue under the existing session checks.

## Evidence and platform limits

| Product | Prior product evidence | Unresolved |
| --- | --- | --- |
| [B208APRO](../custom_components/tuya_ble_lock/device_profiles/0w6ulw3t.json) | Official schema includes DP46 and DP71. The monitor maps DP8 and DP47. | Field presence establishes neither direction-specific control nor credential access. |
| [H01](../custom_components/tuya_ble_lock/device_profiles/wzgi63aj.json) | Only DP8, DP47 and DP40 verified; the monitor maps DP8 and DP47. | No verified management contract. DP40 remains unmapped. |

Product evidence comes from prior checks; no private account schemas are
published here. Vendor investigation is pending. No grant for Linux BLE has
been confirmed. No independently authorized Tuya API for these operations
has been established for either product.

- Tuya's [Data Point Reference](https://developer.tuya.com/en/docs/iot/ble?id=K9ow3vcpn71ua)
  describes generic device protocol concepts including hardware IDs, validity
  periods and enrollment progress. It cannot establish a product's implementation.
- [Bluetooth Smart Lock](https://developer.tuya.com/en/docs/app-development/bluetoothlock?id=Ka6o1i4rkvfhc)
  describes the Android Smart App SDK, including synchronization, Bluetooth
  connection and result callbacks. Android app access does not confer a Home
  Assistant authorization on Linux or an independent cloud permission.

## B208APRO manual Lock (offline Bluetooth contract only)

Tuya's [Manual locking DP definition](https://developer.tuya.com/en/docs/iot/ble?id=K9ow3vcpn71ua)
specifies DP46 Boolean, fixed `1` for Lock. The DP46 Boolean response means
`0` failure or `1` success. Sending `0` is not a documented Unlock command.
The [Android SDK](https://developer.tuya.com/en/docs/app-development/bluetoothlock?id=Ka6o1i4rkvfhc)
lists `bleManualLock` separately from `bleUnlock(lockUserId)`. B208APRO's
schema includes DP46. App support grants Home Assistant no access. Neither
H01 support nor a B208APRO Unlock contract follows from this evidence.

The [offline adapter](../custom_components/tuya_ble_lock/manual_lock.py) models
one exchange with decoded booleans. A future transport must independently
correlate a fresh response to that exact request and preserve all candidates,
including duplicates. Request identity is local to the test exchange. No wire
correlation mechanism has been verified. A DP presence check, cached value,
unsolicited report, ambiguous or malformed reply, or loss of session continuity
leaves the outcome uncertain. There is no retry. A successful response means
accepted; physical lock state remains unconfirmed.

Production has no binding, verifier or transport for this contract. Product
firmware behavior, authorized Linux access, response attribution and independent
state verification remain outstanding. Human confirmation is still required.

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
limits remote locking to all-in-one Wi-Fi locks. Neither Bluetooth model has
a confirmed Lock route.

## Required evidence for each product and route

Each row requires vendor documentation for the exact operation on that
product and platform, plus a current vendor grant scoped to the account,
registration, action and route. The table describes requirements; vendor
scope names and grant formats remain unconfirmed.

| Action | Missing permission and contract | Required confirmation |
| --- | --- | --- |
| `lock` | Explicit lock direction | Fresh authoritative locked-state evidence and supervised outside-handle validation |
| `unlock` | Explicit unlock direction | Fresh authoritative unlocked-state evidence and supervised outside-handle validation |
| `list_credentials` | Read inventory by type and device slot | Fresh complete authoritative inventory for this registration |
| `enroll_fingerprint` | Add fingerprint with device-guided enrollment | Final result and fresh readback of assigned fingerprint slot and member link |
| `remove_fingerprint` | Delete a verified fingerprint slot | Fresh complete readback confirming removal of that fingerprint |
| `enroll_pin` | Add PIN through a safe vendor input path | Final result and fresh readback of PIN slot and member link without PIN value |
| `remove_pin` | Delete a verified PIN slot | Fresh complete readback confirming removal of that PIN credential |

`allowed(product, action, route, binding)` requires a server-resolved
`product_id` and `grant`. Its verifier registry is empty. A future verifier
must independently match the live account and registration, validate grant
authenticity, scope, expiry and revocation, and reject stale or ambiguous
targets. Recheck immediately before dispatch alongside admin permission and
explicit confirmation for physical changes. Never infer access from a session,
schema or caller-provided flags. Never reuse another model's commands.

Acceptance alone leaves state unconfirmed. A motor observation cannot establish
door closure. After handoff, lost confirmation means uncertain outcome; do not
resend or switch routes. Use Smart Life for enrollment while verification is
pending. Keep PINs and biometric material out of Home Assistant storage and logs.
