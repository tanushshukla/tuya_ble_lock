# B208APRO authentication and native controls implementation plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Deliver the 0.3 Home Assistant control path for one owner-selected lock, enabling only operations supported by documented device behavior and supervised validation.

**Architecture:** A per-lock coordinator selects one verified transport before sending. The official Tuya adapter supplements local BLE; a separate observation model tracks evidence of physical state. A dedicated native lock entity avoids the legacy optimistic timer and command retries.

**Tech Stack:** Python, Home Assistant Bluetooth and official Tuya integration, Bleak, unittest, pytest-homeassistant-custom-component in an isolated test environment.

**Spec:** [Approved hybrid design](../specs/2026-12-24-b208apro-hybrid-design.md)

## Global Constraints

- Preserve `tuya_ble_lock`, Smart Life registration, stored records, entity IDs and other product profiles. Match `0w6ulw3t` and `jtmspro` exactly.
- No new subscription, gateway, separate mobile login, generic lock command, unbound pairing, guessed payload or authentication downgrade.
- At most one command dispatch per explicit request. No automatic replay, delayed unlock, optimistic state or inference of door position.
- Use synthetic fixtures and sanitized diagnostics. Never publish raw captures, device identifiers, access records or credentials.
- Work exclusively in `tanushshukla/tuya_ble_lock`. Verify `git remote -v` before pushing. Obtain separate approval for each physical test, restart, access change or unlock automation. Back up before live changes.
- Later work has separate plans: 0.4 events and alarms, 0.5 settings and credentials, 1.0 dashboard and multi-lock rollout. Keep these writes disabled here.

## Review Focus

1. Two accounts expose the same device ID: require an unambiguous owner selection.
2. A late notification from a discarded connection cannot authenticate its replacement.
3. Revoking cloud access during setup must leave local reads working.
4. Cancellation after handing off an unlock must never trigger cloud fallback.
5. A delayed cloud report must not overwrite a newer BLE observation.

---

## File map and checks

Component paths below are relative to `custom_components/tuya_ble_lock/`; tests and docs are repository-relative. Create `capabilities.py` for route eligibility, `sharing.py` for Tuya lifecycle, `observations.py` for state evidence and `dispatch.py` for request serialization. Keep BLE framing in `ble_session.py`, lifecycle in `__init__.py`, and entity presentation in `lock.py` and `sensor.py`.

Use `python -m pytest -q <test-file>` in a clean environment with a compatible Home Assistant test harness. Use real component imports and simulated I/O. Before each commit run `python -m pytest -q`, `python -m unittest discover` and `git diff --check`; require zero failures and no whitespace errors. Stage only the named task files.

### Task 1: Identify the lock and establish evidence for each route

**Files:** Create `capabilities.py`, `docs/b208apro-support.md`, `tests/test_capabilities.py`, `requirements-test.txt`; modify `config_flow.py`, `device_profiles/__init__.py`, `device_profiles/0w6ulw3t.json`.

**Interfaces:** Consume `from_sharing(entries, device_id)` and `monitor_record(...)`. Produce `resolve_target(entries, entry_id: str, device_id: str) -> dict | None` and `Capabilities.allows(route: str, action: str) -> bool` per target. Routes: `ble`, `tuya`; actions: `read`, `lock`, `unlock`.

- [ ] Record compatible test-only dependencies and run the existing 16 tests as a baseline. Confirm the tested Home Assistant version in the support document.
- [ ] Add failing cases `test_duplicate_account_requires_selection` (`assert resolve_target(entries, '', shared_id) is None`), `test_changed_binding_blocks_writes` and `test_schema_is_not_authorization` (`assert not caps.allows('tuya', 'unlock')`). Cover mismatched product/category, duplicate addresses and legacy records.
- [ ] Run `python -m pytest -q tests/test_capabilities.py`; confirm missing selection or capability checks cause failure.
- [ ] Compare official product documentation, the installed Tuya integration's supported API and authorized read-only metadata. Record sources, required permissions, values, directional semantics, acknowledgement, freshness and outstanding evidence separately per route. Unsupported or undocumented operations stay disabled. Do not send commands to discover meanings.
- [ ] Bind new records to an explicitly selected account and device. Require confirmation of ambiguous legacy bindings before writes. Keep already provisioned BLE reads independent of Tuya startup. Intersect documented operations with current identity, permissions and availability.
- [ ] Rerun the focused tests and common checks; commit `Validate B208APRO identity and route capabilities`.

