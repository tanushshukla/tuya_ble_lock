# B208APRO 0.4 beta: optional cloud monitoring

## Outcome and boundaries

Show the last reported battery, raw motor value and a short history of activity for each explicitly selected, already registered B208APRO. Keep the existing hub, device store, entity IDs, Smart Life registration, Bluetooth paths and official Tuya integration intact. Start the live pilot with a single lock. No new subscription, gateway, independent mobile login or change to LocalTuya is required.

## Multiple locks

Share a single EU project client and token across the hub. Each lock has an independent account binding, reporting interval, history, retry state and diagnostics. Stagger automatic reads and share project rate limits. Show the combined monthly estimate when adding or changing a lock; other applications and extra pages also consume quota. Do not assume a particular project allowance. Test five simultaneous registrations with synthetic data. Adding, removing or suspending one binding must preserve its siblings. Remove stored project credentials when the last binding is disabled.

This extends the [hybrid design](2026-12-24-b208apro-hybrid-design.md) with an optional source of historical observations. It grants no command capabilities. Cloud reports never establish BLE contact, physical position, handle engagement, successful entry or current lock state. No alarm triggers, access changes, automatic enrollment or changes to Security V2 are part of this beta.

## Setup and trust

Use the existing hub's Configure flow. Monitoring defaults to off. Select a registered lock and its official Tuya account, then enter the existing project's client ID and masked secret locally in Home Assistant for the first binding. Show the EU region and explain that Home Assistant stores configuration locally and backups may contain secrets. Do not read another integration's private storage. Keep project credentials in private config entry data, never in entity attributes or the device store. Keep tokens in memory. Disable removes the selected binding and clears its runtime history.

Validate before saving. Resolve the selected official account and exact registered device, including legacy registrations without a stored account selection. Compare the project detail response with the registered device ID, UUID, product `0w6ulw3t`, category `jtmspro`, stored login key prefix and the official device's full local key. Require one unambiguous match. Bind the project user returned by device detail; a project can serve multiple app accounts. Never select a device by display name or the first project user. Retain the original registration unchanged.

Recheck identity on each cycle, including the bound project user, and recheck the active binding before publishing results. On mismatch or account removal, stop publishing and clear affected cloud observations. Require explicit reconfiguration for a changed identity. Reject late responses after disable, unload or replacement. A failed setup leaves the prior configuration intact.

## Read path and cost

Use a separate asynchronous developer API client with a fixed EU HTTPS host, certificate verification, no redirects, and only signed GET requests for tokens, single-device detail, shadow properties and [IoT Core v2.0 report logs](https://developer.tuya.com/en/docs/cloud/f06dc21023?id=Kcp2l1a9zj0i3). No generic command interface. The pilot demonstrated access to these APIs. Dedicated door-lock history endpoints returned subscription error `28841101`; do not call them or prompt for payment.

In automatic mode, run one background poll at setup and every 15 minutes by default for the selected lock. Manual-only mode waits for a cloud refresh request. Coalesce overlapping polls. Keep network waits outside BLE operation locks. Cancel pending work on unload. Cache the token until shortly before expiry. Bound each request to ten seconds. Retry transient failures on later cycles with exponential backoff up to one hour. Honor longer rate limits. Suspend on expired plans or denied access until reconfiguration or explicit retry. An unavailable cloud must never block hub setup or local operation.

One detail, one shadow and one history request per normal cycle cost 288 requests per day at the 15-minute default (8,928 over 31 days), before tokens, retries and pagination. Offer 5, 30 and 60 minute intervals and manual-only operation. Show the estimate before enabling and flag the shared quota risk at five minutes. Limit history to two pages of 50 per cycle and mark incomplete coverage when capped. Never automatically expand polling to other locks.

## Reports and Home Assistant presentation

- Route validated observations through the existing per-lock coordinator, recording source, UTC observation time and receipt time separately. Preserve the existing last battery and raw motor sensors and expose their report timestamps. A newer valid observation wins per field. Never replace newer data with an older poll. Conflicting equal-time values or incomparable sources leave the affected value unknown until resolved.
- Accept shadow battery `residual_electricity` (DP 8) only as an integer from 0 to 100 and `lock_motor_state` (DP 47) only as a boolean. Require matching code and DP, valid millisecond timestamps and no future reports. Never coerce a nonempty string into a boolean. Report-log values are strings; keep them out of these two sensors.
- Query the preceding 24 hours for `unlock_fingerprint`, `unlock_password`, `unlock_card`, `unlock_ble` and `alarm_lock`. Verify response device ID, requested time window and code. Deduplicate by device, code and timestamp across pages and polls. Sort by observation time. Distinct reports with the same code and millisecond collapse to one displayed item. Do not infer activity from shadow defaults.
- Show up to 20 newest sanitized activity rows in a diagnostic sensor's attributes, with a count as its state. Include only report type and timestamp. Exclude these attributes from Recorder. Retain the rolling window in memory only, expire old entries even during outages and rebuild on startup. Distinguish incomplete or unavailable history from a successful empty query. No replayed automation events. No names, access IDs, PINs, biometric data, media or raw values.
- Label the latest method and timestamp as **unlock method report** and the latest alarm timestamp as **alarm report**. Leave missing values unknown. Only interpret alarm types or successful unlocks after independent model-specific verification. An empty query cannot prove the absence of alarms.
- Show developer API status, last complete successful sync and history coverage separately from BLE diagnostics. Preserve clearly dated reports during temporary outages. Surface partial failures without advancing last complete sync. Discard raw responses after processing. Never log credentials, request URLs containing identifiers, access records or exception bodies.

## Acceptance and rollout

Use synthetic fixtures for signatures, token expiry, permissions, timeouts, quota backoff, pagination, malformed values, account changes, stale responses, deduplication, expiry and conflicting BLE reports. Exercise enable, replacement, disable, restart and unload through Home Assistant. Assert no control requests, no credential leakage in logs or diagnostics, no duplicated entities and no changes to existing registrations. Test disabled-by-default upgrade and rollback in a disposable installation.

Keep development separate from experimental BLE authentication. Before live deployment, back up and obtain owner approval for deployment and any disruptive restart. Compare a single lock's dated reports with Smart Life, verify continued app access and check actual request volume. Keep unverified capabilities out of release claims. Physical operation requires separate approval and verified authentication.
