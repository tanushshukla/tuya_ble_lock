"""Tuya BLE Smart Lock integration — hub-based architecture.

One config entry per Tuya cloud account. All locks are devices under that hub.
Per-device BLE credentials are stored in a separate DeviceStore.
"""

from __future__ import annotations

import asyncio
import logging

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.components import bluetooth
from homeassistant.components.bluetooth.match import ADDRESS, BluetoothCallbackMatcher
from homeassistant.const import Platform
from homeassistant.helpers import device_registry as dr

from .const import (
    DOMAIN,
    SERVICE_UUID,
    CONF_TUYA_EMAIL,
    CONF_TUYA_PASSWORD,
    CONF_TUYA_COUNTRY,
    CONF_TUYA_REGION,
)
from .credential_store import CredentialStore
from .cloud_monitor import build_monitors
from .control import ControlKeys
from .device_store import DeviceStore
from .directory import Directory, DirectoryStore
from .device_profiles import MONITOR_PRODUCTS, async_load_profile
from .models import TuyaBLELockData
from .management import Management
from .panel import async_register_panel, async_remove_panel
from .sharing import SharingAdapter

_LOGGER = logging.getLogger(__name__)

# All platforms — switch is always loaded (persistent connection switch)
ALL_PLATFORMS = [
    Platform.LOCK,
    Platform.SENSOR,
    Platform.BUTTON,
    Platform.SWITCH,
    Platform.SELECT,
    Platform.NUMBER,
]


def _register_ble_updates(hass, entry, mac, session, coordinator, monitor, device):
    """Keep registration replay and route selection local to this lock."""
    address = mac.upper()
    replaying = True

    def observe(info):
        if (session.missing_v2_account or not info.connectable or coordinator._stopping
                or info.device.address.upper() != address
                or getattr(info, 'address', address).upper() != address):
            return False, False
        was_v2 = session.requires_v2
        retire = session.observe_fd50(info.service_data.get(SERVICE_UUID, b''))
        if retire and session.missing_v2_account:
            entry.async_create_background_task(
                hass, session.async_disconnect(), 'tuya_ble_lock_retire_classic',
            )
        if not was_v2 and session.requires_v2:
            coordinator._publish_transport()
        return not session.missing_v2_account, retire

    if monitor and device:
        info = bluetooth.async_last_service_info(hass, mac, connectable=True)
        if info:
            observe(info)

    @callback
    def update_ble(info: bluetooth.BluetoothServiceInfoBleak, change: bluetooth.BluetoothChange) -> None:
        nonlocal device
        refresh = False
        if monitor:
            allowed, refresh = observe(info)
            if not allowed:
                return
            if replaying:
                # Process all security flags before scheduling any startup work.
                # Cached history must not replace HA's selected proxy route.
                if device is None:
                    device = info.device
                    session.set_ble_device(device)
                return
        if session.set_ble_device(info.device) or refresh:
            entry.async_create_background_task(
                hass, coordinator.async_one_shot_status(), 'tuya_ble_lock_late_status',
            )

    entry.async_on_unload(bluetooth.async_register_callback(
        hass, update_ble, BluetoothCallbackMatcher({ADDRESS: mac}), bluetooth.BluetoothScanningMode.ACTIVE,
    ))
    replaying = False
    if device and not (monitor and session.missing_v2_account):
        entry.async_create_background_task(
            hass, coordinator.async_one_shot_status(), f'tuya_ble_lock_status_{mac}',
        )


def _platforms_for_devices(profiles: dict[str, dict]) -> list[Platform]:
    """Determine which platforms to load based on all device profiles."""
    platforms = {Platform.LOCK, Platform.SENSOR, Platform.BUTTON, Platform.SWITCH}
    for profile in profiles.values():
        entities = profile.get("entities", {})
        if "volume_select" in entities:
            platforms.add(Platform.SELECT)
        if "auto_lock_time_number" in entities:
            platforms.add(Platform.NUMBER)
        if profile.get("settings"):
            platforms |= {Platform.SELECT, Platform.NUMBER}
    return list(platforms)


async def async_setup(hass: HomeAssistant, config: dict) -> bool:
    from .management_ws import register
    from .services import async_register_services

    # Migrate legacy per-device entries (v1) to hub model (v2)
    await _async_migrate_legacy_entries(hass)

    await async_register_services(hass)
    register(hass)
    return True


