"""Lock settings through Home Assistant services against the simulated lock."""

import asyncio
import struct

import pytest
from homeassistant.components.tuya.const import TUYA_HA_SIGNAL_UPDATE_ENTITY
from homeassistant.const import EntityCategory
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import area_registry as ar, device_registry as dr, entity_registry as er
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.target import TargetSelection, async_extract_referenced_entity_ids

from custom_components.tuya_ble_lock import DOMAIN
from custom_components.tuya_ble_lock.device_profiles import _load_profile_sync
from custom_components.tuya_ble_lock.settings import load_settings
from test_control import Lock, home, offline  # noqa: F401

PRODUCTS = {'B208APRO': '0w6ulw3t', 'H01': 'wzgi63aj'}
KINDS = {33: 1, 36: 2, 31: 4, 28: 4}


class SettingsLock(Lock):
    """Stores settings and reports the stored value, like a real data point write."""

    def __init__(self, mac):
        super().__init__(mac)
        self.stored, self.echo, self.frozen = {}, True, False

    async def write_gatt_char(self, uuid, fragment, response):
        before = len(self.commands)
        try:
            await super().write_gatt_char(uuid, fragment, response)
        except AssertionError:
            if len(self.commands) == before or self.commands[-1][0] not in KINDS:
                raise
            dp, value = self.commands[-1]
            if not self.frozen:
                self.stored[dp] = value
            if self.echo:
                self.report(dp, KINDS[dp], self.stored.get(dp, b'\x01'))


@pytest.fixture(autouse=True)
def settings_lock(monkeypatch):
    monkeypatch.setattr('test_control.Lock', SettingsLock)


def entity(h, domain, key):
    return er.async_get(h.hass).async_get_entity_id(domain, DOMAIN, f'{h.mac}_{key}')


async def use(h, domain, service, key, **data):
    await h.hass.services.async_call(domain, service, {'entity_id': entity(h, domain, key), **data}, blocking=True)
    return h.hass.states.get(entity(h, domain, key)).state


@pytest.mark.parametrize('product', PRODUCTS.values(), ids=PRODUCTS)
def test_services_change_settings(tmp_path, product):
    async def run():
        async with home(tmp_path, product=product) as h:
            assert await use(h, 'switch', 'turn_on', 'passage_mode') == 'on'
            assert await use(h, 'switch', 'turn_off', 'passage_mode') == 'off'
            assert float(await use(h, 'number', 'set_value', 'auto_lock_time', value=12)) == 12
            assert await use(h, 'select', 'select_option', 'volume', option='high') == 'high'
            # Only the setting is written: no Lock or Unlock command accompanies it.
            assert h.lock.commands == [(33, b'\0'), (33, b'\x01'), (36, struct.pack('>I', 12)), (31, b'\x03')]
            assert h.state() == 'unknown'
    asyncio.run(run())


def test_products_offer_only_their_own_settings(tmp_path):
    b208, h01 = (load_settings(_load_profile_sync(p)) for p in PRODUCTS.values())
    assert set(b208) == {'passage_mode', 'auto_lock_time', 'volume', 'language', 'unlock_mode'}
    assert set(h01) == {'passage_mode', 'auto_lock_time', 'volume'}
    assert (b208['auto_lock_time'].minimum, b208['auto_lock_time'].maximum) == (5, 20)
    assert (h01['auto_lock_time'].minimum, h01['auto_lock_time'].maximum) == (1, 1800)
    assert load_settings(_load_profile_sync('wwbdbt3h')) == {}


@pytest.mark.parametrize('key, value', [
    ('volume', 'loud'), ('auto_lock_time', 4), ('auto_lock_time', 21),
    ('auto_lock_time', True), ('passage_mode', 1), ('unlock_mode', 'combination')])
def test_unsafe_or_unknown_values_are_never_encoded(key, value):
    with pytest.raises(ValueError):
        load_settings(_load_profile_sync('0w6ulw3t'))[key].encode(value)


def test_malformed_reports_are_ignored():
    settings = load_settings(_load_profile_sync('0w6ulw3t'))
    for key, raw in (('passage_mode', b''), ('passage_mode', b'\x02'), ('volume', b'\x04'),
                     ('auto_lock_time', b'\0'), ('auto_lock_time', struct.pack('>I', 3600))):
        assert settings[key].decode(raw) is None
    assert settings['volume'].decode(b'\0') == 'mute'
    assert settings['passage_mode'].decode(b'\0') is True


@pytest.mark.parametrize('case, message', [
    ('ack_only', 'did not confirm'), ('kept_old_value', 'kept its old setting'), ('refused', 'did not accept')])
def test_unconfirmed_change_is_not_shown_or_repeated(tmp_path, case, message):
    async def run():
        async with home(tmp_path) as h:
            h.lock.echo = case != 'ack_only'
            h.lock.frozen = case == 'kept_old_value'
            if case == 'refused':
                h.lock.ack = bytes(5) + b'\x01'
            with pytest.raises(HomeAssistantError, match=message):
                await use(h, 'switch', 'turn_on', 'passage_mode')
            assert h.hass.states.get(entity(h, 'switch', 'passage_mode')).state != 'on'
            assert h.lock.commands == [(33, b'\0')]
            assert not h.c._op_lock.locked()
    asyncio.run(run())


