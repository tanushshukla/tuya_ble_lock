"""Run real HA lock services in a temporary installation with offline routes."""

import asyncio
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import MappingProxyType, SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock, patch

import pytest
from homeassistant import bootstrap, config_entries, loader
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er

from custom_components import tuya_ble_lock as hub
from custom_components.tuya_ble_lock.capabilities import Capabilities
from custom_components.tuya_ble_lock.observations import Evidence, Observation
from test_dispatch import MAC, Route, confirmed, synthetic_routes
from custom_components.tuya_ble_lock.lock import B208Lock

DOMAIN = hub.DOMAIN


@asynccontextmanager
async def installation(tmp_path, *, grants=('lock', 'unlock'), product='0w6ulw3t'):
    hass = HomeAssistant(str(tmp_path))
    hass.config.skip_pip = True
    loader.async_setup(hass)
    hass.config_entries = config_entries.ConfigEntries(hass, {})
    await bootstrap.async_load_base_functionality(hass)
    integration = await loader.async_get_integration(hass, DOMAIN)
    entry = config_entries.ConfigEntry(domain=DOMAIN, title='Offline', version=2,
        minor_version=1, data={}, options={}, source='user', unique_id='hub',
        discovery_keys=MappingProxyType({}), subentries_data=None)
    ble, cloud = Route('ble'), Route('tuya')
    ble.product_id = product
    ble.requires_v2 = False
    ble.missing_v2_account = False
    ble.grants = set(grants)
    cloud.grants.clear()
    cloud.subscribe = Mock(return_value=lambda: None)
    cloud.close = Mock(return_value=None)
    record = {'name': 'Fixture', 'product_id': product, 'tuya_entry_id': 'fixture'}
    if product in ('0w6ulw3t', 'wzgi63aj'):
        record.update(uuid='synthetic-uuid01', login_key=b'sample'.hex(),
                      virtual_id=b'offline'.ljust(22, b'\0').hex())
    store = NS(devices={MAC: record}, async_load=AsyncMock())
    with (patch.object(integration, 'dependencies', []),
          patch.object(hub, 'DeviceStore', return_value=store),
          patch.object(hub, 'SharingAdapter', return_value=cloud),
          patch.object(hub.bluetooth, 'async_ble_device_from_address', return_value=Mock()),
          patch.object(hub.bluetooth, 'async_last_service_info', return_value=None),
          patch.object(hub.bluetooth, 'async_register_callback', return_value=lambda: None),
          patch('custom_components.tuya_ble_lock.ble_session.TuyaBLELockSession', return_value=ble)):
        await hass.config_entries.async_add(entry)
        try:
            assert entry.state == config_entries.ConfigEntryState.LOADED
            yield hass, entry, ble, cloud
        finally:
            if entry.state == config_entries.ConfigEntryState.LOADED:
                assert await hass.config_entries.async_unload(entry.entry_id)
            await hass.async_block_till_done()


def lock_id(hass):
    return er.async_get(hass).async_get_entity_id('lock', DOMAIN, f'{MAC}_lock')


@pytest.mark.parametrize('product', ['0w6ulw3t', 'wzgi63aj'], ids=['B208APRO', 'H01'])
def test_unattended_service(tmp_path, synthetic_routes, product):
    async def run():
        async with installation(tmp_path, grants=['lock'], product=product) as (hass, entry, ble, cloud):
            c = entry.runtime_data.coordinators[MAC]
            assert c.profile['product_id'] == product and c.profile['monitor_only']
            assert lock_id(hass) is None
            ble.grants.add('unlock')
            c.async_update_listeners()
            await hass.async_block_till_done()
            assert lock_id(hass) is None
            entity = B208Lock(c, entry)
            for service in (entity.async_lock, entity.async_unlock, c.async_lock, c.async_unlock):
                with pytest.raises(HomeAssistantError, match='rejected'):
                    await service()
            assert ble.calls == cloud.calls == 0
            assert await hass.config_entries.async_reload(entry.entry_id)
            assert lock_id(hass) is None
    asyncio.run(run())


def test_stale_after_acceptance(tmp_path, synthetic_routes):
    async def run():
        async with installation(tmp_path) as (hass, entry, ble, cloud):
            c = entry.runtime_data.coordinators[MAC]
            entity = B208Lock(c, entry)
            c.evidence = Evidence(MAC, timedelta(seconds=10))
            stamp = datetime.now(UTC) - timedelta(seconds=11)
            c.evidence.accept(Observation(MAC, 'ble', 'mechanism', True, stamp, stamp))
            assert await confirmed(c, 'unlock') == 'accepted'
            assert entity.is_locked is None
            now = datetime.now(UTC)
            c.evidence.accept(Observation(MAC, 'ble', 'mechanism', False, stamp, now))
            assert entity.is_locked is None
    asyncio.run(run())


@pytest.mark.parametrize('product', ['0w6ulw3t', 'wzgi63aj'], ids=['B208APRO', 'H01'])
def test_credential_services_do_not_mutate_store(tmp_path, product):
    async def run():
        async with installation(tmp_path, grants=[], product=product) as (hass, entry, ble, cloud):
            assert lock_id(hass) is None
            ble._capabilities = Capabilities(binding_matches=True, _ble_read=True)
            c = entry.runtime_data.coordinators[MAC]
            assert c.profile['product_id'] == product and c.profile['monitor_only']
            for action in (c.async_lock, c.async_unlock):
                with pytest.raises(HomeAssistantError, match='rejected'):
                    await action()
            assert lock_id(hass) is None
            for service in ('add_pin', 'add_card', 'add_fingerprint', 'delete_credential',
                            'create_temp_password', 'list_credentials'):
                data = {'device_id': MAC}
                if service in ('add_pin', 'create_temp_password'):
                    data['pin_code'] = '000000'
                if service == 'create_temp_password':
                    data.update(name='fixture', effective_time='0', expiry_time='1')
                with pytest.raises(HomeAssistantError, match='monitoring only'):
                    await hass.services.async_call(DOMAIN, service, data, blocking=True)
            assert not entry.runtime_data.credential_store.get_members()
            assert (ble.calls, cloud.calls) == (0, 0)
    asyncio.run(run())


def test_legacy_profile(tmp_path):
    async def run():
        async with installation(tmp_path, product='qqmu5mit') as (hass, entry, ble, cloud):
            entity_id = lock_id(hass)
            assert entity_id
            assert hass.states.get(entity_id).state == 'locked'
            assert not entry.runtime_data.sharing
            assert (ble.calls, cloud.calls) == (0, 0)
    asyncio.run(run())
