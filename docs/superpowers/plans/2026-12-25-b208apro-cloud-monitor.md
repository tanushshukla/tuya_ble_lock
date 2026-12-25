# B208APRO cloud monitoring implementation plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Give each selected B208APRO dated battery and motor readings and a private 24-hour activity view in Home Assistant, starting with one pilot.

**Architecture:** A hub options flow binds one EU developer project to the owner's selected official Tuya account and lock. A cancellable read-only client feeds validated reports into the existing coordinator. History stays in memory and cannot grant command capability.

**Tech Stack:** Python 3.14, Home Assistant 2026.12.3, HA-managed aiohttp session, standard library, pytest. No new dependencies.

**Spec:** [Approved monitoring design](../specs/2026-12-25-b208apro-cloud-monitor-design.md)

## Global Constraints

- Work on `feature/b208apro-cloud-monitor` in the owner's fork. Keep Security V2 separate. Component paths below are relative to `custom_components/tuya_ble_lock/`; test paths are repository-relative.
- Default off. Only owner-selected `0w6ulw3t` / `jtmspro` registrations. Preserve domain, store, IDs, Smart Life, LocalTuya and BLE behavior. No device writes, event replay, automatic enrollment or physical state inference.
- Use synthetic fixtures only. No access records, secrets, identifiers, raw responses or URLs in logs, diagnostics, commits or review material. Never copy another integration's stored credentials.
- For each red step run `.venv/bin/python -m pytest -q <listed test files>` and verify the intended failure. After each implementation rerun those files and `.venv/bin/python -m pytest -q`; require no failures, inspect warnings, check `git diff --check`, inspect staged changes for privacy and commit only that task. Independently review each commit before proceeding.

## Review Focus

1. A project contains two app users or the official account changes mid-request: discard the wrong user's data (1, 4).
2. A late cloud poll arrives while BLE is connected: preserve contact time and physical state (3).
3. A page repeats or an outage crosses the 24-hour boundary: never duplicate or retain expired rows (2, 4).
4. The project expires or hits a quota: stop automatic retries as appropriate and keep BLE available (1, 4).
5. Replacement fails or unload races a response: preserve the valid setup and prevent stale publication (4, 5).

### Task 1: Read-only client and identity

**Create:** `cloud_api.py`, `cloud_identity.py`, `tests/test_cloud_api.py`, `tests/test_cloud_identity.py`. Reuse `device_profiles.selected_device`.

- [ ] Red: `test_signed_reads` compares frozen synthetic Tuya signatures and exact sorted query strings, permits only GET on `https://openapi.tuyaeu.com`, refuses redirects and unsafe path segments, verifies 10-second timeouts and token reuse until 60 seconds before expiry. `test_errors` covers malformed success, timeout, 429 with Retry-After, 1106, 40001900, 28841002 and 28841101; assert no private marker in exceptions, repr or logs.
- [ ] Red: `test_binding` accepts a legacy padded virtual ID with a selected loaded account; reject duplicate registrations, malformed padding, conflicting stored account/address/device, changed UID, UUID, category, product, prefix or full key. Assert input records unchanged.
- [ ] Implement `CloudAPI(session, client_id: str, secret: str)` with async `detail(device_id: str) -> dict`, `shadow(device_id: str) -> dict`, `history(device_id: str, start_ms: int, end_ms: int, cursor: str | None) -> dict`. Return validated result envelopes only. Use `/v1.0/token?grant_type=1`, `/v1.0/devices/{id}`, `/v2.0/cloud/thing/{id}/shadow/properties` and `/v2.0/cloud/thing/{id}/report-logs` with Task 2 codes, `size=50`, optional `last_row_key`. Map failures to sanitized `CloudError(kind, retry_after)`; never retry inline.
- [ ] Implement `verify_binding(entries, devices: dict, mac: str, entry_id: str, detail: dict, expected_uid: str | None) -> Binding` returning immutable repr-hidden `mac, entry_id, device_id, uid`. Resolve legacy ID from exactly 22 bytes, check canonical padding and six-byte login prefix. Only initial validation accepts an unpinned nonempty UID. No retained local keys.
- [ ] Green and commit `Validate account-bound EU monitoring reads`.

### Task 2: Typed snapshots and private activity

**Create:** `cloud_reports.py`, `tests/test_cloud_reports.py`. Consume Task 1 result dictionaries and `observations.Observation`.

- [ ] Red: `test_shadow_types` accepts battery 0 and 100 and motor false; rejects bool as battery, strings, out-of-range, mismatched DP/code, seconds, invalid or future times. `test_history_window` rejects foreign device, outside-window and unknown rows; duplicate code/time collapses, same-time different codes survive. Assert latest 20 sorted, no raw value, missing history distinct from empty, no retained rows at exactly 24 hours.
- [ ] Implement `decode_shadow(mac: str, result: dict, received: datetime) -> tuple[Observation, ...]` with aware UTC times, source `developer`, DP 8 `residual_electricity` → `battery_percent`, DP 47 `lock_motor_state` → `motor_report` (strict bool converted to integer 0/1 after validation). Flag missing or invalid required fields as partial in Task 4.
- [ ] Implement per-binding `ActivityWindow.merge(device_id: str, result: dict, start_ms: int, end_ms: int) -> None` and `rows(now: datetime) -> list[dict]`. Validate `device_id`, `logs`, `event_time` and codes `unlock_fingerprint`, `unlock_password`, `unlock_card`, `unlock_ble`, `alarm_lock`. Store only type and UTC time. Prune to the rolling day, sort descending time then ascending code, expose at most 20 ISO timestamp rows; derive latest method and alarm independently across the full retained window. Never read identities from values.
- [ ] Green and commit `Normalize dated reports and redact activity history`.

