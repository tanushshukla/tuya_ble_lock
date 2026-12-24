# ICCSSI B208APRO: hybrid Home Assistant integration

## Goal and current evidence

Control each registered B208APRO (product `0w6ulw3t`, category `jtmspro`) through a native Home Assistant lock entity. Prefer local Bluetooth and use the existing official Tuya integration for capabilities it actually exposes. Preserve Smart Life registration, existing Bluetooth adapters and proxies, and the `tuya_ble_lock` domain. No new subscription, gateway or independent mobile login is required by this design.

The beta reached GATT notification subscription. The link dropped during device information exchange, before a verified session or live report. The available Tuya schema identifies potential features. It does not establish BLE payloads, cloud permissions, command direction or the meaning of a physical state. The first implementation covers authentication and native controls. Later milestones use the same safety rules.

## First milestone: authentication and native controls (0.3)

### Identity and capabilities

Start with one owner-confirmed lock. Preserve existing hub records and entity IDs. Check the selected official Tuya device, product, category and Bluetooth address. Reject duplicate records and conflicting identifiers. A matching advertisement alone cannot authorize a write. Require an authenticated device match for BLE control and an exact account/device match for cloud control. If a mapping changes, suspend affected operations pending owner confirmation. Never enroll a nearby lock automatically.

Keep a capability table per device, operation and transport. Record the supporting protocol documentation, supported values, required permissions, acknowledgement and state evidence. Treat unknown capabilities as unavailable. No generic lock profile, default check code or command from another model may supply missing behavior. Existing models retain separate profiles.

### Data flow

1. **BLE session:** Resolve a connectable adapter or proxy for the selected address, including after a late advertisement. Verify expected characteristics. Use the documented bound-device reconnect sequence with existing credentials. Validate response type, security context, request correlation and success status. On timeout, disconnect or rejection, discard that session and report the failed stage. Never fall back to activation, reset or unbound pairing.
2. **Official Tuya adapter:** Isolate access to the loaded Home Assistant Tuya integration. Inspect supported device reports, events and authorized operations. Subscribe to supported updates and unsubscribe on unload. Missing runtime data, permission loss or an unsupported API disables only the affected path. Do not assume the cloud can reach a Bluetooth-only lock. Previously provisioned local operation must remain independent of cloud availability.
3. **Per-lock coordinator:** Serialize operations for each lock. Normalize reports with source, observation time, receipt time and device identity. Reject stale, duplicate, mismatched and unauthenticated BLE reports. Preserve history separately from current state. Conflicting reports without a reliable ordering make the affected state unknown until a fresh observation resolves it.
4. **Home Assistant platforms:** Read capabilities and observations from the coordinator. Route every entity and service write through the same checks. Refresh performs reads only. Expose transport availability, authentication stage, last successful contact and sanitized failure reason separately from lock state.

### Command contract

For each explicit request, verify the operation and its direction, then select one eligible route before transmission. Prefer authenticated BLE. Permit an authorized official Tuya operation when BLE cannot serve the request and no transmission has begun. If neither route is eligible, reject the request with an actionable explanation. Do not queue commands for a later wake or reconnect.

Allow at most one dispatch per request. Reject overlapping commands for the same lock. Once transmission may have begun, a timeout, cancellation, lost acknowledgement or disconnect produces an uncertain outcome. Never replay through either transport, including after restart. Allow a read-only reconciliation. A new write requires a new explicit request. Do not log command payloads, access codes, identifiers or key material.

Expose native `lock` and `unlock` only once both directions have verified semantics and an eligible command path. Do not emulate a missing direction with a toggle or a timer. An acknowledgement records command acceptance. Only a fresh, authoritative observation of the documented locking mechanism establishes `locked` or `unlocked`. Use `unknown` for insufficient or expired evidence and `unavailable` when no eligible path is reachable. Document freshness limits from the verified reporting behavior before enabling state interpretation. Never restore an old reading as current after startup.

Show handle engagement, raw motor report, last command outcome and physical door position separately. Door position requires an independent position report. Do not infer it from a motor movement, an access event or an auto-lock interval.

### Validation and release criteria

- Use synthetic fixtures for successful, malformed, mismatched, rejected, expired and interrupted sessions. Exercise setup, reload, unload, late discovery, missing Tuya data and independent operation of two simulated locks.
- Test the complete Home Assistant entity-to-transport path. Count dispatches across both transports for simultaneous requests, lost responses, restarts and stale cloud updates. Assert zero writes from refresh, discovery and unsupported services.
- Verify that acknowledgements alone leave state unconfirmed. Test conflicting and delayed observations, freshness expiry, unavailable routes and redaction of sensitive data from diagnostics and events.
- Before live changes, back up the installation. Obtain separate owner approval for each physical test, disruptive restart, access change or automation that unlocks a door. Verify both directions on the first lock under supervision, compare reported and observed behavior, and check Smart Life still works before extending to other devices. Never change access settings to complete a test without explicit approval.
- Release controls only for verified routes. If authentication or directional semantics remain unresolved, publish the precise limitation and keep the affected operations disabled. Test HACS upgrade and rollback with a backed-up configuration before recommending migration.

## Subsequent milestones

| Target | Scope | Evidence required |
| --- | --- | --- |
| 0.4 | Battery, low-battery alerts, connection diagnostics, access history, last unlock method and time, failed attempts, alarms and automation triggers | Verified report types and timestamps. Deduplicate BLE and cloud events. Suppress duplicate triggers on history replay. Show unknown methods explicitly. |
| 0.5 | Auto-lock, delay, passage mode, PINs, temporary passwords, fingerprints and cards | Verify each supported operation, limits, authorization and readback separately. Require explicit confirmation for changes. Leave unsupported enrollment in Smart Life. Never export biometric data or persist plaintext codes in history. |
| 1.0 | Multi-lock dashboard, per-device controls, activity, battery and availability; HACS distribution | Validate isolation on additional owner-selected locks, upgrade and rollback, stale-state handling, and documented capability differences. No automatic unlocking automation is installed. |

These targets depend on device support. Each later milestone gets its own detailed design and verification before implementation. Public artifacts use synthetic data. Keep account credentials, private device identifiers and access records out of source control, logs and release notes.
