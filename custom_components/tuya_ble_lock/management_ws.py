"""Home Assistant authenticated admin commands for the lock panel."""

from contextlib import suppress
from time import time

import voluptuous as vol
from homeassistant.auth import EVENT_USER_REMOVED, EVENT_USER_UPDATED
from homeassistant.components import websocket_api as ws
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import callback

from .const import DOMAIN


def _current(hass, connection, msg, expected=None):
    # HA resolves a token through its current owner in the auth store. The
    # socket's cached User can still look active after removal or revocation.
    token = hass.auth.async_get_refresh_token(connection.refresh_token_id)
    if (not token or token.user is not connection.user or not token.user.is_active
            or not token.user.is_admin or (token.expire_at is not None and token.expire_at <= time())):
        raise PermissionError
    entry = hass.config_entries.async_get_entry(msg['entry_id'])
    if (not entry or entry.domain != DOMAIN or entry.state != ConfigEntryState.LOADED
            or entry.version < 2):
        raise ValueError
    manager = getattr(entry.runtime_data, 'management', None)
    if (not manager or manager.closed or manager.entry is not entry
            or (expected is not None and manager is not expected)):
        raise ValueError
    return manager


def _subscribe(hass, connection, msg, manager):
    key = msg['id']

    def retire():
        if connection.subscriptions.get(key) is not unsubscribe:
            return
        del connection.subscriptions[key]
        unsubscribe()
        # The socket can outlive its authority or hub. No snapshot or reason
        # may be disclosed here, and a closing socket must not block unload.
        with suppress(Exception):
            connection.send_event(key, {'invalidated': True})

    @callback
    def update():
        if connection.subscriptions.get(key) is not unsubscribe:
            return
        try:
            _current(hass, connection, msg, manager)
            connection.send_event(key, manager.snapshot())
        except Exception:
            retire()

    @callback
    def user_changed(event):
        if event.data.get('user_id') != connection.user.id:
            return
        if event.event_type == EVENT_USER_REMOVED or not connection.user.is_active or not connection.user.is_admin:
            retire()

    listeners = [manager.subscribe(update, retire),
                 hass.bus.async_listen(EVENT_USER_UPDATED, user_changed),
                 hass.bus.async_listen(EVENT_USER_REMOVED, user_changed)]

    def unsubscribe():
        while listeners:
            listeners.pop()()

    connection.subscriptions[key] = unsubscribe
    connection.send_result(key)
    update()


@ws.async_response
async def _handle(hass, connection, msg):
    key = msg['id']
    pending = object()
    try:
        manager = _current(hass, connection, msg)

        def authorize():
            if pending not in connection.subscriptions:
                raise PermissionError
            _current(hass, connection, msg, manager)

        operation = msg['type'].split('/')[-1]
        if operation == 'subscribe':
            _subscribe(hass, connection, msg, manager)
            return
        # HA drops all subscriptions on disconnect. The command task itself
        # can outlive that connection while waiting for the directory lock.
        connection.subscriptions[pending] = lambda: None
        if operation == 'edit':
            await manager.async_edit(msg['revision'], msg['change'], authorize)
        elif operation == 'refresh':
            coordinator = manager.resolve(msg['target'])
            await coordinator.async_request_refresh()
            manager.resolve(msg['target'])
        authorize()
        connection.send_result(key, manager.snapshot())
    except PermissionError:
        connection.send_error(key, 'unauthorized', 'Active administrator required')
    except Exception:
        connection.send_error(key, 'invalid_request', 'Request unavailable or stale')
    finally:
        connection.subscriptions.pop(pending, None)


@callback
def register(hass):
    data = hass.data.setdefault(DOMAIN, {})
    if data.get('management_registered'):
        return
    for op, fields in (
        ('snapshot', {}), ('subscribe', {}), ('refresh', {'target': str}),
        ('edit', {'revision': int, 'change': dict}),
    ):
        command = f'{DOMAIN}/{op}'
        schema = ws.messages.BASE_COMMAND_MESSAGE_SCHEMA.extend({
            vol.Required('type'): command, vol.Required('entry_id'): str,
            **{vol.Required(k): v for k, v in fields.items()},
        })
        ws.async_register_command(hass, command, _handle, schema)
    data['management_registered'] = True
