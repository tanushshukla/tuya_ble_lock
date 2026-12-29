## B208APRO and H01: Bluetooth Lock and Unlock

**0.4.0b11 (changes since 0.4.0b10):** Keypad sound now offers **Mute** on both models. After muting, [check that Lock still moves the bolt](docs/lock-settings.md#mute).

**0.4.0b10 (changes since 0.4.0b8):** New **Passage mode** switch, auto-lock delay and keypad sound for both models, plus voice language and a read-only unlock method on B208APRO. Tested against a simulated lock only. See [lock settings](docs/lock-settings.md) and the [TODO](TODO.md).

**0.4.0b8 (changes since 0.4.0b7):** The lock entity shows **Unknown** once its last report is more than five minutes old and the connection that delivered it has closed. Lock and Unlock stay available in every state. Removing a lock's Bluetooth keys or the hub also deletes the stored unlock code.

**0.4.0b7 (changes since 0.4.0b6):** Both models gain a native lock entity with **Lock** and **Unlock**, also available in the Lock manager. Commands go over the authenticated Bluetooth Security V2 session. Unlock needs a code that Home Assistant reads from your own Tuya Developer project, so set up Developer monitoring and unlock the door once in Smart Life first. See [how it works and its limits](docs/lock-authorization.md). Fingerprints and PINs still have to be managed in Smart Life.

> **Security:** Anyone, and any automation, with control of the lock entity can open the door. Limit entity permissions to people you trust. The unlock codes are stored in Home Assistant's private storage and are included in its backups, so protect those backups.

Statements about disabled controls in the older release notes below apply to those releases.

**0.4.0b6 (changes since 0.4.0b5):** Lock manager shows the last reported outside handle indication for B208APRO and recent Bluetooth motor receipts for both models. H01 stays raw only. Administrators can manually **Check Tuya availability** on Locks or Credentials for an opted-in B208APRO Developer monitor. Results survive telemetry updates and distinguish skipped reads from errors. The check uses project quota and grants no access. Neither model gained live Lock, Unlock or credential operations in this release.

**0.4.0b5 (changes since 0.4.0b4):** The new admin-only **Lock manager** sidebar panel adds read-only refresh, activity and readiness views, and a private household directory. Assignments record intent only. Both models still lack native lock entities, Lock and Unlock, credential enrollment, revocation and readback. If device storage is unreadable, restore it before reloading the hub. Back up and roll back the component, configuration, registries, dashboards and private stores together (see [Lock manager](#lock-manager-administrators)).

**Privacy:** Avoid Home Assistant WebSocket debug logging while using the panel. Home Assistant can log raw request fields and response snapshots, including household names and assignments.

**0.4.0b4:** Smart Lock (H01), product `wzgi63aj`, supports the Bluetooth monitor setup flow. In **Add Integration → Tuya BLE Lock**, select the official Tuya account, confirm the lock's Virtual ID and Bluetooth address, then use **Configure → Import Security V2 keys** over HTTPS. The lock must advertise bound Security V2. The H01 profile reads battery (DP8) and raw motor reports (DP47). Physical direction and door position are unverified. Developer cloud polling, controls and credential management are disabled for H01. Back up before upgrading; older versions may load a generic control profile for H01, so restore the matching pre-registration backup if rolling back.

This fork of [tkhadimullin/tuya_ble_lock](https://github.com/tkhadimullin/tuya_ble_lock) adds an opt-in profile for product `0w6ulw3t`. The upstream README lists the license as MIT.

**Hardware status:** One B208APRO authenticated over Bluetooth using Security V2 and reconnected after a Core restart without a second sign-in. With phone Bluetooth off, local motor reports matched both outside handle engagement and automatic disengagement during a supervised fingerprint test. The lock also reported its battery level. Reports can be delayed or missing and cannot establish current security or door position. With 0.4.0b7, one B208APRO accepted Lock from Home Assistant and the owner confirmed that Unlock works. Configuration writes and credential management remain disabled for this model.

**0.4.0b3 pilot:** [Bluetooth diagnostics](docs/b208apro-support.md#bluetooth-reports-and-persistent-listening) show motor and battery reports with separate receipt times. Persistent listening is optional and defaults off. Keeping the connection open can delay Smart Life access and increase battery use.

Open **Configure** and select a registered B208APRO to check key availability. You can opt in to a one-time Smart Life sign-in over HTTPS to import both Bluetooth keys for that lock. Home Assistant stores the keys in the hub config entry. Protect your backups. The integration discards the password and session after lookup. See [import and removal](docs/b208apro-support.md#optional-smart-life-key-import).

Optional read-only EU monitoring adds historical motor and access reports. A cloud-only account selection does not authorize Bluetooth. Back up before upgrading. HACS upgrade and rollback remain unverified; a code-only rollback can leave inactive registry entries. See [setup, monitoring and recovery](docs/b208apro-support.md).

**Test native lock and unlock offline:** From the release source checkout with Python 3.14 and `uv`, run `uv run --isolated --python 3.14 --with-requirements requirements-test.txt python -m pytest -v tests/test_native_lock.py tests/test_dispatch.py`. This runs Home Assistant services with simulated transports in a disposable environment. It requires no lock credentials and cannot operate a real door.

1. Back up Home Assistant, including private storage. This fork uses the same domain as upstream. Install only one copy. In HACS, add `https://github.com/tanushshukla/tuya_ble_lock` as a custom **Integration** repository and enable beta versions for prereleases.
2. Keep the lock registered in Smart Life. Load Home Assistant's official Tuya integration and a connectable Bluetooth adapter or proxy. Verify the lock's Virtual ID and Bluetooth address independently. Close Smart Life and wake the keypad so Home Assistant can see its FD50 advertisement.
3. Use **Settings → Devices & services → Add integration → Tuya BLE Lock** and choose B208APRO monitoring. Enter both identifiers and confirm. With an existing hub the monitor form opens directly. Repeat for each additional lock. A monitor-only hub does not automatically enroll other devices.

Setup relies on the official integration's runtime device data, which may change. When the advertisement lacks a readable UUID, the address association relies on your confirmation. BLE credentials are stored locally. This fork removes credential sensors for all products; earlier recorder data and backups may still contain secrets. Never post unredacted logs, captures or storage files.

### Lock manager (administrators)

Open **Lock manager** in the Home Assistant sidebar (`/tuya-ble-lock-manager`) after the hub loads. The bundled panel needs no dashboard changes, extra account or subscription. Keep Smart Life paired. Use **Settings → Open integration settings** for existing setup options and the normal Add integration flow above for new registrations. Persistent listening stays optional and off by default. The panel leaves cloud polling and bindings unchanged.

- **Locks:** Lock sends one command. Unlock asks for confirmation first. Refresh requests a read-only Bluetooth update and may be debounced. For B208APRO, the reconciled motor report indicates past outside handle engagement (1) or disengagement (0). Check the source and times. Current handle engagement is independent. Reports cannot establish current security, door position or access.
- **Members:** Create or rename a display name, then link intended locks in the hub's private local directory. Never enter PINs, passwords or biometric data. Linking grants no access. Unlink every assignment before deleting a member. Neither operation revokes access. Removed registrations remain separate: review the old link, unlink it and explicitly choose the new registration. On disconnect or conflict, review refreshed data before entering changes again.
- **Credentials:** Fingerprint and PIN slots remain unknown. Manage actual access in Smart Life using supported device procedures. Enrollment, revocation and credential readback are unavailable here for both models.
- **Activity:** The last 20 direct Bluetooth motor receipts per registration appear in receipt order even without cloud monitoring. Reload or replacement clears this in-memory list. Received means when Home Assistant heard the report; event time may be unknown. Motor reports, access/alarms and command outcomes are separate. Reports can repeat, arrive late or go missing. They cannot identify who or what caused a change.

Protect private storage and backups. Before deployment, back up configuration, registries, dashboards, hub and device storage, `tuya_ble_lock.directory.<entry_id>` with its `.registrations` and `.registrations.retired` files, and component code together. Verify configuration, get fresh approval for any Core restart and compare entities and integrations afterward. Restore matching code and data together; never downgrade an H01 registration to a generic control profile.

### Upstream guide for other models

The features, controls and examples below apply to other profiles. Their state estimates may be optimistic.

<p align="center">
  <img src="logo.png" width="128" height="128" alt="Tuya BLE Lock icon">
</p>

<h1 align="center">Tuya BLE Lock</h1>

<p align="center">
  Local Bluetooth smart lock integration for Home Assistant.<br>
  Zero cloud dependency after initial setup.
</p>

---

A [Home Assistant](https://www.home-assistant.io/) custom integration for controlling Tuya-based BLE smart door locks **entirely over local Bluetooth**. Cloud credentials are used once during setup to fetch encryption keys — after that, all lock/unlock operations, credential management, and status updates happen directly over BLE.

## Supported Hardware

Both are lever-style smart locks with a latchbolt mechanism (bolt retracts when the lever is pushed and springs back on release).

| Device | Product ID | Chip | Protocol | Notes |
|--------|-----------|------|----------|-------|
| [Smart Lock 3](https://manuals.plus/asin/B0CD1CHYK8) | `qqmu5mit` | SYD8811 | V4 | DP 520 battery |
| [H8 Pro](https://manuals.plus/asin/B0FDB2NSP3) | `wwbdbt3h` | — | V3 | Passage mode, auto-lock timer |

Other Tuya BLE locks in the `jtmspro` category will likely work with the default profile. See [Adding New Devices](#adding-new-devices) to create a profile for your lock.

## Quick Start

### Install via HACS

1. In HACS, go to **Integrations** > **Custom repositories**
2. Add `https://github.com/tanushshukla/tuya_ble_lock` as an **Integration**
3. Install "Tuya BLE Lock" and restart Home Assistant
4. Go to **Settings > Devices & Services > Add Integration > Tuya BLE Lock**
5. Follow the setup wizard (cloud-assisted recommended)

For detailed setup instructions, entity descriptions, and service documentation, see the [full integration docs](docs/integration.md). For managing PINs, fingerprints, NFC cards, and temporary passwords, see the [credential management guide](docs/credential-management.md).

## Adding New Devices

The integration uses JSON device profiles to handle per-model differences. To add support for a new lock:

1. Copy `custom_components/tuya_ble_lock/device_profiles/_default.json` as a starting point
2. Rename it to your lock's `product_id` (visible in the Tuya app or cloud API), e.g. `abc123de.json`
3. Fill in the profile fields:

```json
{
  "product_id": "abc123de",
  "name": "My Lock Model",
  "model": "Model Name",
  "category": "jtmspro",
  "entities": {
    "lock": {
      "unlock_dp": 71
    },
    "battery_sensor": {
      "dp": [8]
    },
    "volume_select": {
      "dp": 31,
      "dp_type": "enum",
      "options": ["mute", "normal"]
    }
  },
  "services": {
    "add_pin": { "dp": 1 },
    "delete_credential": { "dp": 2 }
  },
  "state_map": {
    "8":  { "key": "battery_percent", "parse": "int" },
    "47": { "key": "motor_state", "parse": "bool" },
    "31": { "key": "volume", "parse": "raw_byte" }
  }
}
```

### Profile Reference

**`entities`** — controls which HA entities are created:

| Key | Entity | Notes |
|-----|--------|-------|
| `lock` | Lock entity | `unlock_dp` is the DP used for lock/unlock (usually 71) |
| `battery_sensor` | Battery sensor | `dp`: array of DPs to read. Optional `trigger_dp` + `trigger_payload` for models that need a trigger. |
| `volume_select` | Volume dropdown | `options`: list of volume level names |
| `double_lock_switch` | Privacy lock switch | `dp`: DP number, `dp_type`: `"bool"` |
| `passage_mode_switch` | Passage mode switch | `dp`: DP number, `dp_type`: `"bool"` |
| `auto_lock_time_number` | Auto-lock delay | `dp`, `dp_type`: `"value"`, `min`, `max`, `unit` |

**`state_map`** — maps incoming DP reports to internal state keys:

| Parse type | Description |
|-----------|-------------|
| `int` | Integer value (e.g. battery percentage) |
| `bool` | Boolean (True/False) |
| `raw_byte` | Single byte as integer |
| `battery_state_enum` | Maps to high/medium/low/exhausted |
| `ignore` | DP is received but discarded |

**`services`** — maps service calls to DPs:

| Key | Service | Notes |
|-----|---------|-------|
| `add_pin` | PIN enrollment | `dp`: credential DP (usually 1) |
| `add_fingerprint` | Fingerprint enrollment | `dp`: credential DP, optional `sync_dp` |
| `add_card` | Card enrollment | `dp`: credential DP, optional `sync_dp` |
| `delete_credential` | Delete credential | `dp`: delete DP (usually 2) |
| `create_temp_password` | Temporary password | `dp`: temp password DP (usually 51) |

**`protocol_version`** — set to `3` for V3 devices (1-byte DP length). Defaults to `4`.

### Finding Your Lock's DPs

To discover which DPs your lock supports, you'll need a Tuya IoT Platform developer account. The best guide for setting this up is the [LocalTuya Cloud API setup guide](https://xzetsubou.github.io/hass-localtuya/cloud_api/). Once configured, you can query your device's DP schema through the Tuya IoT Platform's **Device Management** page.

## Development Tools

The `tools/` directory contains standalone scripts used during development. These are useful for debugging, protocol analysis, and direct lock interaction outside of Home Assistant.

### lock_control.py

Direct BLE lock control CLI. Supports all lock operations.

```bash
cd tools/

# Unlock/lock
python3 lock_control.py unlock71
python3 lock_control.py lock71

# Read status
python3 lock_control.py status

# Manage credentials
python3 lock_control.py add-pin 1 123456
python3 lock_control.py add-fingerprint 2
python3 lock_control.py delete-method 1 password 1

# Change settings
python3 lock_control.py volume normal
python3 lock_control.py double-lock on
python3 lock_control.py auto-lock on

# Write arbitrary DP
python3 lock_control.py dp 47 1 01

# Monitor lock events
python3 lock_control.py listen
```

Requires `bleak` and `cryptography`. Edit the constants at the top of the file (`DEFAULT_MAC`, `LOGIN_KEY`, `VIRTUAL_ID`) for your device.

### decode_btsnoop.py

Decodes Tuya BLE protocol frames from Bluetooth packet captures (Android btsnoop or Apple PacketLogger format).

```bash
python3 tools/decode_btsnoop.py capture.btsnoop --login-key DEADBEEF1234
```

### cloud_watch.py

Polls the Tuya cloud API to monitor DP changes in real-time. Useful for discovering which DPs your lock reports.

```bash
export TUYA_CLIENT_ID="your_client_id"
export TUYA_SECRET="your_secret"
export TUYA_DEVICE_ID="your_device_id"
python3 tools/cloud_watch.py
```

### scan_adv.py

Passive BLE advertisement scanner. Dumps service data, manufacturer data, and attempts UUID decryption.

```bash
python3 tools/scan_adv.py
```

## Contributing

Contributions are welcome! The most helpful ways to contribute:

- **Test with new lock models** and submit device profiles
- **Report issues** with specific lock models, firmware versions, and HA logs
- **Improve documentation** for setup edge cases and troubleshooting

## License

MIT
