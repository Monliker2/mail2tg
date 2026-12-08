"""Recovery after an IMAP outage and strict UID filtering."""
from unittest.mock import Mock

import pytest

from app.imap import _syncdb, manager
from app.imap.worker import MailboxWorker
from conftest import run_async


@pytest.mark.parametrize('status', ['active', 'error', 'paused'])
def test_poll_error_mailbox_retries(monkeypatch, status):
    monkeypatch.setattr(_syncdb, '_load', lambda _: dict(
        id=1, status=status, last_seen_uid=42, folder='INBOX', host='h',
        port=993, use_ssl=True, imap_user='u', pass_encrypted='secret'))
    monkeypatch.setattr('app.crypto.decrypt_secret', lambda _: 'pw')
    fetch = Mock(return_value=[])
    monkeypatch.setattr(manager, 'fetch_new_messages', fetch)
    result = _syncdb.poll_once(1)
    if status == 'paused':
        fetch.assert_not_called()
        assert result == ('paused', 42, [])
    else:
        assert result == ('active', 42, [])
        assert fetch.call_args.args[1] == 42


def test_search_ignores_old_uids(monkeypatch):
    client = Mock()
    client.search.return_value = [41, 42, 43]
    client.fetch.return_value = {43: {b'BODY[]': b'new'}}
    monkeypatch.setattr(manager, '_uid_size', lambda *args: 3)
    account = Mock()
    account.connect.return_value = client
    items = manager.fetch_new_messages(account, 42)
    assert [item.uid for item in items] == [43]
    client.fetch.assert_called_once_with('43', ['BODY.PEEK[]'])
    client.search.return_value = [43]
    client.fetch.reset_mock()
    assert manager.fetch_new_messages(account, 43) == []
    client.fetch.assert_not_called()


def test_worker_recovers_after_connection_failure(monkeypatch):
    async def run():
        worker = MailboxWorker(1, Mock())
        poll = Mock(side_effect=[manager.ImapConnError('offline'), ('active', 42, [])])
        mark_error = Mock()
        mark_delivered = Mock()
        monkeypatch.setattr('app.imap.worker.poll_once', poll)
        monkeypatch.setattr('app.imap.worker.mark_error', mark_error)
        monkeypatch.setattr('app.imap.worker.mark_delivered', mark_delivered)
        waits = []

        async def sleep(seconds):
            waits.append(seconds)
            if len(waits) == 2:
                worker._stopping.set()

        monkeypatch.setattr(worker, '_sleep', sleep)
        await worker._run()
        assert poll.call_count == 2
        mark_error.assert_called_once_with(1, 'offline')
        mark_delivered.assert_called_once_with(1, 42)
        assert worker.last_error is None
        assert worker.cycles == 1
        assert waits[0] == 5

    run_async(run())
