"""One private sidebar for the loaded hubs; only the script is public."""

import asyncio
from pathlib import Path
from uuid import uuid4

from homeassistant.components import frontend, panel_custom
from homeassistant.components.http import StaticPathConfig

from .const import DOMAIN

PATH = 'tuya-ble-lock-manager'
_MODULE = f'/{DOMAIN}/manager.mjs'
_STATE = f'{DOMAIN}.panel'


async def _publish(hass, state):
    panels = hass.data.get(frontend.DATA_PANELS, {})
    if PATH in panels:
        if panels[PATH] is not state.get('owned'):
            return  # Preserve a pre-existing dashboard at this path.
        frontend.async_remove_panel(hass, PATH)
    state.pop('owned', None)
    if state['entries']:
        await panel_custom.async_register_panel(
            hass, frontend_url_path=PATH, webcomponent_name=PATH,
            sidebar_title='Lock manager', sidebar_icon='mdi:lock-outline',
            module_url=_MODULE, require_admin=True,
            config={'entry_ids': sorted(state['entries']), 'generation': uuid4().hex},
        )
        state['owned'] = hass.data[frontend.DATA_PANELS][PATH]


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
        if entry.entry_id not in state['entries']:
            state['entries'].add(entry.entry_id)
            await _publish(hass, state)


async def async_remove_panel(hass, entry) -> None:
    if not (state := hass.data.get(_STATE)):
        return
    async with state['lock']:
        if entry.entry_id in state['entries']:
            state['entries'].remove(entry.entry_id)
            await _publish(hass, state)
