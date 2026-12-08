"""SELECT errors must distinguish a rejected folder from a broken connection."""
from imaplib import IMAP4
from unittest.mock import Mock

import pytest

from app.imap import manager


@pytest.mark.parametrize('operation', [manager.fetch_new_messages, manager.highest_uid, manager.fetch_raw_by_uid])
@pytest.mark.parametrize('error, expected', [
    (IMAP4.error("select failed: Mailbox doesn't exist: Trash/Ansible"), manager.ImapFolderError),
    (IMAP4.abort('connection closed'), manager.ImapConnError),
    (TimeoutError('timed out'), manager.ImapConnError),
])
def test_select_error_classification(operation, error, expected):
    client = Mock()
    client.select_folder.side_effect = error
    account = Mock(folder='Trash/Ansible')
    account.connect.return_value = client
    with pytest.raises(expected):
        if operation is manager.highest_uid:
            operation(account)
        else:
            operation(account, 42)
    client.logout.assert_called_once()