def test_motor_report_does_not_confirm_a_setting(tmp_path):
    async def run():
        async with home(tmp_path) as h:
            h.lock.echo = False
            write = h.lock.write_gatt_char

            async def moving(*args, **kwargs):
                await write(*args, **kwargs)
                if h.lock.commands:
                    h.lock.report(47, 1, b'\x01')
            h.lock.write_gatt_char = moving
            with pytest.raises(HomeAssistantError, match='did not confirm'):
                await use(h, 'switch', 'turn_on', 'passage_mode')
    asyncio.run(run())


@pytest.mark.parametrize('product', PRODUCTS.values(), ids=PRODUCTS)
def test_every_volume_can_be_chosen_including_mute(tmp_path, product):
    async def run():
        async with home(tmp_path, product=product) as h:
            levels = ['mute', 'low', 'normal', 'high']
            assert h.hass.states.get(entity(h, 'select', 'volume')).attributes['options'] == levels
            for level in ('mute', 'low', 'mute'):
                assert await use(h, 'select', 'select_option', 'volume', option=level) == level
            assert h.lock.commands == [(31, b'\0'), (31, b'\x01'), (31, b'\0')]
            with pytest.raises(ServiceValidationError):
                await use(h, 'select', 'select_option', 'volume', option='loud')
    asyncio.run(run())


def test_unconfirmed_mute_is_not_shown(tmp_path):
    async def run():
        async with home(tmp_path) as h:
            h.lock.echo = False
            with pytest.raises(HomeAssistantError, match='did not confirm'):
                await use(h, 'select', 'select_option', 'volume', option='mute')
            assert h.hass.states.get(entity(h, 'select', 'volume')).state != 'mute'
            assert h.lock.commands == [(31, b'\0')]
    asyncio.run(run())


def test_change_made_in_smart_life_is_followed(tmp_path):
    async def run():
        async with home(tmp_path) as h:
            entry = next(e for e in h.hass.config_entries.async_entries('tuya')
                         if e.entry_id == h.c._entry.data['ble_bindings'][h.mac]['entry_id'])
            device = entry.runtime_data.manager.device_map[h.c.device_id]
            device.status = {'automatic_lock': False, 'beep_volume': 'low', 'auto_lock_time': 5}
            signal = f"{TUYA_HA_SIGNAL_UPDATE_ENTITY}_{h.c.device_id}"
            passage = entity(h, 'switch', 'passage_mode')

            async_dispatcher_send(h.hass, signal, ['beep_volume'], None)
            await h.hass.async_block_till_done()
            assert h.hass.states.get(passage).state == 'unknown'  # Only the changed property is news.
            async_dispatcher_send(h.hass, signal, ['automatic_lock'], None)
            await h.hass.async_block_till_done()
            assert h.hass.states.get(passage).state == 'on'
            assert h.hass.states.get(passage).attributes['source'] == 'smart_life'

            assert await use(h, 'switch', 'turn_off', 'passage_mode') == 'off'
            async_dispatcher_send(h.hass, signal, None, None)
            await h.hass.async_block_till_done()
            assert h.hass.states.get(passage).state == 'off'  # The stale cache cannot win.
            assert h.hass.states.get(passage).attributes['source'] == 'lock'

            device.uuid = 'x' * 16  # The account no longer matches this registration.
            async_dispatcher_send(h.hass, signal, ['automatic_lock'], None)
            await h.hass.async_block_till_done()
            assert h.hass.states.get(passage).state == 'off'
    asyncio.run(run())


def test_reload_restores_the_confirmed_value_not_tuyas_old_one(tmp_path):
    async def run():
        async with home(tmp_path) as h:
            assert await use(h, 'switch', 'turn_on', 'passage_mode') == 'on'
            passage = entity(h, 'switch', 'passage_mode')
            entry = h.c._entry
            account = entry.data['ble_bindings'][h.mac]['entry_id']
            tuya = next(e for e in h.hass.config_entries.async_entries('tuya') if e.entry_id == account)
            device = tuya.runtime_data.manager.device_map[h.c.device_id]
            device.status = {'automatic_lock': True, 'beep_volume': 'mute'}
            assert await h.hass.config_entries.async_reload(entry.entry_id)
            await h.hass.async_block_till_done()
            state = h.hass.states.get(passage)
            assert (state.state, state.attributes['source']) == ('on', 'restored')
            volume = h.hass.states.get(entity(h, 'select', 'volume'))
            assert (volume.state, volume.attributes['source']) == ('mute', 'smart_life')
    asyncio.run(run())


def test_removing_the_keys_removes_the_controls(tmp_path):
    async def run():
        async with home(tmp_path) as h:
            entry, passage = h.c._entry, entity(h, 'switch', 'passage_mode')
            h.hass.config_entries.async_update_entry(
                entry, data={k: v for k, v in entry.data.items() if k != 'ble_bindings'})
            assert await h.hass.config_entries.async_reload(entry.entry_id)
            await h.hass.async_block_till_done()
            assert h.hass.states.get(passage).state == 'unavailable'
            assert h.lock.commands == []
    asyncio.run(run())


def test_turning_on_an_area_never_opens_a_door(tmp_path):
    async def run():
        async with home(tmp_path) as h:
            registry, passage = er.async_get(h.hass), entity(h, 'switch', 'passage_mode')
            assert registry.async_get(passage).entity_category is EntityCategory.CONFIG
            area = ar.async_get(h.hass).async_create('Office')
            dr.async_get(h.hass).async_update_device(registry.async_get(passage).device_id, area_id=area.id)
            selected = async_extract_referenced_entity_ids(h.hass, TargetSelection({'area_id': area.id}))
            assert passage not in selected.referenced | selected.indirectly_referenced
            assert selected.indirectly_referenced  # The lock itself is still found.
    asyncio.run(run())
