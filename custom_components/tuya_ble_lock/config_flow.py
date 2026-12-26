"""Config flow for Tuya BLE Smart Lock — hub-based architecture.

Creates a single config entry per Tuya cloud account. When new BLE locks
are discovered, they are auto-added to the device store and the entry is
reloaded to pick them up.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
from weakref import ref

import voluptuous as vol

from homeassistant import config_entries
from homeassistant.const import CONF_EMAIL, CONF_PASSWORD
from homeassistant.components import bluetooth
from homeassistant.core import callback
from homeassistant.helpers.selector import TextSelector, TextSelectorConfig, TextSelectorType

from . import cloud_monitor as cloud
from .capabilities import account_stamp, imported_material, key_status, official_uid
from .cloud_identity import resolve_device_id, verify_binding
from .const import (
    DOMAIN,
    CONF_TUYA_EMAIL,
    CONF_TUYA_PASSWORD,
    CONF_TUYA_COUNTRY,
    CONF_TUYA_REGION,
)
from .device_store import DeviceStore
from .device_profiles import H01, MONITOR_PRODUCTS, monitor_record, selected_device
from .provisioning import async_fetch_pair
from .readiness import readiness
from .tuya_cloud import async_fetch_auth_key

_LOGGER = logging.getLogger(__name__)


def _decrypt_uuid(service_data: bytes, encrypted_id: bytes) -> str:
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    key = hashlib.md5(service_data).digest()
    dec = Cipher(algorithms.AES(key), modes.CBC(key)).decryptor()
    return (dec.update(encrypted_id) + dec.finalize()).decode("ascii").rstrip("\x00")


STEP_CLOUD_SCHEMA = vol.Schema({
    vol.Required(CONF_EMAIL): str,
    vol.Required(CONF_PASSWORD): str,
    vol.Required("country_code", description={"suggested_value": "1"}): str,
    vol.Required("region", default="us"): vol.In(["us", "eu", "cn", "in"]),
})


class TuyaBLELockConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    VERSION = 2

    @staticmethod
    @callback
    def async_get_options_flow(config_entry):
        return CloudOptionsFlow()

    def __init__(self):
        self._mac = None
        self._name = None
        self._uuid = None
        self._email = None
        self._password = None
        self._country = None
        self._region = None

    # ---- BLE discovery ----

    async def async_step_bluetooth(self, discovery_info):
        self._mac = discovery_info.address
        self._name = discovery_info.name or self._mac

        # Try decrypt UUID from FD50 service data
        svc_data = None
        for suuid, sd in (discovery_info.service_data or {}).items():
            if "fd50" in suuid.lower():
                svc_data = sd
                break
        man = discovery_info.manufacturer_data.get(0x07D0)
        if svc_data and man and len(man) >= 20:
            try:
                self._uuid = _decrypt_uuid(bytes(svc_data), bytes(man[4:20]))
            except Exception:
                self._uuid = None

        # Check if already known in device store
        existing_entries = self._async_current_entries()
        if existing_entries:
            entry = existing_entries[0]
            if entry.data.get('monitor_hub'):
                return self.async_abort(reason='manual_monitor')
            device_store = DeviceStore(self.hass)
            await device_store.async_load()
            if device_store.get_device(self._mac):
                return self.async_abort(reason="already_configured")
            # Hub exists — try auto-add using stored creds
            return await self._async_auto_add_device(entry, device_store)

        # No hub entry yet — set unique_id and start cloud login
        await self.async_set_unique_id(self._mac)
        self._abort_if_unique_id_configured()
        return await self.async_step_cloud_login()

    async def _async_auto_add_device(self, entry, device_store):
        """Auto-add a discovered device using the hub's cloud credentials."""
        creds = entry.data
        email = creds.get(CONF_TUYA_EMAIL, "")
        password = creds.get(CONF_TUYA_PASSWORD, "")
        country = creds.get(CONF_TUYA_COUNTRY, "")
        region = creds.get(CONF_TUYA_REGION, "")

        if not email or not password:
            _LOGGER.warning("Hub entry has no cloud credentials, cannot auto-add %s", self._mac)
            return self.async_abort(reason="missing_credentials")

        try:
            cloud_result = await async_fetch_auth_key(
                self.hass, self._uuid or "", email, password,
                country, region, device_mac=self._mac or "",
            )
        except Exception:
            _LOGGER.debug("Auto-add cloud fetch failed for %s", self._mac, exc_info=True)
            return self.async_abort(reason="cloud_fetch_failed")

        auth_key = cloud_result.get("auth_key", "")
        local_key = cloud_result.get("local_key", "")
        device_id = cloud_result.get("device_id", "")
        product_id = cloud_result.get("product_id", "")
        if product_id in MONITOR_PRODUCTS:
            return self.async_abort(reason='manual_monitor')
        name = cloud_result.get("name") or self._name or self._mac
        uuid = cloud_result.get("uuid") or self._uuid or ""

        if local_key and device_id:
            # Device already bound to Tuya account — derive BLE credentials
            login_key = local_key[:6].encode()
            virtual_id = (device_id.encode() + b"\x00" * 22)[:22]
            await device_store.async_add_device(self._mac, {
                "uuid": uuid,
                "login_key": login_key.hex(),
                "virtual_id": virtual_id.hex(),
                "auth_key": auth_key,
                "product_id": product_id,
                "name": name,
            })
            _LOGGER.info("Auto-added device %s (%s) to hub", name, self._mac)
            # Reload entry to pick up new device
            await self.hass.config_entries.async_reload(entry.entry_id)
            return self.async_abort(reason="device_added")

        # Device not bound — need BLE pairing (show confirm to user)
        self._email = email
        self._password = password
        self._country = country
        self._region = region
        return await self.async_step_confirm_new_device()

    async def async_step_confirm_new_device(self, user_input=None):
        """Confirm adding a new lock that needs BLE pairing."""
        if user_input is not None:
            # TODO: BLE pairing for unbound devices under hub
            # For now, this path is rare — most devices are already in the Tuya app
            return self.async_abort(reason="pairing_not_implemented")
        return self.async_show_form(
            step_id="confirm_new_device",
            description_placeholders={"name": self._name, "mac": self._mac},
        )

    # ---- Manual setup (first hub creation) ----

    async def async_step_user(self, user_input=None):
        """Manual setup entry point."""
        if self._async_current_entries():
            return await self.async_step_monitor()
        return self.async_show_menu(step_id='user', menu_options=['monitor', 'cloud_login'])

    async def async_step_monitor(self, user_input=None):
        """Add one owner-confirmed monitor without a separate cloud login."""
        if user_input is None:
            accounts = {
                entry.entry_id: f'{entry.title} ({entry.entry_id[-6:]})'
                for entry in self.hass.config_entries.async_entries('tuya')
            }
            if not accounts:
                return self.async_abort(reason='invalid_monitor')
            return self.async_show_form(step_id='monitor', data_schema=vol.Schema({
                vol.Required('tuya_entry_id'): vol.In(accounts),
                vol.Required('device_id'): str,
                vol.Required('address'): str,
                vol.Required('confirm', default=False): bool,
            }))
        address = user_input['address'].strip().upper()
        info = bluetooth.async_last_service_info(self.hass, address, connectable=True)
        fd50 = '0000fd50-0000-1000-8000-00805f9b34fb'
        if not user_input['confirm'] or not info or (
            fd50 not in info.service_uuids and fd50 not in info.service_data
        ):
            return self.async_abort(reason='invalid_monitor')
        await self.async_set_unique_id('monitor_setup')
        store = DeviceStore(self.hass)
        await store.async_load()
        record = monitor_record(
            self.hass.config_entries.async_entries('tuya'), user_input['device_id'].strip(),
            info.address, address, store.devices, entry_id=user_input.get('tuya_entry_id'),
        )
        if not record:
            return self.async_abort(reason='invalid_monitor')
        if record['product_id'] == H01:
            service = info.service_data.get(fd50) or b''
            if len(service) < 4 or service[0] & 0xF9 != 0x49 or not service[1] & 0x08:
                return self.async_abort(reason='invalid_monitor')
        manufacturer = info.manufacturer_data.get(0x07D0)
        if info.service_data.get(fd50) and manufacturer and len(manufacturer) >= 20:
            try:
                advertised = _decrypt_uuid(bytes(info.service_data[fd50]), bytes(manufacturer[4:20]))
            except (UnicodeError, ValueError):
                advertised = None
            if advertised and advertised != record['uuid']:
                return self.async_abort(reason='invalid_monitor')
        entries = self._async_current_entries()
        await store.async_add_device(address, record)
        if entries:
            await self.hass.config_entries.async_reload(entries[0].entry_id)
            return self.async_abort(reason='device_added')
        await self.async_set_unique_id('tuya_ble_lock_hub')
        return self.async_create_entry(title='Tuya BLE Locks', data={'monitor_hub': True})

    async def async_step_cloud_login(self, user_input=None):
        if user_input:
            self._email = user_input[CONF_EMAIL]
            self._password = user_input[CONF_PASSWORD]
            self._country = user_input["country_code"]
            self._region = user_input["region"]

            # Validate credentials by attempting a cloud call
            try:
                if self._mac:
                    cloud_result = await async_fetch_auth_key(
                        self.hass, self._uuid or "", self._email,
                        self._password, self._country, self._region,
                        device_mac=self._mac or "",
                    )
                    # If we got device data, store it
                    return await self._create_hub_with_device(cloud_result)
                else:
                    # No device discovered yet — just create hub with creds
                    return await self._create_hub_entry()
            except Exception:
                _LOGGER.exception("Cloud login failed")
                return self.async_show_form(
                    step_id="cloud_login",
                    data_schema=STEP_CLOUD_SCHEMA,
                    errors={"base": "auth_key_failed"},
                )

        return self.async_show_form(
            step_id="cloud_login",
            data_schema=STEP_CLOUD_SCHEMA,
        )

    async def _create_hub_with_device(self, cloud_result: dict):
        """Create the hub entry and add the first device."""
        if cloud_result.get('product_id') in MONITOR_PRODUCTS:
            return self.async_abort(reason='manual_monitor')
        auth_key = cloud_result.get("auth_key", "")
        local_key = cloud_result.get("local_key", "")
        device_id = cloud_result.get("device_id", "")
        product_id = cloud_result.get("product_id", "")
        name = cloud_result.get("name") or self._name or self._mac
        uuid = cloud_result.get("uuid") or self._uuid or ""

        # Save device to store
        device_store = DeviceStore(self.hass)
        await device_store.async_load()

        if local_key and device_id:
            login_key = local_key[:6].encode()
            virtual_id = (device_id.encode() + b"\x00" * 22)[:22]
            await device_store.async_add_device(self._mac, {
                "uuid": uuid,
                "login_key": login_key.hex(),
                "virtual_id": virtual_id.hex(),
                "auth_key": auth_key,
                "product_id": product_id,
                "name": name,
            })

        return await self._create_hub_entry()

    async def _create_hub_entry(self):
        """Create the single hub config entry with cloud credentials."""
        await self.async_set_unique_id(self._email)
        self._abort_if_unique_id_configured()
        return self.async_create_entry(
            title="Tuya BLE Locks",
            data={
                CONF_TUYA_EMAIL: self._email,
                CONF_TUYA_PASSWORD: self._password,
                CONF_TUYA_COUNTRY: self._country,
                CONF_TUYA_REGION: self._region,
            },
        )

    # ---- Reauth ----

    async def async_step_reauth(self, user_input=None):
        return await self.async_step_cloud_login()