### Task 2: Verify bound BLE reconnect and isolate sessions

**Files:** Modify `ble_session.py`, `__init__.py`, `test_b208.py`, `docs/b208apro-support.md`; create `tests/test_bound_session.py`.

**Interfaces:** Consume the selected record and `Capabilities`. Retain `TuyaBLELockSession.async_connect() -> bool`; expose `authenticated: bool`, `failure_stage: str | None` and `async_control(action: str) -> bool` returning acknowledgement only.

- [ ] Add `test_old_callback_ignored` (`assert not new_session.authenticated`), `test_bound_reconnect`, `test_bad_ack`, `test_late_proxy`, `test_disconnect_clears_session` and `test_unsupported_control` (`assert transport.command_count == 0`). Include fragmented, expired, malformed and mismatched replies.
- [ ] Run `python -m pytest -q tests/test_bound_session.py`; confirm stale callback or missing session API failures.
- [ ] Compare the existing reconnect exchange with documented bound-device requirements. Bind callbacks to the active client and connection generation. Reject stale replies, clear ephemeral state on failure, retain late discovery and log only stage and error category. Keep controls blocked unless the exact authenticated route and action are evidenced. Never reuse first activation or generic DP writes.
- [ ] Rerun focused and common checks; commit `Isolate bound BLE sessions and validate acknowledgements`.

### Task 3: Connect the official Tuya adapter

**Files:** Create `sharing.py`, `tests/test_sharing.py`; modify `__init__.py`, `models.py`, `docs/b208apro-support.md`.

**Interfaces:** Consume `resolve_target` and `Capabilities`. Produce `SharingAdapter.subscribe(on_report: Callable[[dict], None]) -> Callable[[], None]`, `available: bool` and `async_control(action: str) -> bool` with the same acknowledgement contract as BLE.

- [ ] Add `test_revoke_during_setup` (`assert local.available and not adapter.available`), `test_unload_detaches_listener`, `test_wrong_device_ignored` and `test_cloud_read_only` (`assert api.command_count == 0`).
- [ ] Run `python -m pytest -q tests/test_sharing.py`; confirm adapter behavior is missing.
- [ ] Wrap only supported official integration operations. Recheck target and permissions before use. Register one listener per selected device, filter updates by binding, detach on reload/unload and clear cloud availability on permission loss. Reject any command API with undocumented dispatch or retry behavior. No cloud availability inferred from cached metadata.
- [ ] Rerun focused and common checks; commit `Isolate optional official Tuya access per lock`.

### Task 4: Reconcile observations and expose diagnostics

**Files:** Create `observations.py`, `tests/test_observations.py`; modify `coordinator.py`, `sensor.py`, `strings.json`, `translations/en.json`.

**Interfaces:** Consume verified session and adapter reports. Produce `Observation(target: str, source: str, field: str, value: object, observed_at: datetime | None, received_at: datetime)`, `Evidence.accept(report: Observation) -> bool` and `Evidence.locked(now: datetime) -> bool | None`.

- [ ] Add `test_delayed_cloud_report` (`assert evidence.locked(now) is True` after an older contradictory report), `test_unordered_conflict`, `test_expiry`, `test_restart`, `test_motor_is_not_lock_state` and `test_ack_only` (each expects `None`). Test duplicate events, wrong targets and redaction.
- [ ] Run `python -m pytest -q tests/test_observations.py`; confirm missing evidence handling.
- [ ] Normalize trusted reports at coordinator ingress. Reject stale/duplicate observations, invalidate unordered conflicts and schedule expiry using documented freshness only. With no verified freshness or meaning, return `None`. Separate motor, handle, door, battery, last contact, transport health, failure stage and command outcome. Cancel expiry callbacks on unload.
- [ ] Rerun focused and common checks; commit `Separate confirmed mechanism state from diagnostics and command results`.

