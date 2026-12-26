# Verified Lock Control Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Support verified Lock, Unlock, fingerprint and PIN operations independently for B208APRO and H01 where documented authorization permits.

**Architecture:** Gate each operation by current identity, verified vendor support and an explicitly authorized user. Reuse the single-dispatch coordinator and evidence model. Integrate the backend with the [management panel](2026-12-26-lock-management.md) after standalone tests.

**Tech Stack:** Python asyncio, Home Assistant entity permissions, existing BLE and official Tuya adapters, pytest, Node test runner.

**Spec:** [Approved design](../specs/2026-12-26-lock-management-design.md)

## Global Constraints

- Both models start with writes disabled. No guessed identifiers, cross-model payloads or replay.
- No automatic enrollment, unlocking automations or changes to passage mode or auto-lock.
- Preserve pairing, dashboards, registrations, entity IDs and cloud settings. No new subscriptions or hardware.
- Physical trials require supervision. Credential writes require separate approval. Never commit private data.
- `C = custom_components/tuya_ble_lock`. Run from the fork root with its virtual environment active. Commit only listed files on the feature branch using the project noreply identity.

## Review Focus

- A valid Bluetooth session alone must never permit writes.
- A reused confirmation must never send twice.
- Account replacement during confirmation must invalidate the request.
- A timeout after handoff must never trigger another route.
- A recycled credential slot must never identify the previous owner.

---

### Task 1: Model and operation authorization

**Files:** Create `docs/lock-authorization.md`, `C/authorization.py`, `tests/test_authorization.py`; modify `C/capabilities.py`.

**Interfaces:** `allowed(product: str, action: str, route: str, binding: dict) -> bool`. Actions: `lock`, `unlock`, `list_credentials`, `enroll_fingerprint`, `remove_fingerprint`, `enroll_pin`, `remove_pin`. Routes: `ble`, `tuya`.

- [ ] Add `test_authenticated_read_only` parametrized over both products, both routes and all actions: `assert not allowed(product, action, route, monitor_binding)`. Reject missing, foreign and expired grants.
- [ ] Run `python -m pytest tests/test_authorization.py -q`; expect missing authorization module.
- [ ] Compare official per-product schemas, vendor support response and SDK documentation. Record sanitized source links, required grants, supported platform, confirmation semantics and missing prerequisites per action. Require verified product-specific authorization, current binding and grant. Default deny. An app-only SDK or schema field does not establish a Home Assistant route.
- [ ] Rerun with `tests/test_capabilities.py tests/test_provisioning.py`; expect PASS. If authorization is absent, record the exact blocker and continue with simulations and independent panel tasks. Leave affected live operations outstanding.
- [ ] Stage listed files and commit `Gate device operations by verified product and authorization`.

### Task 2: Command path and evidence

**Files:** Modify `C/dispatch.py`, `C/coordinator.py`, `C/lock.py`, `C/ble_session.py`, `C/sharing.py`, `C/management_ws.py`, `C/frontend/manager.mjs`, `tests/test_dispatch.py`, `tests/test_native_lock.py`, `tests/manager.test.mjs`. Create `C/confirmation.py`, `tests/test_confirmation.py`.

**Interfaces:** Per authenticated connection, `issue(user_id: str, target: str, action: str, revision: int, assignment_id: str | None = None) -> str`, `consume(token: str, user_id: str, target: str, action: str, revision: int, assignment_id: str | None = None) -> bool`. Bind one-use confirmations to current session and registration, expire after 30 seconds. Preserve `Dispatcher.async_request(action: str) -> str` outcomes `accepted`, `rejected`, `uncertain`.