async def _async_migrate_legacy_entries(hass: HomeAssistant) -> None:
    """Merge old per-device config entries into a single hub entry."""
    entries = hass.config_entries.async_entries(DOMAIN)
    legacy = [e for e in entries if e.version < 2]
    if not legacy:
        return

    _LOGGER.info("Migrating %d legacy config entries to hub model", len(legacy))

    # Load or create device store
    device_store = DeviceStore(hass)
    await device_store.async_load()

    # Collect cloud creds from first entry that has them
    cloud_creds = {}
    for entry in legacy:
        opts = entry.options or {}
        if opts.get(CONF_TUYA_EMAIL):
            cloud_creds = {
                CONF_TUYA_EMAIL: opts[CONF_TUYA_EMAIL],
                CONF_TUYA_PASSWORD: opts.get(CONF_TUYA_PASSWORD, ""),
                CONF_TUYA_COUNTRY: opts.get(CONF_TUYA_COUNTRY, ""),
                CONF_TUYA_REGION: opts.get(CONF_TUYA_REGION, ""),
            }
            break

    # Move all device data to the store and update credential records
    from .credential_store import CredentialStore
    cred_store = CredentialStore(hass)
    await cred_store.async_load()

    for entry in legacy:
        mac = entry.data.get("device_mac", "").upper()
        if mac and not device_store.get_device(mac):
            await device_store.async_add_device(mac, {
                "uuid": entry.data.get("device_uuid", ""),
                "login_key": entry.data.get("login_key", ""),
                "virtual_id": entry.data.get("virtual_id", ""),
                "auth_key": entry.data.get("auth_key", ""),
                "product_id": entry.data.get("product_id", ""),
                "name": entry.title,
            })
        # Update credential records: old entry_id -> MAC
        for cid, cdata in list(cred_store._data.get("credentials", {}).items()):
            if cdata.get("lock_entry_id") == entry.entry_id:
                cdata["lock_entry_id"] = mac
        for pid, pdata in list(cred_store._data.get("temp_passwords", {}).items()):
            if pdata.get("lock_entry_id") == entry.entry_id:
                pdata["lock_entry_id"] = mac
    await cred_store.async_save()

    # Convert first entry to hub format (v2)
    hub_entry = legacy[0]
    hass.config_entries.async_update_entry(
        hub_entry,
        data=cloud_creds,
        options={},
        version=2,
        unique_id=cloud_creds.get(CONF_TUYA_EMAIL, "tuya_ble_lock_hub"),
        title="Tuya BLE Locks",
    )

    # Remove remaining legacy entries
    for entry in legacy[1:]:
        await hass.config_entries.async_remove(entry.entry_id)

    _LOGGER.info(
        "Migration complete: hub entry=%s, %d devices in store",
        hub_entry.entry_id, len(device_store.devices),
    )


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    if DOMAIN not in hass.data:
        hass.data[DOMAIN] = {}

    # Load stores
    device_store = DeviceStore(hass)
    await device_store.async_load()

    if "credential_store" not in hass.data[DOMAIN]:
        cred_store = CredentialStore(hass)
        await cred_store.async_load()
        hass.data[DOMAIN]["credential_store"] = cred_store
    credential_store = hass.data[DOMAIN]["credential_store"]

    directory = Directory(DirectoryStore(hass, f'{DOMAIN}.directory.{entry.entry_id}'))
    await directory.async_load()

    # Register hub device in device registry
    dev_reg = dr.async_get(hass)
    dev_reg.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, entry.entry_id)},
        name="Tuya BLE Locks",
        manufacturer="Tuya",
        model="BLE Lock Hub",
    )

    # Create coordinators for each known device
    from .ble_session import TuyaBLELockSession
    from .coordinator import TuyaBLELockCoordinator

    coordinators: dict[str, TuyaBLELockCoordinator] = {}
    sharing: dict[str, SharingAdapter] = {}
    profiles: dict[str, dict] = {}

    for mac, dev_data in device_store.devices.items():
        try:
            if not isinstance(dev_data, dict):
                raise TypeError
            login_key = bytes.fromhex(dev_data.get('login_key', ''))
            virtual_id = bytes.fromhex(dev_data.get('virtual_id', ''))
            device_uuid = dev_data.get('uuid', '')
            if dev_data.get('product_id') in MONITOR_PRODUCTS and (
                not isinstance(device_uuid, str) or len(device_uuid) != 16 or not device_uuid.isascii()
                or len(login_key) != 6 or len(virtual_id) != 22 or not virtual_id.rstrip(b'\0')
                or login_key.hex() != dev_data['login_key']
                or virtual_id.hex() != dev_data['virtual_id']
            ):
                raise ValueError
        except (KeyError, ValueError, TypeError):
            _LOGGER.warning('Skipping device with invalid stored credentials')
            continue
        ble_device = bluetooth.async_ble_device_from_address(hass, mac, connectable=True)
        if not ble_device and dev_data.get('product_id') not in MONITOR_PRODUCTS:
            _LOGGER.debug("BLE device %s not available at startup, skipping", mac)
            continue

        product_id = dev_data.get("product_id")
        device_name = dev_data.get("name", mac)

        profile = await async_load_profile(hass, product_id)
        if product_id in MONITOR_PRODUCTS and (profile.get('monitor_only') is not True
                or profile.get('product_id') != product_id or profile.get('category') != 'jtmspro'):
            _LOGGER.error('Monitoring profile missing or mismatched; skipping device')
            continue
        profiles[mac] = profile

        protocol_version = profile.get("protocol_version", 4)
        session = TuyaBLELockSession(
            hass, ble_device, login_key, virtual_id, device_uuid,
            protocol_version=protocol_version,
            monitor_only=profile.get('monitor_only', False),
            address=mac, record=dev_data, profile=profile, device_store=device_store,
            hub_entry=entry,
        )
        coordinator = TuyaBLELockCoordinator(
            hass, entry, mac, device_name, dev_data, ble_device, session, profile,
        )
        coordinators[mac] = coordinator

        if product_id == '0w6ulw3t' and dev_data.get('tuya_entry_id'):
            adapter = sharing[mac] = SharingAdapter(hass, mac, dev_data, profile)

            on_report = getattr(coordinator, 'on_tuya_report', lambda report: None)
            adapter.subscribe(on_report)
            entry.async_on_unload(adapter.close)

        _register_ble_updates(hass, entry, mac, session, coordinator,
                              profile.get('monitor_only', False), ble_device)

    control = ControlKeys(hass, entry)
    await control.async_load()

    platforms = _platforms_for_devices(profiles)
    runtime_data = TuyaBLELockData(
        device_store=device_store,
        credential_store=credential_store,
        directory=directory,
        coordinators=coordinators,
        sharing=sharing,
        platforms=platforms,
        control=control,
    )
    entry.runtime_data = runtime_data
    hass.data[DOMAIN]["device_store"] = device_store

    monitors = runtime_data.cloud_monitors
    runtime_data.management = Management(entry)
    try:
        await runtime_data.management.async_start()
        build_monitors(hass, entry)
        await async_register_panel(hass, entry)
        await hass.config_entries.async_forward_entry_setups(entry, platforms)
        for monitor in monitors.values():
            monitor.start()
        for mac, coordinator in coordinators.items():
            if (coordinator.profile.get('monitor_only') and coordinator.control_key is None
                    and coordinator.dispatcher.eligible('unlock')):
                entry.async_create_background_task(
                    hass, coordinator.async_refresh_control_key(), f'tuya_ble_lock_control_{mac}')
    except BaseException:
        await async_remove_panel(hass, entry)
        await runtime_data.management.async_close()
        await asyncio.gather(*(monitor.async_close() for monitor in monitors.values()))
        raise
    return True


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    await ControlKeys(hass, entry).async_remove()


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    data: TuyaBLELockData = entry.runtime_data
    monitors = getattr(data, 'cloud_monitors', {})
    for invalidate in list(getattr(data, 'cloud_flows', {}).values()):
        invalidate(None)
    # Block new work on every lock before waiting for any one connection.
    for coordinator in data.coordinators.values():
        coordinator._stopping = True
    if manager := getattr(data, 'management', None):
        await manager.async_close()
        await async_remove_panel(hass, entry)
    await asyncio.gather(*(
        coordinator.async_shutdown() if hasattr(coordinator, 'async_shutdown')
        else coordinator._session.async_disconnect()
        for coordinator in data.coordinators.values()
    ), *(monitor.async_close() for monitor in monitors.values()), *getattr(data, 'cloud_tasks', ()))
    return await hass.config_entries.async_unload_platforms(entry, data.platforms)