### Task 5: Dispatch once through native Home Assistant controls

**Files:** Create `dispatch.py`, `tests/test_dispatch.py`, `tests/test_native_lock.py`; modify `coordinator.py`, `lock.py`, `services.py`, `__init__.py`.

**Interfaces:** Consume Tasks 1–4. Produce `Dispatcher.async_request(action: str) -> str` with `accepted`, `rejected` or `uncertain` outcomes and `B208Lock.is_locked -> bool | None`. Implement `async_lock(**kwargs) -> None` and `async_unlock(**kwargs) -> None` on the new entity.

- [ ] Add `test_cancel_after_handoff` and `test_timeout_after_send` (`assert (ble.calls, cloud.calls) == (1, 0)`), `test_cloud_preselected` (`== (0, 1)`), `test_busy_rejected`, `test_no_replay_after_restart`, `test_two_locks_isolated` and `test_refresh_never_commands` (`== (0, 0)`).
- [ ] Add Home Assistant service-level tests for both directions, setup/reload/unload, unavailable routes, missing direction, stale evidence, unsupported credential services and unchanged legacy profiles. Assert `state.state == 'unknown'` after acknowledgement with no authoritative observation and `state.state == 'unavailable'` when all eligible routes disappear.
- [ ] Run `python -m pytest -q tests/test_dispatch.py tests/test_native_lock.py`; confirm absence of safe dispatch and native entity behavior.
- [ ] Reject overlapping requests immediately. Select eligible BLE first, otherwise eligible Tuya before sending. Mark handoff before awaiting the transport; preserve uncertainty and propagate cancellation. Never retry or persist a queued action. Reconcile only through reads. Route all B208APRO control entry points through this dispatcher; deny unrelated writes.
- [ ] Register the dedicated entity only when both directions have verified semantics and eligible routes. Keep existing entity IDs stable. Use evidence for state, report rejected/uncertain outcomes as Home Assistant errors, and bypass legacy retry, restore and relock logic. Use synthetic capabilities in tests only.
- [ ] Rerun focused and common checks; commit `Route native B208APRO commands through single-dispatch coordination`.

### Task 6: Validate release eligibility

**Files:** Create `tests/test_upgrade.py`; modify `README.md`, `docs/b208apro-support.md`. Change `manifest.json` only for a qualifying release.

**Interfaces:** Exercise the existing `async_setup_entry(hass, entry) -> bool` and `async_unload_entry(hass, entry) -> bool` with the beta storage format and the Task 5 entity. The output is a per-route verification record and an upgrade decision.

- [ ] Add `test_beta_upgrade_preserves_entities`, `test_reload_does_not_dispatch` and `test_unverified_routes_stay_disabled`. Assert `before_ids == after_ids`, `assert writes == []` and `assert not unverified_controls` against a synthetic beta store.
- [ ] Run `python -m pytest -q tests/test_upgrade.py` against the candidate and verify the tests detect a deliberately invalid synthetic binding before finalizing migration checks.
- [ ] Exercise HACS upgrade and rollback in a disposable Home Assistant environment. Verify registry continuity, unloaded callbacks, sanitized diagnostics and no writes on startup. Record actual outcomes and limitations.
- [ ] Require documented directional operations before any supervised trial. A private release candidate may include a documented route only after the identity, authentication, permission and single-dispatch checks pass. Never use a test override on live hardware.
- [ ] Back up and obtain separate approval for deployment, each restart and each physical operation. Test one direction at a time on the first lock, compare authoritative reports with owner observation and verify Smart Life. Stop on ambiguity. Keep an unverified route disabled in public builds.
- [ ] Rerun common checks and `python -m compileall -q custom_components/tuya_ble_lock`. Scan the staged diff for private data. Commit `Document verified B208APRO capabilities and upgrade results` and push only to the fork. Publish controls only after the release criteria in the spec are satisfied.
