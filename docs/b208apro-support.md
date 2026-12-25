# ICCSSI B208APRO support

**Experimental passive BLE monitoring only.** Product `0w6ulw3t`, category
`jtmspro` (Residential lock pro). The beta connected and subscribed to GATT
notifications, then disconnected before a device information reply. No verified
session, live report, physical state or control result was observed.

Tested offline with Home Assistant Core **2026.12.3**, Python 3.14.11,
`tuya-device-sharing-sdk` 0.2.15 and `tuya-device-handlers` 2026.12.2.
Synthetic fixtures exercise selection and policy. No live account, diagnostics,
device or command probes were used. No model-specific manufacturer protocol or
authorized live permission evidence was available for this review.

## Selection and persistence

Select the official Tuya account by its Home Assistant entry title and suffix,
enter the virtual ID and Bluetooth address and verify both before confirming.
Setup requires the selected entry's loaded device map, matching ID, product,
category, provisioning fields and a connectable FD50 advertisement at that
address. A conflicting decoded UUID or duplicate address, ID or UUID prevents
enrollment. An advertisement cannot establish control authority.

The hub keeps the selected Tuya entry ID, device ID, category and address with
the existing monitor fields. The full local key is discarded. Legacy devices
keep their existing BLE setup without waiting for Tuya. Missing or changed
bindings require owner confirmation before any future write. No account is
chosen automatically. Reauthentication can replace account data under the same
entry ID; a matching entry alone cannot prove continuing user permission.

## Bound BLE reconnect

### Security V2 development branch (offline only)