class CloudOptionsFlow(config_entries.OptionsFlow):
    """Edit one registered lock. Keep project credentials out of options."""

    _removed = False
    _timer = _pending = _validation = _owner = None

    def _watch(self, seconds):
        self._owner().cloud_flows[self.flow_id] = self._invalidate
        self._timer = cloud.call_later(seconds, self._invalidate)

    def _clear(self):
        self._pending = None
        if self._timer:
            self._timer.cancel()
            self._timer = None
        if self._owner and (runtime := self._owner()):
            runtime.cloud_flows.pop(self.flow_id, None)
        if self.cur_step and self.cur_step.get('step_id') == 'reports':
            self.cur_step['description_placeholders'].clear()

    def _invalidate(self, mac=None):
        if mac is not None and mac != self._mac:
            # Another edit invalidates pending saves across the project. An
            # independent report view is still valid until its own deadline.
            if self.cur_step['step_id'] == 'reports' or self._owner().cloud_revision == self._revision:
                return
        self._removed = True
        self._clear()
        if self._validation:
            # Let the outstanding configure call return an abort to HA itself.
            self._validation.cancel()
        else:
            self.hass.config_entries.options.async_abort(self.flow_id)

    @callback
    def async_remove(self):
        # HA can dismiss a flow while its detail request is still in flight.
        self._removed = True
        self._clear()
        if self._validation:
            self._validation.cancel()
        super().async_remove()

    @property
    def _config(self):
        return self.config_entry.data.get('cloud_monitor', {})

    @property
    def _bindings(self):
        return self._config.get('bindings', {})

    @property
    def _ble_bindings(self):
        return self.config_entry.data.get('ble_bindings', {})

    def _stamp(self):
        # Polls may change suspension while editing. Merge from live rows on save.
        rows = {mac: {k: v for k, v in row.items() if k != 'suspended'}
                for mac, row in self._bindings.items()}
        state = (dict(self._config, bindings=rows), self._ble_bindings, self._owner().device_store.devices)
        return hashlib.sha256(repr(state).encode()).digest()

    async def async_step_init(self, user_input=None):
        if user_input is None:
            runtime = getattr(self.config_entry, 'runtime_data', None)
            if not runtime:
                return self.async_abort(reason='unloaded')
            self._owner = ref(runtime)
            self._revision = runtime.cloud_revision
            self._original = self._stamp()
            locks = {mac: f'{c.device_name} ({mac})' for mac, c in runtime.coordinators.items()
                     if runtime.device_store.devices[mac].get('product_id') in MONITOR_PRODUCTS}
            for mac in self._bindings:  # Allow offline removal of a stale binding.
                locks.setdefault(mac, mac)
            for mac in self._ble_bindings:
                locks.setdefault(mac, mac)
            if not locks:
                return self.async_abort(reason='no_locks')
            return self.async_show_form(step_id='init', data_schema=vol.Schema({
                vol.Required('mac'): vol.In(locks),
            }))
        self._mac = user_input['mac']
        return await self.async_step_settings()

    def _current(self):
        if self._removed:
            return False
        entry = self.config_entry
        runtime = self._owner()
        return (runtime is not None and entry.state == config_entries.ConfigEntryState.LOADED
                and getattr(entry, 'runtime_data', None) is runtime
                and runtime.cloud_revision == self._revision and self._stamp() == self._original)

    async def async_step_settings(self, user_input=None):
        if not self._current():
            return self.async_abort(reason='changed')
        local_only = self._owner().device_store.devices.get(self._mac, {}).get('product_id') == H01
        if user_input is None:
            fields = {} if local_only else {vol.Required('enabled', default=self._mac in self._bindings): bool}
            if self._mac in self._owner().cloud_monitors:
                fields[vol.Optional('show_reports', default=False)] = bool
            runtime = self._owner()
            coordinator = runtime.coordinators.get(self._mac)
            actions = {'none': 'Keep Bluetooth settings'}
            if coordinator and self._mac not in self._ble_bindings:
                actions['import'] = 'Import Security V2 keys'
            if self._mac in self._ble_bindings:
                actions['remove'] = 'Remove Security V2 keys'
            fields[vol.Optional('ble_action', default='none')] = vol.In(actions)
            status = readiness(self._accounts(), runtime.device_store.devices, self._mac,
                               self._bindings.get(self._mac, {}), coordinator._session if coordinator else None)
            return self.async_show_form(step_id='settings', data_schema=vol.Schema(fields),
                                        description_placeholders=status)
        if user_input.get('ble_action') == 'import':
            return await self.async_step_ble_import()
        if user_input.get('ble_action') == 'remove':
            return await self.async_step_ble_remove()
        if local_only:
            return self.async_abort(reason='closed')
        if user_input.get('show_reports'):
            return await self.async_step_reports()
        if user_input['enabled']:
            return await self.async_step_bind()
        if self._mac not in self._bindings:
            return self.async_abort(reason='already_off')
        bindings = dict(self._bindings)
        del bindings[self._mac]
        return self._save(dict(self._config, bindings=bindings) if bindings else None)

    def _ble_target(self, account):
        entries = self._accounts()
        devices = self._owner().device_store.devices
        device_id = resolve_device_id(entries, devices, self._mac, account)
        target = selected_device(entries, account, device_id)
        if not target or key_status(target['local_key']) != 'Available':
            raise ValueError
        entry = next(e for e in entries if e.entry_id == account)
        return (device_id, account_stamp(entry), id(entry), id(entry.runtime_data),
                hashlib.sha256(target['local_key'].encode()).digest())

    async def async_step_ble_import(self, user_input=None):
        if not self._current() or self._validation or self._mac in self._ble_bindings:
            return self.async_abort(reason='changed')
        if user_input is None:
            self._targets = {}
            accounts = {}
            for entry in self._accounts():
                account = entry.entry_id
                try:
                    self._targets[account] = self._ble_target(account)
                except ValueError:
                    continue
                accounts[account] = f'Tuya …{account[-6:]}'
            if not accounts:
                return self.async_abort(reason='ble_identity')
            masked = TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD))
            return self.async_show_form(step_id='ble_import', data_schema=vol.Schema({
                vol.Required('entry_id'): vol.In(accounts),
                vol.Required(CONF_EMAIL): masked,
                vol.Required(CONF_PASSWORD): masked,
                vol.Required('country_code'): str,
            }))

        account = user_input['entry_id']
        target = self._targets.get(account)

        def current_uid():
            # Recheck after sign-in, before disclosing the device ID to the SDK.
            if not self._current() or not target or target != self._ble_target(account):
                raise ValueError('changed')
            return official_uid(next(e for e in self._accounts() if e.entry_id == account))

        try:
            current_uid()
            self._watch(90)
            self._validation = asyncio.create_task(async_fetch_pair(
                self.hass, user_input[CONF_EMAIL].strip(), user_input[CONF_PASSWORD],
                user_input['country_code'].strip(), target[0], current_uid=current_uid))
            pair = await self._validation
            if not self._current() or target != self._ble_target(account):
                return self.async_abort(reason='changed')
            row = dict(pair, address=self._mac, entry_id=account, account_stamp=target[1])
            devices = self._owner().device_store.devices
            if not imported_material(self._accounts(), devices, self._mac, row):
                return self.async_abort(reason='ble_identity')
        except asyncio.CancelledError:
            if self._removed and not asyncio.current_task().cancelling():
                return self.async_abort(reason='changed')
            raise
        except Exception:
            return self.async_abort(reason='ble_failed')
        finally:
            self._validation = None
            self._clear()
        return await self._save_ble(row)

    async def async_step_ble_remove(self, user_input=None):
        if not self._current() or self._mac not in self._ble_bindings:
            return self.async_abort(reason='changed')
        if user_input is None:
            return self.async_show_form(step_id='ble_remove', data_schema=vol.Schema({}))
        return await self._save_ble(None)

    async def _save_ble(self, row):
        if asyncio.current_task().cancelling():
            raise asyncio.CancelledError
        if not self._current():
            return self.async_abort(reason='changed')
        entry = self.config_entry
        data = dict(entry.data)
        rows = dict(data.pop('ble_bindings', {}))
        if row is None:
            del rows[self._mac]
        elif self._mac in rows:
            return self.async_abort(reason='changed')
        else:
            rows[self._mac] = row
        if rows:
            data['ble_bindings'] = rows
        self.hass.config_entries.async_update_entry(entry, data=data)
        # An import followed by removal can restore the original stamp if both
        # reloads fail. Advance the shared Configure revision on every commit.
        runtime = self._owner()
        runtime.cloud_revision += 1
        coordinator = runtime.coordinators.get(self._mac)
        if coordinator:
            coordinator._session.invalidate_binding()
        try:
            loaded = await self.hass.config_entries.async_reload(entry.entry_id)
        except Exception:
            loaded = False
        if not loaded:
            return self.async_abort(reason='ble_reload')
        return self.async_create_entry(title='', data=dict(entry.options))

    async def async_step_reports(self, user_input=None):
        if user_input is not None:
            return self.async_abort(reason='closed')
        if not self._current():
            return self.async_abort(reason='changed')
        if self._timer:
            # Fetching the same form again must not extend its retention.
            return self.cur_step
        monitor = self._owner().cloud_monitors[self._mac]
        now = cloud.utcnow()
        reports = monitor.private_reports(now=now)
        if reports is None:
            return self.async_abort(reason='identity')
        self._watch(monitor.report_lifetime(now))
        return self.async_show_form(step_id='reports', data_schema=vol.Schema({}),
                                    description_placeholders=reports)

    def _accounts(self):
        return self.hass.config_entries.async_entries('tuya')

    async def async_step_bind(self, user_input=None):
        if not self._current():
            return self.async_abort(reason='changed')
        if user_input is None:
            accounts = {e.entry_id: f'{e.title} ({e.entry_id[-6:]})' for e in self._accounts()}
            if not accounts:
                return self.async_abort(reason='identity')
            minutes = self._bindings.get(self._mac, {}).get('minutes', 15)
            fields = {
                vol.Required('entry_id'): vol.In(accounts),
                vol.Required('minutes', default=minutes): vol.In([0, 5, 15, 30, 60]),
            }
            # Never rotate a shared project while editing just one sibling.
            if not self._bindings.keys() - {self._mac}:
                key = vol.Optional if self._config else vol.Required
                fields[key('client_id')] = str
                fields[key('secret')] = TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD))
            return self.async_show_form(step_id='bind', data_schema=vol.Schema(fields))

        self._account = user_input['entry_id']
        self._minutes = int(user_input['minutes'])
        if user_input.get('client_id') or user_input.get('secret') or not self._config:
            client = user_input.get('client_id', '').strip()
            secret = user_input.get('secret', '')
            if not client or not secret.strip():
                return self.async_abort(reason='credentials')
            self._pending = (client, secret)
        self._watch(300)
        intervals = [row.get('minutes', 15) for mac, row in self._bindings.items() if mac != self._mac]
        intervals.append(self._minutes)
        self._requests = sum(3 * 31 * 1440 // m for m in intervals if m)
        return await self.async_step_confirm()

    async def async_step_confirm(self, user_input=None):
        if user_input is None:
            return self.async_show_form(step_id='confirm', data_schema=vol.Schema({}),
                description_placeholders={'requests': str(self._requests)})
        if not self._current():
            return self.async_abort(reason='changed')
        if self._validation:
            return self.async_abort(reason='changed')
        client, secret = self._pending or (self._config['client_id'], self._config['secret'])
        self._pending = None
        try:
            self._validation = asyncio.create_task(self._validate(client, secret))
            detail, api = await self._validation
            if not self._current():
                return self.async_abort(reason='changed')
            # Recheck live identity after the child yields control, with no await before save.
            store = self._owner().device_store
            binding = verify_binding(self._accounts(), store.devices, self._mac, self._account, detail, None)
            del detail
        except asyncio.CancelledError:
            if self._removed and not asyncio.current_task().cancelling():
                return self.async_abort(reason='changed')
            self._removed = True
            raise
        except cloud.CloudError as exc:
            reason = exc.kind if exc.kind in ('credentials', 'permission', 'plan', 'rate_limit', 'compatibility') else 'network'
            return self.async_abort(reason=reason)
        except (LookupError, ValueError, PermissionError):
            return self.async_abort(reason='identity')
        except Exception:
            return self.async_abort(reason='network')
        finally:
            self._validation = None
            self._clear()
        bindings = dict(self._bindings)
        bindings[self._mac] = dict(entry_id=binding.entry_id, device_id=binding.device_id,
                                   uid=binding.uid, minutes=self._minutes)
        config = dict(client_id=client, secret=secret, bindings=bindings)
        try:
            candidate = cloud.CloudMonitor(self.hass, self.config_entry, self._owner().coordinators[self._mac],
                                           api, binding, self._minutes, config)
        except Exception:
            return self.async_abort(reason='changed')
        return self._save(config, candidate)

    async def _validate(self, client, secret):
        api = cloud.project_client(self.hass, self.config_entry, client, secret)
        project = cloud.project_gate(self.hass, client)
        async with project.gate:
            project.check()
            if not self._current():
                raise ValueError
            store = self._owner().device_store
            device = resolve_device_id(self._accounts(), store.devices, self._mac, self._account)
            try:
                detail = await api.detail(device)
            except cloud.CloudError as exc:
                project.limit(exc)
                raise
            return detail, api

    def _save(self, config, candidate=None):
        if asyncio.current_task().cancelling():
            raise asyncio.CancelledError
        if not self._current():
            return self.async_abort(reason='changed')
        entry = self.config_entry
        cloud.replace_monitor(self.hass, entry, self._mac, config, candidate)
        return self.async_create_entry(title='', data=dict(entry.options))
