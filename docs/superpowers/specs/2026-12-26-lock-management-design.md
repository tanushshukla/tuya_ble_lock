# Home Assistant lock management and control

## Scope and acceptance

Extend the existing `tuya_ble_lock` hub to manage registered B208APRO and H01 locks from Home Assistant. Use existing Bluetooth hardware, preserve Smart Life pairing and avoid new subscriptions. Keep the existing dashboards, entity IDs, bindings and cloud settings intact. New registrations appear through the existing setup flow. No automatic enrollment, unlocking automations or changes to passage mode or auto-lock.

Deliver the panel independently of device write support. Full control requires verified Lock and Unlock for each supported model. Full credential management requires authorized enrollment, deletion and readback for each credential type. Track any unavailable operation as outstanding; a disabled button or local record cannot satisfy these criteria.

## Panel and authorization

Register a separate admin-only sidebar panel with bundled assets on hub setup. Remove it and release listeners on unload. Use Home Assistant's authenticated WebSocket API with server-side admin checks on every panel request, including subscriptions. Resolve targets against the current hub registrations on the server. Reject stale, ambiguous or foreign references. Never send transport credentials or raw payloads to the browser.

- **Locks:** show each lock's name, model, Bluetooth status, last battery and motor observations with source and receipt time. Offer read-only refresh. Show Lock and Unlock separately with the target name and confirmation. Explain unavailable actions.
- **Members:** maintain one private household directory. Show linked locks and distinguish intended assignments from confirmed device records.
- **Credentials:** show per-lock fingerprint and PIN slots, member links, source and last verification where supported. Provide guided, device-specific enrollment and revocation only when authorized.
- **Activity:** separate observed motor transitions, reported access events and command outcomes. Label delayed uploads and gaps. Show a member only for a verified credential match. Never infer identity from a motor change.
- **Settings:** show readiness and failure reasons per lock. Reuse existing configuration and persistent listening options. Leave listening off by default and preserve existing cloud polling limits.

## Shared directory and device records

Use versioned Home Assistant private storage scoped to the hub, with generated member IDs and display names. Link each assignment to a registration identity, credential type and device slot when verified. Keep local intentions separate from device observations. Serialize updates and reject stale revisions. Never merge by name or slot number across locks. Invalidate links on identity change, removal or slot reuse; require renewed confirmation before attributing activity. Do not silently reattach orphaned links.

Adding a person grants no access. Unlinking or deleting local data never revokes access. Warn before unlinking and block deletion while links remain. Require explicit confirmation per person, lock and credential for physical changes. Use only vendor-supported enrollment at the device or a verified authorized API. Never store PIN values, biometric templates or Smart Life passwords in the directory, frontend persistence, logs, events or history. Avoid PIN submission via recorded service calls. If a safe input path is unavailable, direct enrollment to Smart Life and leave verification pending.

## Control and verification

Maintain a per-model, per-action capability check using documented command semantics, current account and registration identity, and required authorization. Bluetooth authentication alone grants monitoring only. Both models start with writes disabled. No guessed identifiers, cross-model payloads or replay. Prefer a verified local route. An official Tuya route may be selected before dispatch only when independently authorized and verified for the requested action. Never change cloud monitoring opt-ins to enable control.

Use the existing per-lock dispatcher. Validate permissions and the current target again immediately before transmission. Reject concurrent requests, stale confirmations and duplicate submissions. Send once; after handoff, timeout, cancellation, disconnect or lost acknowledgement yields an uncertain outcome with no resend or transport switch. Credential mutations follow the same serialization and uncertainty rules. Require fresh authoritative readback to mark access granted or revoked.

Expose native Home Assistant lock entities only with a verified state contract and authorized actions. Enforce Home Assistant entity permissions and explicit admin authorization for writes across entry points, including direct services. Reject unattended or unattributed writes. Command acceptance alone never updates physical state. Show last observed handle engagement separately from door position. Stale or missing evidence remains unknown. A motor report alone cannot establish a closed door. Keep unverified door signals unmapped.

## Verification and rollout

1. Test setup, reload, unload, admin isolation, stale requests, directory persistence, slot collisions, removal and re-registration with synthetic fixtures. Exercise frontend states for missing reports, offline locks and unsupported actions.
2. Simulate authorization denial, concurrent commands, account changes, duplicate requests, late events, timeout and disconnect. Assert zero unauthorized transmissions, at most one authorized handoff and no optimistic state. Check logs, history and diagnostics for secrets.
3. Retain monitor-only behavior until each operation has a documented authorization path. Validate supported commands in explicitly supervised open-door trials, one model and direction at a time. Compare actual outside-handle behavior with fresh reports. Test credential writes only with separate approval and a reversible test credential. Record sanitized outcomes and unresolved capabilities.
4. Back up private configuration, registries, directory, dashboards and component together before deployment. Verify configuration, obtain fresh approval for any Core restart, and compare existing entities and integrations afterward. Roll back code and matching storage together; never downgrade H01 registrations into a generic control profile. Restore temporary listening settings after tests.
