# ICCSSI B208APRO support

**Experimental monitoring only: passive BLE and optional EU cloud reports.** Product `0w6ulw3t`, category
`jtmspro` (Residential lock pro). In the 0.4.0b2 pilot one registered lock
authenticated over BLE repeatedly, including after a hub reload. Local reports
can conflict with older cloud history. Physical state is unknown.

Tested offline with Home Assistant Core **2026.12.3**, Python 3.14.11,
`tuya-device-sharing-sdk` 0.2.15 and `tuya-device-handlers` 2026.12.2.
Synthetic fixtures exercise selection and policy. The separate hardware pilot
covered key import and authentication only. No Lock or Unlock command was sent.

## Selection and persistence

Select the official Tuya account by its Home Assistant entry title and suffix,
enter the virtual ID and Bluetooth address and verify both before confirming.
Setup requires the selected entry's loaded device map, matching ID, product,
category, provisioning fields and a connectable FD50 advertisement at that
address. A conflicting decoded UUID or duplicate address, ID or UUID prevents
enrollment. An advertisement cannot establish control authority.

The hub keeps the selected Tuya entry ID, device ID, category and address with
the existing monitor fields. Initial registration discards the full local key. Legacy devices
keep their existing BLE setup without waiting for Tuya. Missing or changed
bindings require owner confirmation before any future write. No account is
chosen automatically. Reauthentication can replace account data under the same
entry ID; a matching entry alone cannot prove continuing user permission.

## BLE session limits

When a matching connectable FD50 advertisement indicates a bound v4 lock with
Security V2 enabled, the monitor stops classic BLE work for that session.
`security v2 required` can indicate an interrupted classic exchange. Subsequent
connections use experimental V2 authentication only, with no classic fallback.
Advertising V2 support alone does not trigger this guard. Reloading the entry
starts a new session and checks the available advertisement again. A saved
Bluetooth binding requires V2 even before the first advertisement arrives.

The monitor waits up to six seconds for notification subscription. On timeout,
it reports `subscribe`, invalidates the session and skips retries. It then
attempts to unsubscribe and disconnect with separate time limits. The Bluetooth
backend might not confirm disconnection. Neither diagnostic establishes lock
state or successful contact.

## Check Bluetooth readiness

Open **Configure** on the hub, select a B208APRO and read the snapshot above
the cloud settings. Close the form without submitting to leave settings alone.
Reopen it to refresh the snapshot. Viewing it makes no network requests or
Bluetooth connection attempts and shows no key values.

For an older registration, **Cloud only** means the check uses the account
already selected for that lock's cloud reports. This does not bind the account
to Bluetooth. Without either selection, the check skips account lookup.
**Verified** means the cached device matches the saved registration. **Missing**
means the selected account cache lacks that key; **Not checked** means there
was insufficient information to assess it. **Available** describes the format
of cached material. Only a live authenticated session establishes BLE contact.
Legacy registrations need an explicit Bluetooth binding to attempt V2
authentication. With an explicit Bluetooth account selection and
both keys available, authentication remains unverified until the lock replies
and the monitor validates the exchange.

## Optional Smart Life key import

Use this option if the official Tuya account lacks the additional Security V2
key. Keep the lock paired with Smart Life. The import uses the community
`tuya-mobile` client and starts at Tuya's EU endpoint. Smart Life can assign
a different service host for the device lookup. Compatibility with other
account regions and sign-in challenges is unverified.

1. Back up Home Assistant and open it over trusted HTTPS. Check that the
   official Tuya integration is loaded and lists the registered lock.
2. Open **Configure** on the Tuya BLE Lock hub, select the lock by address
   and choose the Bluetooth key import. Select the official account explicitly,
   including for an older registration with cloud reports enabled.
3. Enter the Smart Life email, password and country calling code (digits only).
   The Smart Life user ID must match the selected official Tuya account before
   the device lookup. Access to a shared device through a different account
   is insufficient. The integration checks the device ID, product, UUID and full local key against the official
   account and registration before saving. If validation fails, check the
   account and registration before retrying. Never post raw responses.
