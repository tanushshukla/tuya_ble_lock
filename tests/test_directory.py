"""Offline tests for the hub's local household directory."""

import asyncio
import json
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.helpers.storage import Store

from custom_components.tuya_ble_lock.directory import Directory
from test_upgrade import installation

CREATE = {'op': 'create', 'name': 'Fixture'}


async def loaded():
    store = AsyncMock()
    store.async_load.return_value = None
    directory = Directory(store)
    await directory.async_load()
    return directory, store


def test_directory_roundtrip(tmp_path):
    async def run():
        async with installation(tmp_path) as (hass, entry, _, _):
            directory = entry.runtime_data.directory
            created = await directory.async_apply(0, CREATE)
            member_id = created['members'][0]['member_id']
            target = directory.register()
            saved = await directory.async_apply(1, dict(op='assign', member_id=member_id, target=target))
            assert saved['assignments'][0]['target'] == target
            assert (tmp_path / '.storage' / f'tuya_ble_lock.directory.{entry.entry_id}').is_file()
            assert await hass.config_entries.async_reload(entry.entry_id)
            restored = entry.runtime_data.directory
            assert restored.snapshot() == saved
            assert restored.register() != target
            assert not restored.is_registered(target)
    asyncio.run(run())


def test_duplicate_names():
    async def run():
        directory, _ = await loaded()
        first_id = (await directory.async_apply(0, CREATE))['members'][0]['member_id']
        second_id = (await directory.async_apply(1, CREATE))['members'][1]['member_id']
        assert first_id != second_id
        result = await directory.async_apply(2, dict(op='rename', member_id=first_id, name=' Other '))
        assert [row['name'] for row in result['members']] == ['Other', 'Fixture']
        result['members'].clear()
        assert len(directory.snapshot()['members']) == 2
    asyncio.run(run())


def test_atomic_edits():
    async def run():
        directory, store = await loaded()
        before = directory.snapshot()
        for change in [dict(CREATE, pin=''), dict(CREATE, name=' '), {'op': 'unknown'}]:
            with pytest.raises(ValueError):
                await directory.async_apply(0, change)
        store.async_save.side_effect = OSError
        with pytest.raises(OSError):
            await directory.async_apply(0, CREATE)
        assert directory.snapshot() == before
        assert not directory.editable
        await directory.async_load()
        assert directory.editable

        async def save(data):
            await asyncio.sleep(0)

        store.async_save.side_effect = save
        results = await asyncio.gather(directory.async_apply(0, CREATE),
                                       directory.async_apply(0, CREATE), return_exceptions=True)
        assert sum(isinstance(result, ValueError) for result in results) == 1
        assert directory.snapshot()['revision'] == 1
        with pytest.raises(ValueError):
            await directory.async_apply(0, CREATE)
    asyncio.run(run())


@pytest.mark.parametrize('field', ['version', 'minor_version'])
@pytest.mark.parametrize('value', [True, 1.0, None])
def test_invalid_envelope_version(tmp_path, field, value):
    async def run():
        async with installation(tmp_path) as (_, entry, _, _):
            directory = entry.runtime_data.directory
            await directory.async_apply(0, CREATE)
            path = tmp_path / '.storage' / f'tuya_ble_lock.directory.{entry.entry_id}'
            envelope = json.loads(path.read_bytes())
            if value is None:
                del envelope[field]
            else:
                envelope[field] = value
            malformed = json.dumps(envelope)
            path.write_text(malformed)
            await directory.async_load()
            assert not directory.editable
            assert path.read_text() == malformed
    asyncio.run(run())


