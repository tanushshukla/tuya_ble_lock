"""Offline tests for the hub's local household directory."""

import asyncio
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
