"""Folder selection, independent cursors, ownership and source lookup."""
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from sqlalchemy import select

from app.bot import folders
from app.crypto import encrypt_secret
from app.db.database import get_session_factory
from app.db.models import Mailbox, MailboxFolder, User
from app.imap import _syncdb, manager
from conftest import run_async


def test_folder_selection_and_polling(monkeypatch):
    async def run():
        async with get_session_factory()() as s:
            s.add(User(tg_id=88201))
            await s.flush()
            mb = Mailbox(user_id=88201, name='folders', host='host', port=993,
                         use_ssl=True, folder='INBOX', imap_user='u',
                         pass_encrypted=encrypt_secret('pw'), status='active', last_seen_uid=25)
            s.add(mb)
            await s.commit()
            mid = mb.id
        monkeypatch.setattr(folders, 'list_folders', lambda _: ['INBOX', 'Работа', 'Spam'])
        monkeypatch.setattr(folders, 'highest_uid', lambda _: 80)
        query = SimpleNamespace(data=f'folders:open:{mid}:0', from_user=SimpleNamespace(id=88201),
                                answer=AsyncMock(), message=SimpleNamespace(edit_text=AsyncMock(), answer=AsyncMock()))
        await folders.cb_folders(query)
        async with get_session_factory()() as s:
            rows = (await s.scalars(select(MailboxFolder).where(MailboxFolder.mailbox_id == mid))).all()
            by_name = {f.name: f for f in rows}
        assert by_name['INBOX'].enabled and by_name['INBOX'].last_seen_uid == 25
        assert not by_name['Spam'].enabled
        work = by_name['Работа']
        # Failed baseline lookup must leave the folder disabled.
        monkeypatch.setattr(folders, 'highest_uid', Mock(side_effect=manager.ImapConnError('offline')))
        query.data = f'folders:set:{mid}:{work.id}:1:0'
        await folders.cb_folders(query)
        async with get_session_factory()() as s:
            assert not (await s.get(MailboxFolder, work.id)).enabled
        monkeypatch.setattr(folders, 'highest_uid', lambda _: 80)
        query.data = f'folders:set:{mid}:{work.id}:1:0'
        await folders.cb_folders(query)
        query.data = f'folders:set:{mid}:{by_name["INBOX"].id}:0:0'
        await folders.cb_folders(query)
        fetched = []
        def fetch(acc, since):
            fetched.append((acc.folder, since))
            return [manager.FetchItem(uid=81, raw=b'work', oversize=False, size=4)]
        monkeypatch.setattr(manager, 'fetch_new_messages', fetch)
        result = _syncdb.poll_once(mid)
        assert fetched == [('Работа', 80)]
        assert result[1] == {work.id: 81}
        assert result[2][0].folder == 'Работа'
        _syncdb.mark_delivered(mid, result[1])
        async with get_session_factory()() as s:
            assert (await s.get(MailboxFolder, work.id)).last_seen_uid == 81
            assert (await s.get(MailboxFolder, by_name['INBOX'].id)).last_seen_uid == 25
        # Foreign user cannot turn the folder off or discover server folders.
        query.from_user.id = 88202
        query.data = f'folders:set:{mid}:{work.id}:0:0'
        await folders.cb_folders(query)
        async with get_session_factory()() as s:
            assert (await s.get(MailboxFolder, work.id)).enabled
        query.from_user.id = 88201
        await folders.cb_folders(query)
        fetched.clear()
        assert _syncdb.poll_once(mid) == ('active', {}, [])
        assert fetched == []
        # Existing mailboxes must retain explicit all-disabled selection on refresh.
        query.data = f'folders:open:{mid}:0'
        await folders.cb_folders(query)
        assert _syncdb.poll_once(mid) == ('active', {}, [])
        async with get_session_factory()() as s:
            await s.delete(await s.get(Mailbox, mid))
            await s.commit()
            assert not (await s.scalars(select(MailboxFolder).where(MailboxFolder.mailbox_id == mid))).all()
    run_async(run())


def test_list_selectable_folders():
    client = Mock()
    client.list_folders.return_value = [
        ((b'\\Noselect',), '/', 'Parent'), ((), '/', 'INBOX'),
        ((b'\\HasNoChildren',), '/', 'Работа'), (('\\Noselect',), '/', 'Other'),
    ]
    account = Mock()
    account.connect.return_value = client
    assert manager.list_folders(account) == ['INBOX', 'Работа']
    client.logout.assert_called_once()


def test_source_uses_original_folder(monkeypatch):
    async def run():
        from app.delivery import records, rawcache
        async with get_session_factory()() as s:
            s.add(User(tg_id=88203))
            await s.flush()
            mb = Mailbox(user_id=88203, name='source', host='host', imap_user='u',
                         pass_encrypted=encrypt_secret('pw'), folder='INBOX')
            s.add(mb)
            await s.commit()
        rid = await records.record_delivery(mailbox_id=mb.id, tg_id=88203, message_id='<folder>',
            uid=99, subject='s', from_addr='f', to_addr='t', body='b', raw=b'mail', chat_id=1, folder='Работа')
        rec = await records.get_record(rid, 88203)
        rawcache.remove(rid)
        fetch = Mock(return_value=b'original')
        monkeypatch.setattr(manager, 'fetch_raw_by_uid', fetch)
        assert await records.read_eml_fallback(rec) == b'original'
        assert fetch.call_args.args[0].folder == 'Работа'
        assert fetch.call_args.args[1] == 99
    run_async(run())


