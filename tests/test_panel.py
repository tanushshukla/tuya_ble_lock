"""Exercise the real HA panel registry, static route and socket without a server."""

from unittest.mock import Mock

import pytest
from homeassistant.components import frontend, websocket_api
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import EVENT_PANELS_UPDATED
from homeassistant.core import callback
from homeassistant.components.http import HomeAssistantHTTP
from homeassistant.components.http.cors import setup_cors
from homeassistant.util.ssl import SSLProfile
from test_management import Connection, connection, offline, request
from test_upgrade import installation

from custom_components.tuya_ble_lock.panel import PATH


@pytest.mark.parametrize('persisted', [True, False])
@offline
async def test_visibility_override(tmp_path, persisted):
    async with installation(tmp_path) as (hass, entry, *_):
        hass.http = HomeAssistantHTTP(hass, None, None, None, None, 0, [], SSLProfile.MODERN_V6)
        setup_cors(hass.http.app, [])
        overrides = hass.data[frontend.DATA_PANELS_CONFIG] = {
            PATH: {'title': 'Custom'}, 'other': {'require_admin': False}}
        hass.data[frontend.DATA_PANELS_STORE] = Mock()
        hass.data.setdefault(frontend.DATA_PANELS, {})
        websocket_api.async_register_command(hass, frontend.websocket_get_panels)
        websocket_api.async_register_command(hass, frontend.websocket_update_panel)
        admin = await connection(hass)
        user = await hass.auth.async_create_system_user('Guest')
        guest = Connection(hass, user, await hass.auth.async_create_refresh_token(user))
        if persisted:
            overrides[PATH]['require_admin'] = False
        assert await hass.config_entries.async_reload(entry.entry_id)
        if not persisted:
            assert PATH in hass.data[frontend.DATA_PANELS]
            admin.async_handle(dict(id=1, type='frontend/update_panel', url_path=PATH, require_admin=False))
            assert admin.sent[-1]['success']
        guest.async_handle(dict(id=1, type='get_panels'))
        assert PATH not in guest.sent[-1]['result']
        assert PATH not in hass.data[frontend.DATA_PANELS]
        assert overrides == {PATH: {'title': 'Custom', 'require_admin': False},
                             'other': {'require_admin': False}}
        guest.async_handle_close()
        admin.async_handle_close()


@offline
async def test_publish_only_when_ready(tmp_path):
    async with installation(tmp_path) as (hass, entry, *_):
        hass.http = HomeAssistantHTTP(hass, None, None, None, None, 0, [], SSLProfile.MODERN_V6)
        setup_cors(hass.http.app, [])
        hass.data[frontend.DATA_PANELS_CONFIG] = {}
        admin = await connection(hass)
        states = []

        @callback
        def open_immediately(event):
            if PATH in hass.data[frontend.DATA_PANELS]:
                states.append(entry.state)
                request(hass, entry, admin, 'subscribe')

        remove = hass.bus.async_listen(EVENT_PANELS_UPDATED, open_immediately)
        assert await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()
        remove()
        assert states == [ConfigEntryState.LOADED]
        assert admin.sent[-1]['event']['revision'] == 0
        admin.async_handle_close()


@offline
async def test_panel_lifecycle(tmp_path):
    async with installation(tmp_path) as (hass, entry, _, writes):
        hass.http = HomeAssistantHTTP(hass, None, None, None, None, 0, [], SSLProfile.MODERN_V6)
        setup_cors(hass.http.app, [])
        hass.data[frontend.DATA_PANELS_CONFIG] = {}
        websocket_api.async_register_command(hass, frontend.websocket_get_panels)
        admin = await connection(hass)
        user = await hass.auth.async_create_system_user('Guest')
        guest = Connection(hass, user, await hass.auth.async_create_refresh_token(user))
        assert await hass.config_entries.async_reload(entry.entry_id)
        panels = hass.data[frontend.DATA_PANELS]
        assert PATH == 'tuya-ble-lock-manager'
        assert panels[PATH].require_admin is True
        for conn in (guest, admin):
            conn.async_handle({'id': 1, 'type': 'get_panels'})
            assert (PATH in conn.sent[-1]['result']) is (conn is admin)
        config = admin.sent[-1]['result'][PATH]['config']
        assert config['entry_ids'] == [entry.entry_id]
        assert config['_panel_custom']['name'] == PATH
        module = config['_panel_custom']['module_url']
        assert module.startswith('/') and module.endswith('/manager.mjs')
        for op in ('snapshot', 'subscribe', 'edit'):
            request(hass, entry, guest, op, **(dict(revision=0, change=dict(op='create', name='Guest'))
                                               if op == 'edit' else {}))
            await hass.async_block_till_done(wait_background_tasks=True)
            assert guest.sent[-1]['error']['code'] == 'unauthorized'
        request(hass, entry, admin, 'subscribe')
        assert not admin.sent[-1]['event']['locks'][0]['available']
        request(hass, entry, admin, 'edit', revision=0, change=dict(op='create', name='<Alex>'))
        await hass.async_block_till_done(wait_background_tasks=True)
        assert admin.sent[-1]['result']['members'][0]['name'] == '<Alex>'
        assert await hass.config_entries.async_reload(entry.entry_id)
        assert set(admin.subscriptions) == {'auth'}
        assert list(panels) == [PATH]
        assert sum(r.canonical == module for r in hass.http.app.router.resources()) == 1
        request(hass, entry, admin, 'subscribe')
        assert admin.sent[-1]['event']['revision'] == 1
        admin.async_handle_close()
        guest.async_handle_close()
        assert not entry.runtime_data.management._subscriptions and not writes
    assert PATH not in panels
