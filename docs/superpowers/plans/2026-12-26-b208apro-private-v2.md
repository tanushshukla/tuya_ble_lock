# Private Security V2 provisioning implementation plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Authenticate an existing B208APRO over Bluetooth after a restart without retaining the Smart Life password.

**Architecture:** Extend the existing Configure flow and account-scoped reconnect path. Use a single explicit Smart Life sign-in, then save the validated pair per address in private hub data. Keep device registrations and cloud configuration intact.

**Tech Stack:** Home Assistant, Python, tuya-mobile 1.2.0, pytest.

**Spec:** [Hybrid design](../specs/2026-12-24-b208apro-hybrid-design.md), extended by the approved one-time import and local persistence of both keys.

## Global Constraints

Only the selected registered device, product `0w6ulw3t`, category `jtmspro`, may use its pair. Never persist passwords or tokens, publish keys, guess commands or change pairing. Home Assistant backups may contain secrets. Use synthetic fixtures only.

## Review Focus

- Missing or changed account: reject before Bluetooth.
- Conflicting device IDs, UUIDs or keys: preserve previous settings.
- Cancelled or stale form: discard the response.
- Restart before first advertisement: prevent classic fallback.
- Removing one pair: leave other devices and cloud monitoring intact.

### Task 1: Provisioning and reconnect

Files under `custom_components/tuya_ble_lock/`: `config_flow.py`, `manifest.json`, `translations/en.json`, `provisioning.py`, `__init__.py`, `ble_session.py`, `capabilities.py`, `readiness.py`.

- [ ] Add `tests/test_provisioning.py` using the five-lock options fixture. Assert valid import persists both keys in private entry data, reload yields V2 material, removal clears it, and registrations, cloud settings and siblings remain unchanged. Test changed account, conflicting identifiers, stale forms, failed sign-in, cancellation, logs and missing keys.
- [ ] Run `.venv/bin/python -m pytest tests/test_provisioning.py -q` and confirm missing setup behavior.
- [ ] Add `async_fetch_pair(hass, email, password, country, device_id)` in `provisioning.py` using one Smart Life email login. Limit calls to validated HTTPS service endpoints. Accept only exact identity and both 16-character keys; compare the full local key against the selected official cache.
- [ ] Add Configure import and removal with explicit account selection, revalidation after awaits, masked inputs, stable errors and hub reload. Store per-lock `ble_bindings` privately. Use the same checks for readiness and each `_v2_material()` lookup; reject stale records and force V2 for provisioned devices.
- [ ] Run targeted tests, full pytest, unittest, privacy and diff checks. Commit only reviewed files to the fork.

### Task 2: Pilot

- [ ] Back up, verify installed files and configuration before restart. Use a secure connection for provisioning. Verify existing entities, cloud monitoring, registration checksum, credential persistence, authenticated BLE and any fresh reports separately.
- [ ] Keep physical actions gated on verified model-specific instructions for each direction. Record supported behavior and limitations in `docs/b208apro-support.md`.
