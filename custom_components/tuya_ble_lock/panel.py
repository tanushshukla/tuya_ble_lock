"""One private sidebar for the loaded hubs; only the script is public."""

import asyncio
from pathlib import Path
from uuid import uuid4

from homeassistant.components import frontend, panel_custom
from homeassistant.components.http import StaticPathConfig
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import EVENT_PANELS_UPDATED
from homeassistant.core import callback

from .const import DOMAIN

PATH = 'tuya-ble-lock-manager'
_MODULE = f'/{DOMAIN}/manager.mjs'
_STATE = f'{DOMAIN}.panel'


def _private(hass):
    # get_panels gives this persisted override priority over the registered flag.
    configs = hass.data.get(frontend.DATA_PANELS_CONFIG)
    return configs is not None and configs.get(PATH, {}).get('require_admin', True) is True


def _withdraw(hass, state):
    if stop := state.pop('stop', None):
        stop()
    owned = state.pop('owned', None)
    if owned is not None and hass.data[frontend.DATA_PANELS].get(PATH) is owned:
        frontend.async_remove_panel(hass, PATH)


async def _publish(hass, state):
    _withdraw(hass, state)
    if not state['entries'] or not _private(hass) or frontend.async_panel_exists(hass, PATH):
        return
    await panel_custom.async_register_panel(
        hass, frontend_url_path=PATH, webcomponent_name=PATH,
        sidebar_title='Lock manager', sidebar_icon='mdi:lock-outline',
        module_url=_MODULE, require_admin=True,
        config={'entry_ids': sorted(state['entries']), 'generation': uuid4().hex},
    )
    state['owned'] = hass.data[frontend.DATA_PANELS][PATH]

    @callback
    def check_visibility(event):
        if not _private(hass):
            _withdraw(hass, state)

    state['stop'] = hass.bus.async_listen(EVENT_PANELS_UPDATED, check_visibility)


async def _activate(hass, state, entry, runtime):
    async with state['lock']:
        if (entry.state is ConfigEntryState.LOADED and entry.runtime_data is runtime
                and entry.entry_id not in state['entries']):
            state['entries'].add(entry.entry_id)
            await _publish(hass, state)


async def async_register_panel(hass, entry) -> None:
    if getattr(hass, 'http', None) is None:
        return
    state = hass.data.setdefault(_STATE, {'lock': asyncio.Lock(), 'entries': set()})
    async with state['lock']:
        if not state.get('static'):
            script = Path(__file__).parent / 'frontend' / 'manager.mjs'
            await hass.http.async_register_static_paths([
                StaticPathConfig(_MODULE, str(script), cache_headers=False),
            ])
            state['static'] = True
    runtime = entry.runtime_data
    if entry.state is ConfigEntryState.LOADED:
        await _activate(hass, state, entry, runtime)
        return

    @callback
    def ready():
        if entry.state is ConfigEntryState.LOADED:
            hass.async_create_task(_activate(hass, state, entry, runtime))

    entry.async_on_unload(entry.async_on_state_change(ready))


async def async_remove_panel(hass, entry) -> None:
    if not (state := hass.data.get(_STATE)):
        return
    async with state['lock']:
        if entry.entry_id in state['entries']:
            state['entries'].remove(entry.entry_id)
            await _publish(hass, state)