- [ ] Add `test_replay`, `test_account_swap`, `test_timeout_after_handoff`, `test_unattended_service`: assert `calls == 1` on replay, `calls == 0` after swap or unattended service, `outcome == 'uncertain'` and `fallback.await_count == 0` on timeout. Assert `entity.is_locked is None` for stale evidence, even after acceptance.
- [ ] Run `python -m pytest tests/test_confirmation.py tests/test_dispatch.py tests/test_native_lock.py -q`; expect missing confirmation module or failing permission assertions.
- [ ] Validate active admin, entity permission, explicit human action and current target at every entry point. Reject unattended calls if origin cannot be established. Bind confirmation to exact request, invalidate on reload and consume before dispatch. Recheck Task 1 at handoff. Prefer BLE, select official Tuya only before sending. Preserve single-flight behavior and cancellation propagation. Show separate named confirmations, command outcome, handle evidence and door position. Hide native entities until an independently verified current-state contract exists.
- [ ] For each vendor-authorized direction only, add a synthetic adapter contract test from documented request and acknowledgement semantics, confirm failure, implement that route in its adapter and rerun. Keep production disabled pending supervised validation. Never substitute a generic command.
- [ ] Rerun focused tests plus `tests/test_sharing.py tests/test_bound_session.py tests/test_observations.py` and `node --test tests/manager.test.mjs`; expect PASS, including no false state on late evidence or cancellation.
- [ ] Stage changed listed files and commit `Require explicit authorization and single dispatch for lock actions`.

### Task 3: Credential verification and guided enrollment

**Files:** Create `C/credentials.py`, `tests/test_credentials.py`. Modify `C/directory.py`, `C/management.py`, `C/management_ws.py`, `C/frontend/manager.mjs`, `tests/manager.test.mjs`.

**Interfaces:** `reconcile(links: list[dict], records: list[dict], target: str) -> list[dict]`; `async_change(target: str, assignment_id: str, action: str, confirmation: str) -> str`. Resolve one immutable assignment ID to member, credential type and slot at the confirmed directory revision. Consume Tasks 1–2 and the shared directory. No PIN or template argument.

- [ ] Add `test_reused_slot`, `test_missing_readback`, `test_other_lock`, `test_sensitive_input`: assert `link['verified'] is False` after reuse, `outcome == 'uncertain'` after absent readback, unchanged sibling links and rejection of PIN/template fields before logging or dispatch.
- [ ] Run `python -m pytest tests/test_credentials.py -q`; expect missing module.
- [ ] Match only authoritative registration, type, slot and stable credential identity. With insufficient identity, require renewed linking and suppress historical attribution. Guide users to Smart Life when local operations lack authorization. For verified APIs only, bind exact member, slot and operation to confirmation, serialize through the same per-lock guard, require fresh readback and never infer revocation from a partial list. Use device-side secret entry only.
- [ ] Rerun with `tests/test_directory.py tests/test_management.py` and `node --test tests/manager.test.mjs`; expect PASS. Check synthetic secrets absent from logs, service data, history and diagnostics.
- [ ] Stage listed files and commit `Distinguish local assignments from verified device credentials`.

### Rollout checklist for each independently releasable increment

- [ ] Run `python -m pytest -q`, both unittest discovery commands from the management plan, `node --test tests/manager.test.mjs` and `git diff --check`; require zero failures. Inspect the entire publication diff for private data and review permissions and failure paths.
- [ ] Back up component, registries, hub, directory and dashboards privately together; verify integrity and baseline entity IDs. Run `ha core check` after staging the approved deployment. Obtain fresh restart approval before restarting. On failure restore matching code and storage together.
- [ ] Verify integrations, entity continuity, dashboards, monitoring and Smart Life coexistence. With an owner present and door open, test one authorized direction and model at a time. Compare actual handle movement against fresh evidence; retain unknown status whenever unverified. Stop on uncertainty. Only test enrollment/removal with separate approval and a reversible credential. Restore listening settings.
- [ ] Record sanitized pass, blocked or untested per model and action in `docs/lock-authorization.md`; commit `Record verified operation coverage`. Keep unsupported actions disabled and outstanding. Push only the approved fork feature branch.