@pytest.mark.parametrize('fail_write', [False, True])
def test_repeated_cancellation_blocks_reload_until_write_settles(tmp_path, fail_write):
    async def run():
        async with installation(tmp_path) as (_, entry, _, _):
            directory = entry.runtime_data.directory
            store = directory._store
            save = store._store.async_save
            started = asyncio.Event()
            release = asyncio.Event()
            order = []

            async def delayed_write(data):
                started.set()
                await release.wait()
                try:
                    if fail_write:
                        raise OSError('write failed')
                    await save(data)
                finally:
                    order.append('write')

            load = store.async_load

            async def observe_load():
                order.append('reload')
                return await load()

            with (patch.object(store._store, 'async_save', delayed_write),
                  patch.object(store, 'async_load', observe_load)):
                edit = asyncio.create_task(directory.async_apply(0, CREATE))
                await asyncio.wait_for(started.wait(), timeout=5)
                reload_task = asyncio.create_task(directory.async_load())
                edit.cancel('first')
                await asyncio.sleep(0)  # Enter cancellation cleanup.
                edit.cancel('second')
                await asyncio.sleep(0)  # Deliver cancellation while the write is blocked.
                release.set()
                with pytest.raises(asyncio.CancelledError) as cancelled:
                    await edit
                await reload_task
            assert order == ['write', 'reload']
            assert cancelled.value.args == ('first',)
            assert directory.snapshot()['revision'] == (0 if fail_write else 1)
    asyncio.run(run())


@pytest.mark.parametrize('cancel', [False, True])
def test_uncertain_save_requires_reload(tmp_path, cancel):
    async def run():
        async with installation(tmp_path) as (_, entry, _, _):
            directory = entry.runtime_data.directory
            before = directory.snapshot()
            path = tmp_path / '.storage' / f'tuya_ble_lock.directory.{entry.entry_id}'
            store = directory._store
            save = store._store.async_save
            written = asyncio.Event()
            finish = asyncio.Event()

            async def pause_after_write(data):
                await save(data)
                written.set()
                await finish.wait()

            if cancel:
                with patch.object(store._store, 'async_save', pause_after_write):
                    edit = asyncio.create_task(directory.async_apply(0, CREATE))
                    await asyncio.wait_for(written.wait(), timeout=5)
                    edit.cancel()
                    await asyncio.sleep(0)
                    finish.set()
                    with pytest.raises(asyncio.CancelledError):
                        await edit
            else:
                with patch.object(store, '_read_disk', side_effect=OSError), pytest.raises(OSError):
                    await directory.async_apply(0, CREATE)
            persisted = json.loads(path.read_bytes())['data']
            assert persisted['revision'] == 1
            assert directory.snapshot() == before
            assert not directory.editable
            with pytest.raises(ValueError):
                await directory.async_apply(0, CREATE)
            await directory.async_load()
            assert directory.editable
            assert directory.snapshot() == persisted
            assert (await directory.async_apply(1, CREATE))['revision'] == 2
    asyncio.run(run())


def test_corrupt_file_preserved(tmp_path):
    async def run():
        async with installation(tmp_path) as (hass, entry, _, _):
            path = tmp_path / '.storage' / f'tuya_ble_lock.directory.{entry.entry_id}'
            path.write_text('{')
            assert await hass.config_entries.async_reload(entry.entry_id)
            assert not entry.runtime_data.directory.editable
            assert path.read_text() == '{'
    asyncio.run(run())


def test_silent_store_failure(tmp_path):
    async def run():
        async with installation(tmp_path) as (_, entry, _, _):
            directory = entry.runtime_data.directory
            before = await directory.async_apply(0, CREATE)
            with patch.object(Store, 'async_save', AsyncMock()), pytest.raises(OSError):
                await directory.async_apply(1, CREATE)
            assert directory.snapshot() == before
    asyncio.run(run())


def test_linked_delete():
    async def run():
        directory, _ = await loaded()
        member_id = (await directory.async_apply(0, CREATE))['members'][0]['member_id']
        target = directory.register()
        assign = dict(op='assign', member_id=member_id, target=target)
        linked = await directory.async_apply(1, assign)
        directory.invalidate(target)
        delete = dict(op='delete', member_id=member_id)
        for change in [delete, assign]:
            with pytest.raises(ValueError):
                await directory.async_apply(2, change)
        assignment_id = linked['assignments'][0]['assignment_id']
        await directory.async_apply(2, dict(op='unlink', assignment_id=assignment_id))
        assert (await directory.async_apply(3, delete))['members'] == []
    asyncio.run(run())


@pytest.mark.parametrize('data', [OSError(), {}, {'revision': 0, 'members': [{}], 'assignments': []}])
def test_unreadable(data):
    async def run():
        directory, store = await loaded()
        store.async_load.side_effect = [data]
        await directory.async_load()
        assert not directory.editable
        with pytest.raises(ValueError):
            await directory.async_apply(0, CREATE)
        store.async_save.assert_not_awaited()
    asyncio.run(run())