### Task 3: Reconcile with local observations

**Modify:** `observations.py`, `coordinator.py`, `tests/test_observations.py`.

- [ ] Red: `test_developer_is_historical_only` sends all current-state fields and asserts rejection even with freshness configured. With an authenticated BLE fixture, apply a cloud reading and assert unchanged `last_contact`, command outcome, door, handle and mechanism. `test_report_ordering` covers delayed, identical, conflicting equal-time, conflicting undated cross-source, strictly newer resolution and cloud withdrawal with valid BLE retained.
- [ ] Extend `Evidence` for dated developer battery/motor only. Add `report(key: str) -> Observation | None` and `clear_developer() -> None`. Preserve independent local evidence and suppress conflicted values until strictly newer evidence. Keep legacy receipt ordering within BLE. Update `_accept_observation` to publish reconciled values and timestamps, including unknown; only BLE advances contact. Add `clear_cloud_reports() -> None` to recompute without developer data.
- [ ] Green and commit `Keep historical cloud readings separate from physical evidence`.

### Task 4: Scheduling, failure isolation and publication

**Create:** `cloud_monitor.py`, `tests/test_cloud_monitor.py`. **Modify:** `models.py`, `__init__.py`, `coordinator.py`.

- [ ] Red: `test_cycle` uses a fake clock and transport to check setup, default 900-second interval, manual-only idle, overlapping refresh, two-page cap, missing/repeated cursor and partial shadow/history. `test_outage` checks backoff, longer rate limits, denied access, expiry while suspended and successful recovery. `test_late_result` changes the account or unloads during each await; assert no publication, tasks, timers or secrets left after teardown.
- [ ] Implement `CloudMonitor(hass, entry, coordinator, api, binding, minutes: int)` with `start() -> None`, `async_refresh() -> None`, `async_close() -> None`. Attach monitors by MAC to `TuyaBLELockData`. Start after hub setup without blocking it. Stop on unload, setup failure and HA shutdown. Keep network waits outside BLE locks. Coalesce requests, check active generation and re-resolve binding before publishing; clear on identity loss. Revalidate detail every cycle.
- [ ] Test and implement five synthetic monitors using one project client, shared rate-limit cooldown, staggered initial reads and independent histories, failures and intervals. Read `entry.data['cloud_monitor']` containing `client_id`, `secret`, `bindings` (MAC to `entry_id`, `device_id`, `uid`, `minutes`).
- [ ] Poll shadow and a fixed 24-hour history window independently after validation. Limit to two pages. Publish `cloud_status`, `cloud_last_sync`, `cloud_coverage`, `cloud_activity`, `cloud_method`, `cloud_method_time`, `cloud_alarm_time` to coordinator state. Advance sync only on complete reads. Track `complete`, `partial`, `unavailable` coverage; retain dated data on transient failures. Schedule expiry independently of polling. Double failed intervals to 3600 seconds, honor longer Retry-After, suspend permission/plan failures until explicit retry. Never schedule periodic work at zero minutes.
- [ ] Green and commit `Schedule isolated cloud reads and cancel stale work`.

### Task 5: Configure, display and verify upgrade

**Modify:** `config_flow.py`, `sensor.py`, `button.py`, `translations/en.json`, `tests/test_upgrade.py`, `docs/b208apro-support.md`. **Create:** `tests/test_cloud_options.py`, `tests/test_cloud_entities.py`.

- [ ] Red: `test_options` verifies default off, interval choices and estimate, masked secret, explicit account selection, failed replacement preserving prior data, successful replacement, disable and restart. `test_cloud_entities` checks stable IDs, correct device, 20-row display limit, Recorder attribute exclusion, empty vs unavailable, no event firing and independent refresh. Extend disposable upgrade tests for disabled and enabled reloads, unchanged registrations and zero control requests.
- [ ] Add `async_get_options_flow` and `CloudOptionsFlow` on the single hub. Present registered lock, official account, EU client ID and password selector on first binding, backup warning, and minutes `0, 5, 15, 30, 60` (default 15; 0 manual). Sum 31-day baselines `3 × 31 × 1440 / minutes` across automatic bindings and show shared quota warning before confirmation. Validate Task 1 binding before atomic replacement using Task 4 storage. Test adding, editing and disabling a single binding preserves siblings, and disabling the last removes project data. Reload only the hub once after successful changes.
- [ ] Add selected-device diagnostic sensors keyed by Task 4 state plus `battery_report_time` and `motor_report_time`. Use existing MAC-based unique ID pattern and preserve original sensors. Label method and alarm as reports. Activity state counts displayed rows, with `rows` excluded via `_unrecorded_attributes`. Add separate `cloud_refresh` button calling only `async_refresh`. Document configuration, estimates, permission errors, delayed sync, privacy, removal and rollback.
- [ ] Green: additionally run `.venv/bin/python -m unittest discover` and `.venv/bin/python -m compileall -q custom_components/tuya_ble_lock tests`. In disposable HA, verify 0.3.0b1 → candidate → matching backup restore with original registry IDs, no private fixtures or live traffic. Commit `Expose opt-in monitoring and verify beta upgrade`.
- [ ] Review complete branch against `88f410a`, verify fork synchronization and report unresolved warnings. Hold live changes, restarts, public release and physical tests for separate gates.
