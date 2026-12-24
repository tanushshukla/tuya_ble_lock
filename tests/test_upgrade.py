"""Exercise the beta hub store in disposable Home Assistant registries."""

import asyncio
from contextlib import asynccontextmanager
from types import MappingProxyType
from unittest.mock import patch

import pytest
from homeassistant import bootstrap, config_entries, loader
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er

from custom_components import tuya_ble_lock as hub
from custom_components.tuya_ble_lock.ble_session import TuyaBLELockSession

MAC = '02:00:00:00:00:06'
BETA = dict(name='Fixture', product_id='0w6ulw3t', uuid='synthetic-uuid06',
            login_key=b'sample'.hex(), virtual_id=b'offline'.ljust(22, b'\0').hex())
ORIGINAL = {'battery': 'sensor', 'motor_report': 'sensor', 'refresh': 'button'}


def original_ids(hass):
    registry = er.async_get(hass)
    return {key: registry.async_get_entity_id(domain, hub.DOMAIN, f'{MAC}_{key}')
            for key, domain in ORIGINAL.items()}


@asynccontextmanager
async def installation(path, record=BETA):
    hass = HomeAssistant(str(path))
    hass.config.skip_pip = True
    loader.async_setup(hass)
    hass.config_entries = config_entries.ConfigEntries(hass, {})
    await bootstrap.async_load_base_functionality(hass)
    integration = await loader.async_get_integration(hass, hub.DOMAIN)
    store = hub.DeviceStore(hass)
    await store.async_load()
    await store.async_add_device(MAC, record)
    registry = er.async_get(hass)
    for key, domain in ORIGINAL.items():
        registry.async_get_or_create(domain, hub.DOMAIN, f'{MAC}_{key}',
                                     suggested_object_id=f'beta_{key}')
    before_ids = original_ids(hass)
    entry = config_entries.ConfigEntry(
        domain=hub.DOMAIN, title='Offline', version=2, minor_version=1,
        data={'monitor_hub': True}, options={}, source='user',
        unique_id='tuya_ble_lock_hub', discovery_keys=MappingProxyType({}),
        subentries_data=None)
    callbacks, writes = set(), []

    def register(hass, callback, matcher, mode):
        callbacks.add(callback)
        return lambda: callbacks.remove(callback)

    async def capture(*args, **kwargs):
        writes.append('dispatch')
        return False

    with (patch.object(integration, 'dependencies', []),
          patch.object(hub.bluetooth, 'async_ble_device_from_address', return_value=None),
          patch.object(hub.bluetooth, 'async_register_callback', register),
          patch.object(TuyaBLELockSession, '_send_encrypted', capture),
          patch.object(TuyaBLELockSession, 'async_control', capture),
          patch.object(hub.SharingAdapter, 'async_control', capture)):
        await hass.config_entries.async_add(entry)
        try:
            assert entry.state == config_entries.ConfigEntryState.LOADED
            assert not hass.config_entries.async_entries('tuya')
            assert set(entry.runtime_data.coordinators) == {MAC}
            assert entry.runtime_data.device_store.devices == {MAC: record}
            assert len(callbacks) == 1
            after_ids = original_ids(hass)
            assert before_ids == after_ids
            for entity_id in after_ids.values():
                assert registry.async_get(entity_id).config_entry_id == entry.entry_id
                assert hass.states.get(entity_id) is not None
            yield hass, entry, callbacks, writes
        finally:
            assert await hass.config_entries.async_unload(entry.entry_id)
            await hass.async_block_till_done()
            await hass.async_stop(force=True)
            assert not callbacks
            assert writes == []


def test_beta_upgrade_preserves_entities(tmp_path):
    async def run():
        async with installation(tmp_path) as (hass, entry, _, writes):
            before_ids = original_ids(hass)
            assert all(before_ids.values())
            assert await hass.config_entries.async_reload(entry.entry_id)
            after_ids = original_ids(hass)
            assert before_ids == after_ids
            for entity_id in after_ids.values():
                assert hass.states.get(entity_id) is not None
            assert writes == []
    asyncio.run(run())


def test_reload_does_not_dispatch(tmp_path):
    async def run():
        async with installation(tmp_path) as (hass, entry, callbacks, writes):
            previous = callbacks.copy()
            assert await hass.config_entries.async_reload(entry.entry_id)
            assert len(callbacks) == 1 and callbacks.isdisjoint(previous)
            coordinator = entry.runtime_data.coordinators[MAC]
            assert {'failure_stage', 'tuya_transport', 'ble_transport'} <= set(coordinator.diagnostic_keys)
            for key in coordinator.diagnostic_keys:
                entity_id = er.async_get(hass).async_get_entity_id(
                    'sensor', hub.DOMAIN, f'{MAC}_{key}')
                state = hass.states.get(entity_id)
                assert state is not None
                for secret in (MAC, BETA['uuid'], BETA['login_key'], BETA['virtual_id']):
                    assert secret not in str(state.as_dict())
            assert writes == []
    asyncio.run(run())


@pytest.mark.parametrize('record', [BETA, dict(BETA, tuya_entry_id='missing', address=MAC,
                                              category='jtmspro', device_id='offline')])
def test_unverified_routes_stay_disabled(tmp_path, record):
    async def run():
        async with installation(tmp_path, record) as (hass, entry, _, writes):
            data = entry.runtime_data
            if 'tuya_entry_id' in record:
                assert not data.sharing[MAC].available
            else:
                assert not data.sharing
            coordinator = data.coordinators[MAC]
            for request in (coordinator.async_lock, coordinator.async_unlock):
                with pytest.raises(HomeAssistantError, match='rejected'):
                    await request()
            entities = er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)
            unverified_controls = [e for e in entities if e.domain != 'sensor'
                                   and (e.domain, e.unique_id) != ('button', f'{MAC}_refresh')]
            assert not unverified_controls
            assert writes == []
    asyncio.run(run())
