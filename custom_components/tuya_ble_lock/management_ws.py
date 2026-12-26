"""Home Assistant authenticated admin commands for the lock panel."""

from contextlib import suppress
from time import time

import voluptuous as vol
from homeassistant.auth import EVENT_USER_REMOVED, EVENT_USER_UPDATED
from homeassistant.auth.permissions.const import POLICY_CONTROL
from homeassistant.components import websocket_api as ws
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er

from .confirmation import Confirmations
from .const import DOMAIN
from .credentials import CredentialChanges


def _permitted_entity(hass, connection, manager, coordinator):
    registry = er.async_get(hass)
    entity_id = registry.async_get_entity_id('lock', DOMAIN, f'{coordinator.mac}_lock')
    entity = registry.async_get(entity_id) if entity_id else None
    if (entity and not entity.disabled and entity.config_entry_id == manager.entry.entry_id
            and hass.states.get(entity_id) is not None
            and connection.user.permissions.check_entity(entity_id, POLICY_CONTROL) is True):
        return entity_id
    return None


def _scope(hass, connection, manager, coordinator):
    registration = manager.data.device_store.registration(coordinator.mac)
    entity = _permitted_entity(hass, connection, manager, coordinator)
    if not registration or not entity:
        return None
    return connection.refresh_token_id, registration, entity


def _snapshot(hass, connection, manager):
    data = manager.snapshot()
    for lock in data['locks']:
        coordinator = manager.resolve(lock['target'])
        monitor = manager.data.cloud_monitors.get(coordinator.mac)
        marker = monitor.availability_generation if monitor else None
        lock['can_check_availability'] = bool(marker)
        lock['monitor_generation'] = marker
        dispatcher = coordinator.dispatcher
        if data['editable'] and _scope(hass, connection, manager, coordinator):
            for action in ('lock', 'unlock'):
                if dispatcher.eligible(action):
                    lock['actions'][action] = dict(supported=True, reason=None)
    return data


async def _control(hass, connection, manager, msg, authorize):
    target, action, revision = msg['target'], msg['action'], msg['revision']
    assignment_id = msg.get('assignment_id')
    args = (connection.user.id, target, action, revision, assignment_id)
    pending = None
    if 'token' in msg:
        pending = manager.confirmations.pop(connection, None)
        connection.subscriptions.pop(manager, None)
        if not pending or (assignment_id is None and not pending[0].consume(msg['token'], *args)):
            raise ValueError
    coordinator = manager.resolve(target)
    dispatcher = coordinator.dispatcher

    def current():
        authorize()
        if (manager.resolve(target) is not coordinator or not manager.directory.editable
                or manager.directory.snapshot()['revision'] != revision):
            raise ValueError
        scope = _scope(hass, connection, manager, coordinator)
        if not scope:
            raise PermissionError
        return scope

    def credential_scope(binding):
        """Fingerprint and PIN changes also need a vendor grant, which nothing supplies yet."""
        scope = current()
        if not binding or not binding.get('account_stamp') or binding.get('registration') != scope[1]:
            raise PermissionError
        return *scope, binding['account_stamp']

    changes = None
    if assignment_id is not None:
        changes = CredentialChanges(coordinator, manager.directory, revision, credential_scope,
                                    connection.user.id, pending)
    if 'token' not in msg:
        if changes:
            scope = changes.resolve(target, assignment_id, action)
        else:
            scope = current()
            if not dispatcher.eligible(action):
                raise ValueError
        session = Confirmations()
        token = session.issue(*args)
        manager.confirmations[connection] = session, scope
        connection.subscriptions[manager] = lambda: manager.confirmations.pop(connection, None)
        return {'token': token}
    if changes:
        outcome = await changes.async_change(target, assignment_id, action, msg['token'])
    else:
        scope = current()
        if scope != pending[1]:
            raise ValueError
        outcome = await dispatcher.async_request(action, authorize=lambda: current() == scope)
    authorize()
    return dict(_snapshot(hass, connection, manager), outcome=outcome,
                reason=None if changes else dispatcher.reason)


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
            connection.send_event(key, _snapshot(hass, connection, manager))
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
    started = False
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
        started = True
        if operation == 'availability':
            target = msg['target']
            coordinator = manager.resolve(target)
            monitor = manager.data.cloud_monitors[coordinator.mac]
            if msg['monitor_generation'] != monitor.availability_generation:
                raise ValueError

            def current():
                authorize()
                if manager.resolve(target) is not coordinator:
                    raise ValueError

            result = await monitor.async_availability(current)
            current()
            connection.send_result(key, result)
            return
        if operation in ('confirm', 'command', 'credential_confirm', 'credential_change'):
            result = await _control(hass, connection, manager, msg, authorize)
            connection.send_result(key, result)
            return
        if operation == 'edit':
            await manager.async_edit(msg['revision'], msg['change'], authorize)
        elif operation == 'refresh':
            coordinator = manager.resolve(msg['target'])
            await coordinator.async_request_refresh()
            manager.resolve(msg['target'])
        authorize()
        connection.send_result(key, _snapshot(hass, connection, manager))
    except PermissionError:
        if not started or pending in connection.subscriptions:
            connection.send_error(key, 'unauthorized', 'Active administrator and permission required')
    except Exception:
        if not started or pending in connection.subscriptions:
            connection.send_error(key, 'invalid_request', 'Request unavailable or stale')
    finally:
        connection.subscriptions.pop(pending, None)


def _private_schema(schema):
    def validate(msg):
        try:
            return schema(msg)
        except vol.Invalid:
            # HA humanizes schema errors with the rejected value in replies and logs.
            raise HomeAssistantError('Invalid management request') from None

    return vol.Schema(validate)


@callback
def register(hass):
    data = hass.data.setdefault(DOMAIN, {})
    if data.get('management_registered'):
        return
    control = {'target': str, 'action': vol.In(('lock', 'unlock')), 'revision': vol.All(int, vol.Range(min=0))}
    credential = {**control, 'assignment_id': str,
                  'action': vol.In(('enroll_fingerprint', 'remove_fingerprint', 'enroll_pin', 'remove_pin'))}
    for op, fields in (
        ('credential_confirm', credential), ('credential_change', {**credential, 'token': str}),
        ('confirm', control), ('command', {**control, 'token': str}),
        ('snapshot', {}), ('subscribe', {}), ('refresh', {'target': str}),
        ('availability', {'target': str, 'monitor_generation': str}),
        ('edit', {'revision': int, 'change': dict}),
    ):
        command = f'{DOMAIN}/{op}'
        schema = ws.messages.BASE_COMMAND_MESSAGE_SCHEMA.extend({
            vol.Required('type'): command, vol.Required('entry_id'): str,
            **{vol.Required(k): v for k, v in fields.items()},
        })
        ws.async_register_command(hass, command, _handle, _private_schema(schema))
    data['management_registered'] = True
