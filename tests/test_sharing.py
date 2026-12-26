"""Synthetic Tuya entries with HA's in-memory dispatcher."""

import asyncio
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock, patch

import pytest
from homeassistant.components.tuya.const import TUYA_HA_SIGNAL_UPDATE_ENTITY
from homeassistant.helpers.dispatcher import DATA_DISPATCHER

from custom_components import tuya_ble_lock as hub
from custom_components.tuya_ble_lock.capabilities import Capabilities
from custom_components.tuya_ble_lock.device_profiles import _load_profile_sync, monitor_record
from custom_components.tuya_ble_lock.sharing import SharingAdapter

MAC = '02:00:00:00:00:AB'
ID = 'fixture-lock'
SIGNAL = f'{TUYA_HA_SIGNAL_UPDATE_ENTITY}_{ID}'


@pytest.fixture
def setup():
    device = NS(id=ID, uuid='u'*16, local_key='k'*16, category='jtmspro',
                product_id='0w6ulw3t', online=True, status={'motor': True},
                function={'lock': True, 'unlock': True})
    api = NS(device_map={ID: device}, command_count=0)

    def send_commands(*args, **kwargs):
        api.command_count += 1

    api.send_commands = send_commands
    entry = NS(entry_id='chosen', state='loaded', runtime_data=NS(manager=api))
    entries = [entry]
    hass = NS(data={}, config_entries=NS(async_entries=lambda domain: entries if domain == 'tuya' else []))
    record = monitor_record(entries, ID, MAC, MAC, {}, entry_id='chosen')
    profile = _load_profile_sync('0w6ulw3t')
    adapter = SharingAdapter(hass, MAC, record, profile)
    return NS(**locals())


def listeners(hass):
    return list(hass.data.get(DATA_DISPATCHER, {}).get(SIGNAL, {}))


@pytest.fixture
def hub_entry(setup):
    hass = setup.hass
    cleanup = []
    entry = NS(entry_id='hub', async_on_unload=cleanup.append)
    store = NS(devices={MAC: setup.record}, async_load=AsyncMock())
    hass.data[hub.DOMAIN] = {'credential_store': Mock()}
    hass.config_entries.async_forward_entry_setups = AsyncMock()
    hass.config_entries.async_unload_platforms = AsyncMock(return_value=True)
    coordinator = NS(profile={}, _keepalive_task=None, _idle_timer=None, _session=AsyncMock())
    with (patch.object(hub, 'DeviceStore', return_value=store),
          patch.object(hub, 'ControlKeys', return_value=Mock(async_load=AsyncMock())),
          patch.object(hub.dr, 'async_get', return_value=Mock()),
          patch.object(hub.bluetooth, 'async_ble_device_from_address', return_value=None),
          patch.object(hub.bluetooth, 'async_register_callback', return_value=Mock()),
          patch.object(hub, 'async_load_profile', return_value=setup.profile),
          patch('custom_components.tuya_ble_lock.coordinator.TuyaBLELockCoordinator',
                return_value=coordinator)):
        yield entry, cleanup


def test_revoke_during_setup(setup, hub_entry):
    entry, cleanup = hub_entry
    setup.hass.config_entries.async_entries = Mock(side_effect=PermissionError)
    assert asyncio.run(hub.async_setup_entry(setup.hass, entry))
    adapter = entry.runtime_data.sharing[MAC]
    assert MAC in entry.runtime_data.coordinators
    caps = Capabilities.for_target(setup.record, MAC, [], setup.profile,
                                   ble_authenticated=True, ble_available=True)
    local = NS(available=caps.allows('ble', 'read'))
    assert local.available and not adapter.available
    assert not listeners(setup.hass)
    assert asyncio.run(hub.async_unload_entry(setup.hass, entry))
    while cleanup:
        cleanup.pop()()


def test_unload_detaches_listener(setup, hub_entry):
    entry, cleanup = hub_entry
    hass = setup.hass
    for _ in range(2):
        assert asyncio.run(hub.async_setup_entry(hass, entry))
        assert not entry.runtime_data.sharing[MAC].available
        entry.runtime_data.sharing[MAC].subscribe(pytest.fail)
        assert len(listeners(hass)) == 1
        assert asyncio.run(hub.async_unload_entry(hass, entry))
        while cleanup:
            cleanup.pop()()
        assert not listeners(hass)


def test_wrong_device_ignored(setup):
    reports = []
    remove = setup.adapter.subscribe(reports.append)
    update, = listeners(setup.hass)
    update(['motor'], {'motor': 1000})
    assert listeners(setup.hass) == [update]
    setup.device.uuid = 'v'*16
    update(['motor'], {'motor': 2000})
    assert not listeners(setup.hass)
    assert not setup.adapter.available and reports == []
    remove()


def test_stale_callback_cannot_detach_replacement(setup):
    old = setup.adapter.subscribe(pytest.fail)
    stale, = listeners(setup.hass)
    remove = setup.adapter.subscribe(pytest.fail)
    setup.entry.state = 'not_loaded'
    stale(None, None)
    old()
    current, = listeners(setup.hass)
    current(None, None)
    assert not listeners(setup.hass)
    remove()


def test_cloud_read_only(setup):
    api = setup.api
    remove = setup.adapter.subscribe(pytest.fail)
    assert not setup.adapter.available
    for action in ('lock', 'unlock'):
        assert asyncio.run(setup.adapter.async_control(action)) is False
    api.device_map.clear()
    assert asyncio.run(setup.adapter.async_control('lock')) is False
    assert not listeners(setup.hass)
    assert api.command_count == 0
    remove()