def test_existing_database_migration(tmp_path):
    import sqlite3
    from app.db.migrate import migrate_additive
    path = tmp_path / 'legacy.db'
    with sqlite3.connect(path) as conn:
        conn.execute('CREATE TABLE delivery_records (id INTEGER PRIMARY KEY, uid INTEGER)')
        conn.execute('INSERT INTO delivery_records VALUES (1, 42)')
    for _ in range(2):
        migrate_additive(f'sqlite+aiosqlite:///{path}')
    with sqlite3.connect(path) as conn:
        assert conn.execute('SELECT uid, folder FROM delivery_records').fetchall() == [(42, None)]


def test_missing_folder_does_not_block_other_folders(monkeypatch, caplog):
    async def run():
        async with get_session_factory()() as s:
            s.add(User(tg_id=88300))
            await s.flush()
            mb = Mailbox(user_id=88300, name='missing', host='host', imap_user='u',
                         pass_encrypted=encrypt_secret('pw'), status='active')
            s.add(mb)
            await s.flush()
            rows = [MailboxFolder(mailbox_id=mb.id, name=name, enabled=True, last_seen_uid=uid)
                    for name, uid in [('INBOX', 10), ('Trash/Ansible', 20), ('Работа', 30)]]
            s.add_all(rows)
            await s.commit()
            mid = mb.id
            inbox, missing, work = rows
        restored = False
        calls = []
        def fetch(acc, since):
            calls.append((acc.folder, since))
            if acc.folder == 'Trash/Ansible' and not restored:
                raise manager.ImapFolderError("Mailbox doesn't exist: Trash/Ansible")
            return [manager.FetchItem(uid=since + 1, raw=b'new', oversize=False, size=3)]
        monkeypatch.setattr(manager, 'fetch_new_messages', fetch)
        result = _syncdb.poll_once(mid)
        assert [item.folder for item in result[2]] == ['INBOX', 'Работа']
        assert result[1] == {inbox.id: 11, work.id: 31}
        _syncdb.mark_delivered(mid, result[1])
        # Retry preserves the missing folder cursor and does not repeat warnings.
        caplog.clear()
        again = _syncdb.poll_once(mid)
        assert not [r for r in caplog.records if 'unavailable' in r.message]
        async with get_session_factory()() as s:
            row = await s.get(MailboxFolder, missing.id)
            assert row.enabled and row.last_seen_uid == 20
            assert row.last_error and 'Trash/Ansible' in row.last_error
            assert (await s.get(MailboxFolder, inbox.id)).last_seen_uid == 11
        query = SimpleNamespace(from_user=SimpleNamespace(id=88300),
                                message=SimpleNamespace(edit_text=AsyncMock()))
        await folders._screen(query, mid, 0)
        markup = query.message.edit_text.call_args.kwargs['reply_markup']
        assert any('⚠️' in button.text and 'Trash/Ansible' in button.text
                   for row in markup.inline_keyboard for button in row)
        # If the folder is restored, resume from its original cursor.
        restored = True
        recovered = _syncdb.poll_once(mid)
        assert ('Trash/Ansible', 20) in calls
        assert recovered[1][missing.id] == 21
        _syncdb.mark_delivered(mid, recovered[1])
        async with get_session_factory()() as s:
            row = await s.get(MailboxFolder, missing.id)
            assert row.last_error is None and row.last_seen_uid == 21
    run_async(run())


def test_refresh_unchanged_screen_is_success(monkeypatch):
    from aiogram.exceptions import TelegramBadRequest
    from aiogram.methods import EditMessageText

    async def run():
        async with get_session_factory()() as s:
            s.add(User(tg_id=88301))
            await s.flush()
            mb = Mailbox(user_id=88301, name='refresh', host='host', imap_user='u',
                         pass_encrypted=encrypt_secret('pw'), status='stopped')
            s.add(mb)
            await s.flush()
            s.add(MailboxFolder(mailbox_id=mb.id, name='INBOX', enabled=True))
            s.add(MailboxFolder(mailbox_id=mb.id, name='Deleted', enabled=True))
            await s.commit()
            mid = mb.id
        monkeypatch.setattr(folders, 'list_folders', lambda _: ['INBOX'])
        method = EditMessageText(chat_id=1, message_id=1, text='same')
        query = SimpleNamespace(data=f'folders:open:{mid}:0', from_user=SimpleNamespace(id=88301),
            answer=AsyncMock(), message=SimpleNamespace(answer=AsyncMock(), edit_text=AsyncMock(
                side_effect=TelegramBadRequest(method=method, message='Bad Request: message is not modified'))))
        await folders.cb_folders(query)
        query.message.answer.assert_not_called()
        async with get_session_factory()() as s:
            deleted = await s.scalar(select(MailboxFolder).where(
                MailboxFolder.mailbox_id == mid, MailboxFolder.name == 'Deleted'))
            assert deleted.last_error == folders.MISSING_FOLDER
            assert deleted.enabled
        # Other Telegram errors must still propagate from the screen.
        query.message.edit_text.side_effect = TelegramBadRequest(method=method, message='message to edit not found')
        import pytest
        with pytest.raises(TelegramBadRequest):
            await folders._screen(query, mid, 0)
    run_async(run())


def test_folder_health_migration(tmp_path):
    import sqlite3
    from app.db.migrate import migrate_additive
    path = tmp_path / 'folder-health.db'
    with sqlite3.connect(path) as conn:
        conn.execute('CREATE TABLE mailbox_folders (id INTEGER PRIMARY KEY, last_seen_uid INTEGER, enabled BOOLEAN)')
        conn.execute('INSERT INTO mailbox_folders VALUES (1, 555, 1)')
    for _ in range(2):
        migrate_additive(f'sqlite+aiosqlite:///{path}')
    with sqlite3.connect(path) as conn:
        assert conn.execute('SELECT last_seen_uid, enabled, last_error FROM mailbox_folders').fetchall() == [(555, 1, None)]