4. After the hub reloads, reopen **Configure** to check availability. Check
   Bluetooth transport and last contact separately. Import alone establishes
   neither a live connection nor permission to operate the handle.

The hub config entry stores the account reference and both device keys for
the selected lock. The integration does not save the Smart Life password or
mobile session. Treat config storage and backups as secrets. To remove the
imported pair, select that lock in **Configure** and choose Bluetooth key
removal. This leaves the registration, Smart Life pairing, other locks and
cloud settings intact. Older backups can still contain the keys, and restoring
one can restore a binding. To replace an imported pair, first remove it
explicitly. A hub reload briefly interrupts all its locks.

## Bluetooth reports and persistent listening

In **Lock manager → Locks**, the last reported outside handle indication uses
the reconciled DP47 reading for product `0w6ulw3t`. Smart Life Unlock and Lock
on two B208APRO devices and the earlier supervised fingerprint cycle support
1 for engagement and 0 for disengagement. If readings conflict and no report
can be selected, the panel omits the indication. Current handle engagement
remains independent. There is no inference about manual operation, door
position or current security. H01 displays only the raw value.

**Activity** shows up to 20 direct Bluetooth motor reports per registration,
oldest receipt first, followed by any Developer history. Several values can
share one callback receipt time. Observed time is unknown for these Bluetooth
reports. The panel keeps this list in memory until replacement or unload and
does not rebuild it from stored history. Developer coverage applies only to
cloud rows. See [manual availability checks](lock-authorization.md#manual-tuya-availability-check)
for the separate opt-in requirements and limits.

The 0.4.0b3 pilot adds four diagnostics per lock. The motor report shows the
last raw Bluetooth value (0 for outside handle disengagement, 1 for engagement
on the tested product). Battery shows the last Bluetooth percentage. Each has
its own receipt time. A repeated value can have a new receipt time. The lock
may send delayed data, and the handle can disengage within seconds. A receipt
time tells you when Home Assistant heard the report. It cannot establish when
the event happened or whether the door is secure.

These diagnostics start unknown on integration setup. Disconnecting leaves
the last received values visible. Cloud refreshes and conflicts with older
cloud history cannot replace them. Check Bluetooth transport separately to
see whether the lock is connected now.

For brief listening, press **Refresh status** and wait for **authenticated**.
For longer monitoring, use the lock's optional persistent Bluetooth switch.
It defaults off. Keeping a lock connected occupies a Bluetooth slot, may
increase battery use and can delay a phone connection. Try a single lock
first. Turning the switch off stops persistent listening and requests a
disconnect. Wait for the connection to close before using Smart Life nearby.
A radio outage or reconnect delay can still leave gaps.

### Hardware verification in 0.4.0b3

One lock reauthenticated after a Core restart using its saved pair. Bluetooth
reported battery and motor values. During a supervised fingerprint test with
phone Bluetooth off, the motor sensor showed 0 → 1 → 0. The operator confirmed
outside handle engagement followed by automatic disengagement. No cloud sync
occurred during those changes. A repeated battery value advanced its receipt
time. This establishes reporting for the tested lock only.

In a separate short trial, enabling persistence kept the connection authenticated
past the normal idle deadline. Switching it off disconnected the lock. Long-term
reliability, battery impact and concurrent operation across locks remain untested.

## Optional EU cloud monitoring

Monitoring through the developer API starts **off**. In Settings → Devices &
services, open **Configure** on the Tuya BLE Lock hub. Select one registered
B208APRO by address, enable cloud reports and choose the official Tuya account
that owns the matching registration. For the first lock, enter your existing
EU project's client ID and masked client secret in Home Assistant. Legacy
registrations also need an explicit account selection. Confirm the combined
estimate to validate the device and save. This updates only the selected
cloud monitor without restarting the hub or initiating Bluetooth connections.
No new lock is enrolled and the original device store stays intact.

Repeat for each additional lock. One EU project serves all selections. Leave
both credential fields blank to reuse it. To replace credentials, keep only
one binding, enter both fields and confirm. Failed validation keeps the old
settings. To disable, select a lock, clear the enable checkbox and submit;
this works without a cloud connection. Removing the last binding removes the
project from the hub. Old backups may still contain secrets. Protect private
Home Assistant storage and backups. Tokens remain in memory.

| Minutes | Automatic requests per lock over 31 days |
| --- | ---: |
| 0 (manual only) | 0 |
| 5 | 26,784 |
| 15 (default) | 8,928 |
| 30 | 4,464 |
| 60 | 2,232 |

Each normal cycle reads device details, shadow properties and report history.
The estimate sums `3 × 31 × 1440 / minutes` for each automatic lock. Five at
the default use an estimated 44,640 requests. Check the shared quota before
confirming, especially at five minutes. Validation, startup, token requests,
retries, additional pages, manual refreshes and other applications can add
usage. **Refresh cloud reports** requests only cloud reads. The original
**Refresh status** remains separate. Manual mode waits for the cloud button
after initial validation.

Reports may be delayed until Smart Life syncs. Compare report times with the
app. Battery and raw motor reports can come from BLE or the developer API.
For selected locks, **Last reported lock state** uses the reconciled, dated
DP 47 reading for the outside handle (0 = locked, 1 = unlocked). Missing,
undated or conflicting readings show unknown. Use Home Assistant's relative
display of **Motor report time** for age. **Motor report recency** changes
locally at 15 minutes, the default polling interval, without another request.
This fixed age band applies even in manual mode. A recent reading can already
be out of date. It cannot establish current lock state or door position.

The last complete sync advances only after both shadow fields and complete
history succeed. The activity count covers up to 20 newest access and alarm rows
in the preceding 24 hours. Coverage is partial when the two-page limit (50
records per page) truncates results or some history cannot be verified.
Unavailable history without retained rows shows unknown; a complete empty
query shows zero. Neither proves there were no alarms. Unlock method and
alarm reports do not establish successful entry, handle engagement, physical
position or current state. No access events are replayed.

To see individual reports, open **Configure**, select the lock, check
**View private reports only** and submit. This reads the current in-memory
history without contacting the cloud or saving settings. The snapshot shows
only report types and UTC times. It includes the latest unlock method report
and alarm report time even when they fall outside the 20 displayed rows.
The separate motor section shows the newest 20 motor reports and the latest
locked and unlocked report times from the full retained 24-hour window.
These timestamps stay private. The shared two-page query can capture a short
automatic relock between polls, but offline gaps and busy periods can hide
reports. Repeated values are separate reports when dated differently. No
transition is inferred. Contradictory values at one millisecond are omitted
and mark coverage partial. History never replaces the reconciled reading.

Close the view when finished. Reopen it for an updated snapshot. Home Assistant
discards the server-side view after five minutes, at the first history expiry,
or when the lock's reports are withdrawn, whichever comes first. It cannot
erase a view already rendered in a browser. Pending project confirmations
also expire after five minutes. Reopen Configure if a form has expired.

Home Assistant Core debug logs can include state changes and attributes even
when Recorder ignores them. Individual access reports therefore stay out of
HA entity states and attributes. They are unavailable to dashboard cards and
automations through state. Counts and ordinary diagnostics can still appear
in logs and Recorder. Limit access to configuration and protect backups.
History expires during outages and starts empty after a hub reload or restart.
Editing or removing one binding clears its history and cloud observations;
other locks retain their reports, retry schedules and permission suspensions.

For `permission` or `plan`, check project linking, EU API permissions and IoT
Core service status. Home Assistant saves only the pause reason alongside
the existing binding. Automatic reads stay paused across hub reloads and
Home Assistant restarts until you press **Refresh cloud reports** or
reconfigure that lock. No dedicated lock history subscription is required.
For `compatibility`, check for integration and Home Assistant updates. For
`rate_limit`, wait for the shared cooldown and reduce polling. For `identity`,
verify the official account and lock and reopen Configure. During outages,
check coverage and timestamps before relying on any retained report.

## Bound BLE reconnect

### Experimental Security V2 reconnect

The pilot lock advertised a bound FD50 v4 identity with Security V2 enabled.
The [TuyaOS frame control implementation](https://github.com/electron-01/TLSR8250/blob/8af57b976243995ae1bbdf58f77c8766e9c659a4/software/TuyaOS/components/tal_ble_protocol/src/tuya_ble_main.c#L736-L775)
distinguishes support from enablement. The monitor remembers enablement for the
session object's lifetime and retires an existing classic connection. With no
explicit account selection or no matching credential pair, the failure stage
is `security v2 credentials`. Refresh cannot provision credentials.

The experimental path uses a matching pair from the selected account's device
or a validated private import, following [TuyaOpen](https://github.com/tuya/TuyaOpen/blob/cd3b764643ba2b3f797dec8b4629b083cc081da1/src/tuya_cloud_service/ble/ble_cryption.c#L62-L78).
It requires a bound device-info response and correlated, single-byte already-bound
reply (2) under the V2 session flag. See the [reference firmware](https://github.com/electron-01/TLSR8250/blob/8af57b976243995ae1bbdf58f77c8766e9c659a4/software/TuyaOS/components/tal_ble_protocol/src/tuya_ble_data_handler.c#L1088-L1093).
Synthetic transports demonstrate the expected
exchange and filtering only. In the pilot, both the official Tuya device cache
and the [Sharing SDK](https://github.com/tuya/tuya-device-sharing-sdk) individual
device-detail response lacked a nonempty `sec_key`, `secKey`, `security_key` or
`securityKey` field. The separate read-only diagnostic verified the device ID,
UUID, product, category and local key matched before reporting absence. This
finding applies to the tested account and device. It does not establish what
other Tuya clients can access. Repeating the same refresh cannot supply
the missing credential.

The optional Smart Life import verified the account and device, then persisted
one pair. The hub authenticated using existing Bluetooth hardware. Reloading
the hub produced a new authenticated contact without signing in again. The
original registration checksum and entity IDs were unchanged, and cloud
monitoring resumed. The pilot did not restart Core after import.

The monitor normally closes an idle connection after 60 seconds. Use **Refresh
status** to request a new listening window. A new contact can come from the
handshake alone. A local report can lack an event timestamp; check the raw
report separately from dated cloud history. No control authority follows from
successful authentication.

In the earlier 0.4.0b2 fingerprint test with phone Bluetooth off, the operator
confirmed outside handle engagement and automatic disengagement. While BLE
was authenticated, a local motor report conflicted with older cloud data and
the monitor withdrew the historical value. A second local contact followed
about six seconds later. The combined history did not identify the second
field, so it cannot verify both motor directions. No cloud sync occurred
between the two contacts. A separate battery conflict also yielded unknown.

### Classic exchange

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
needed to subscribe again after resolving the issue. Classic BLE remains
independent. V2 reconnect requires the selected account's loaded device cache.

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

Before upgrading, back up the hub configuration, registries and private
storage together with the matching integration code. For rollback restore
both that version and its matching backup. Removing code alone can leave
registry rows and project data behind.

In a disposable Core installation, `0.3.0b1` (`88f410a`) had 11 active
entities. The earlier cloud candidate retained all 11 by default and exposed 18 with
one manually selected cloud binding, including after restart. Restoring
the beta and matching backup returned to 11. Original entity IDs, registry
IDs, device and entry associations were unchanged. Tests used synthetic
data, no live connections and observed no control dispatches. This checks
local setup and rollback only; HACS and live operation remain unverified.
The two additional reporting diagnostics bring the selected lock to 20
active entities in offline tests. The default remains 11.

### Earlier BLE upgrade exercise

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
