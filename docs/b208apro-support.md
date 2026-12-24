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

## Route evidence

| Route and operation | Required evidence and values | Acknowledgement and freshness | Decision |
| --- | --- | --- | --- |
| BLE read | Owner-provisioned lock, available authenticated session. Beta parser accepts DP 8 as 1 or 4 bytes, 0–100%; DP 47 as one raw byte 0 or 1. | Passive reports only. Session acknowledgement cannot establish mechanism state. No verified reporting interval or state lifetime. | Retain beta battery and raw motor monitoring. Physical state unknown. |
| BLE lock / unlock | Each direction needs a verified model-specific payload, authenticated device match and authorization. Neither direction has a verified value or permission contract. | No verified command acknowledgement, independent state report or freshness limit. | Both disabled. |
| Tuya read | Loaded selected entry and accessible matching device metadata permit setup lookup. No confirmed B208APRO status semantics or reporting path. | SDK cache and online flag cannot establish observation time or freshness. | Identity lookup only; no state route. |
| Tuya lock / unlock | Requires current account and device, reachable lock, remote control enabled and permission for each direction. No supported directional operation or values established through HA sharing. | No verified model-specific acceptance result, authoritative readback or freshness limit. | Both disabled, even with a populated function schema. |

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
