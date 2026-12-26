# Lock Management Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Give admins a usable household directory and five-section panel for existing locks without waiting for physical write support.

**Architecture:** One private directory per hub backs an authenticated WebSocket API. A bundled custom element reads sanitized snapshots and subscriptions; device actions remain unavailable until the [control plan](2026-12-26-lock-control.md) verifies them.

**Tech Stack:** Home Assistant Store, websocket_api, panel_custom, Python asyncio, browser ES modules, pytest and Node test runner.

**Spec:** [Approved design](../specs/2026-12-26-lock-management-design.md)

## Global Constraints

- Preserve Smart Life pairing, existing dashboards, entity IDs, bindings and cloud settings.
- No automatic enrollment, new subscriptions, external assets or device writes.
- Never store PIN values, biometric templates or Smart Life passwords in the directory, frontend persistence, logs, events or history.
- Paths below use `C = custom_components/tuya_ble_lock`. Run commands from the fork root with its virtual environment active. Commit only listed files on the feature branch using the project noreply identity.

## Review Focus

- Duplicate names must resolve to different people.
- A storage failure must preserve the previous revision.
- A reused slot must lose its old attribution.
- An admin losing privileges must stop receiving updates.
- A stale browser tab must never apply edits to a replacement lock.

---

### Task 1: Shared directory

**Files:** Create `C/directory.py`, `tests/test_directory.py`. Modify `C/models.py` and `C/__init__.py` at hub setup.

**Interfaces:** `Directory(store)`, `async_load() -> None`, `snapshot() -> dict`, `async_apply(revision: int, change: dict) -> dict`. Attach as `entry.runtime_data.directory`. Change operations: `create`, `rename`, `delete`, `assign`, `unlink`. Use generated member, assignment and registration IDs.

- [ ] Write `test_directory_roundtrip`, `test_duplicate_names`, `test_atomic_edits`, `test_linked_delete`: assert `restored.snapshot() == saved`, `first_id != second_id`, `directory.snapshot() == before` after failed save, and `pytest.raises(ValueError)` for linked deletion, stale edits and unknown fields.
- [ ] Run `python -m pytest tests/test_directory.py -q`; expect missing directory module.
- [ ] Implement Store version 1 under `tuya_ble_lock.directory.<entry_id>`, copy-on-write under one asyncio lock, revision increments only after successful save. Allow display names and local intentions only. Preserve unreadable data and disable editing on load error. Register no physical side effects.
- [ ] Rerun the command plus `tests/test_upgrade.py`; expect all pass, including reload and two simultaneous writers with one winner.
- [ ] Stage listed files and commit `Store revisioned household members and local assignments`.

### Task 2: Authenticated panel backend

**Files:** Create `C/management.py`, `C/management_ws.py`, `tests/test_management.py`. Modify `C/__init__.py:114,291-319` and `C/models.py`.

**Interfaces:** `Management(entry).snapshot() -> dict`, `resolve(target: str) -> object` returns a current coordinator or raises `ValueError`; `async_close() -> None`. Consume Task 1. Register `tuya_ble_lock/{snapshot,subscribe,edit,refresh}` once per HA process. Each request supplies `entry_id`; edits supply `revision` and `change`. Snapshot fields: `revision`, `members`, `assignments`, `locks`, `activity`. Each lock includes opaque target, display name, model, availability, sourced readings, receipt times, supported actions and reasons.

- [ ] Write `test_admin_revoked`, `test_replacement_target`, `test_unload`, `test_private_snapshot`: assert `sent == []` after revocation, `refresh.await_count == 0` for a stale target, `listeners == []` after unload, and `secret not in json.dumps(snapshot)` for synthetic keys, identifiers and raw frames.
- [ ] Run `python -m pytest tests/test_management.py -q`; expect missing management module.
- [ ] Bind opaque targets to registration lifetime; invalidate on removal, identity change or uncertain continuity. Resolve current loaded hub and active admin on each request and update. Reject foreign IDs and extra fields. Use coordinator refresh and existing evidence/history without new cloud polling. Unsubscribe on unload, disconnect or revoked access. Keep old assignments orphaned until explicit relinking.
- [ ] Rerun with `tests/test_cloud_entities.py tests/test_observations.py`; expect PASS including unknown data, independent sources and reload without duplicate handlers.
- [ ] Stage listed files and commit `Expose admin-only lock snapshots and directory edits`.

### Task 3: Sidebar and release checks

**Files:** Create `C/panel.py`, `C/frontend/manager.mjs`, `tests/test_panel.py`, `tests/manager.test.mjs`. Modify `C/__init__.py`, `C/manifest.json`, `README.md`.

**Interfaces:** `async_register_panel(hass, entry) -> None`, `async_remove_panel(hass, entry) -> None`; `<tuya-ble-lock-manager>` receives HA's `hass` and `panel` properties and consumes Task 2 via `callWS` and `connection.subscribeMessage`.

- [ ] Add `test_panel_lifecycle` asserting `require_admin is True` and one panel after reload. Node tests assert `assert.equal(canSubmit(staleView), false)` and no verified badge for intended, missing or stale records; use synthetic labels containing markup and check literal text rendering.
- [ ] Run `python -m pytest tests/test_panel.py -q` and `node --test tests/manager.test.mjs`; expect missing modules.
- [ ] Register bundled static assets once and a separate `/tuya-ble-lock-manager` panel. Implement Locks, Members, Credentials, Activity and Settings. Use text nodes, clear stale forms on reconnect, confirm unlink with explicit no-revocation warning, display access gaps and unsupported operations, link to existing configuration. Never persist snapshots in the browser. Remove subscriptions and panel on unload.
- [ ] Run both tests then `python -m pytest -q`, `python -m unittest discover -s tests -q`, `python -m unittest discover -q` and `git diff --check`; expect zero failures. Document local-only semantics and perform an isolated HA smoke test as admin and non-admin, checking navigation, edits, disconnected states and unload.
- [ ] Stage listed files and commit `Add private lock management sidebar and setup guidance`. Use the control plan's rollout checklist for any live release, even a panel-only release.