The pilot lock advertised a bound FD50 v4 identity with Security V2 enabled.
The [TuyaOS frame control implementation](https://github.com/electron-01/TLSR8250/blob/8af57b976243995ae1bbdf58f77c8766e9c659a4/software/TuyaOS/components/tal_ble_protocol/src/tuya_ble_main.c#L736-L775)
distinguishes support from enablement. The monitor remembers enablement for the
session object's lifetime and retires an existing classic connection. With no
explicit account selection or no matching credential pair, the failure stage
is `security v2 credentials`. Refresh cannot provision credentials.

With a matching selected account, the experimental path uses the two keys from
the same runtime device following [TuyaOpen](https://github.com/tuya/TuyaOpen/blob/cd3b764643ba2b3f797dec8b4629b083cc081da1/src/tuya_cloud_service/ble/ble_cryption.c#L62-L78).
It requires a bound device-info response and correlated, single-byte already-bound
reply (2) under the V2 session flag. See the [reference firmware](https://github.com/electron-01/TLSR8250/blob/8af57b976243995ae1bbdf58f77c8766e9c659a4/software/TuyaOS/components/tal_ble_protocol/src/tuya_ble_data_handler.c#L1088-L1093).
No new credentials are persisted. Synthetic transports demonstrate the expected
exchange and filtering only. In the pilot, both the official Tuya device cache
and the [Sharing SDK](https://github.com/tuya/tuya-device-sharing-sdk) individual
device-detail response lacked a nonempty `sec_key`, `secKey`, `security_key` or
`securityKey` field. The separate read-only diagnostic verified the device ID,
UUID, product, category and local key matched before reporting absence. This
finding applies to the tested account and device. It does not establish what
other Tuya clients can access. No authenticated hardware result or control
permission has been established. Repeating the same refresh cannot supply
the missing credential.

### Classic exchange in the diagnostic prerelease

Tuya's [Device Pairing](https://developer.tuya.com/en/docs/iot-device-dev/bluetooth_software_map_bt_bonding?id=Kcmeabmo402en)
and [Bluetooth lock reference](https://developer.tuya.com/en/docs/iot/ble?id=K9ow3vcpn71ua)
require a prior binding and a key exchange before secure communication. A link
or notification subscription alone is insufficient. These sources do not
confirm the B208APRO wire format, reply timing or directional operations.

The monitor retains the beta exchange with stored credentials. It checks the
selected address, FD50 service and characteristic properties, then requests
device information under the login context. Only a matching bound reply permits
session reauthentication. Both replies must be complete and match the current
request, command and security context. The monitor accepts only a single zero
status byte for reconnect. Each exchange has a six-second local deadline.
Unexpected or interleaved replies can therefore fail closed. There is no
activation fallback. Failure or disconnect clears temporary session data;
callbacks from an earlier connection are ignored.

Offline simulations verify these checks against the beta framing only.
`authenticated` indicates a live acknowledged monitor session. It establishes
neither a model-specific control permission nor physical lock state.
`async_control` returns false without transmitting for every action.

## Official Tuya updates

For a matching loaded binding at hub setup, the adapter subscribes through
Home Assistant's dispatcher to the same per-device update signal as the
official Tuya entities. Hub unload removes the listener. An update or route
check revalidates the selected account and device; loss of the binding detaches
the listener. If Tuya was absent or the binding was lost, a hub reload is
needed to subscribe again after resolving the issue. BLE remains independent.

In Core 2026.12.3 `tuya/coordinator.py` sends changed property names and
optional DP timestamps on `TUYA_HA_SIGNAL_UPDATE_ENTITY` suffixed by device ID.
It provides neither the originating account nor the corresponding values.
Two accounts can share that signal. Use it only to recheck the binding.
The adapter forwards no observations, reports no cloud availability and sends
no commands. The generic SDK command path lacks a verified single-dispatch,
retry and acceptance contract for this lock.

## Route evidence

| Route and operation | Required evidence and values | Acknowledgement and freshness | Decision |
| --- | --- | --- | --- |
| BLE read | Owner-provisioned lock, available authenticated session. Beta parser accepts DP 8 as 1 or 4 bytes, 0–100%; DP 47 as one raw byte 0 or 1. | Passive reports only. Session acknowledgement cannot establish mechanism state. No verified reporting interval or state lifetime. | Retain beta battery and raw motor monitoring. Physical state unknown. |
| BLE lock / unlock | Each direction needs a verified model-specific payload, authenticated device match and authorization. Neither direction has a verified value or permission contract. | No verified command acknowledgement, independent state report or freshness limit. | Both disabled. |
| Tuya read | Loaded selected entry and accessible matching device metadata permit setup lookup. No confirmed B208APRO status semantics or reporting path. | SDK cache and online flag cannot establish observation time or freshness. | Identity lookup only; no state route. |
| Tuya lock / unlock | Requires current account and device, reachable lock, remote control enabled and permission for each direction. No supported directional operation or values established through HA sharing. | No verified model-specific acceptance result, authoritative readback or freshness limit. | Both disabled, even with a populated function schema. |

## Offline upgrade and rollback

**Hold migration and control releases.** Version `0.3.0b1` is a diagnostic test prerelease.
Neither BLE nor official Tuya qualifies for lock or unlock. The native lock
entity remains absent. The refresh button requests monitoring only.

Separate Home Assistant Core 2026.12.3 processes loaded local Git archives of
the beta monitoring source (`5c9fdd6`) and candidate (`bb2b89c`) against the
same disposable configuration. The controller confirmed that
`git ls-remote origin refs/tags/v0.2.0-beta.1` points to `5c9fdd6`.
HACS was absent; its download, install,
upgrade and rollback paths remain untested.

| Source and configuration | Registry entries | Active entities |
| --- | ---: | ---: |
| Beta with synthetic version 2 hub and version 1 device store | 3 | 3 |
| Candidate using the beta configuration | 11 | 11 |
| Beta using the candidate configuration | 11 | 3 |
| Beta using the restored pre-upgrade backup | 3 | 3 |

Battery, raw motor report and refresh retained their entity IDs, registry IDs,
device association and hub entry across setup and reload. Code rollback alone
left eight inactive diagnostic entries. Restoring the matching backup removed
them. Core warned that `via_device` support ends in 2027.8.0.

With mocked Bluetooth discovery returning no device and no Tuya entry, startup,
reload and unload produced no observed transport writes. Unload removed the
Bluetooth callback. Candidate tests checked diagnostic states and attributes
for synthetic identifiers and key material, and rejected both directions with
legacy records and a missing selected account. This provides no evidence of
live authentication, permissions, radio behavior or physical state.

Before any supervised trial, require product documentation for each direction
and verify identity, authentication, permission and single dispatch for the
proposed route. Never use a test override on hardware. Back up the installation
including private storage and obtain separate owner approval for deployment,
each restart and each physical operation. Test one direction at a time on the
first lock, compare fresh authoritative reports with owner observation and
verify Smart Life still works. Stop on ambiguity. Keep unverified routes
disabled and require a backed-up HACS upgrade and rollback before migration.

## Sources and limits

- [Tuya remote lock/unlock guide](https://developer.tuya.com/en/miniapp/solution-ai/ability/doorlock-solution/sdk-guide/remote.md)
  describes `openDoor` for unlock and `closeDoor` for lock, online, switch and
  permission checks, success/error handling and a Boolean DP 47 convention
  (true open, false closed) for the MiniApp solution. It does not establish
  B208APRO BLE encoding, sharing API access, mechanism state or door position.
- [Home Assistant Tuya documentation](https://www.home-assistant.io/integrations/tuya/)
  excludes the lock platform and describes `status`, `status_range` and
  `function`. The [installed integration](https://github.com/home-assistant/core/tree/2026.12.3/homeassistant/components/tuya)
  stores the listener in `entry.runtime_data`; its manager exposes `device_map`.
  This internal access must be checked again on upgrades.
- [Tuya sharing SDK](https://github.com/tuya/tuya-device-sharing-sdk), installed
  `tuya_sharing/manager.py` and `device.py`: `CustomerDevice` supplies identity
  and schema fields. `Manager.send_commands` delegates to a filtered generic
  POST with no returned device acknowledgement. Schema presence cannot prove
  command direction, authorization or Bluetooth reachability.
- Product identity and beta parser limits come from the [design](superpowers/specs/2026-12-24-b208apro-hybrid-design.md)
  and [monitor profile](../custom_components/tuya_ble_lock/device_profiles/0w6ulw3t.json).
  Retain these limits until product-specific documentation and supervised,
  owner-approved validation establish both directions and fresh state evidence.
