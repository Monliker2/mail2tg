"""The source button sends the .eml to the topic containing the letter."""
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from tests.conftest import run_async


@pytest.mark.parametrize("thread_id", [None, 42])
def test_source_preserves_message_topic(env, monkeypatch, thread_id):
    from app.bot import handlers_extras, runtime
    from app.delivery import rawcache, records

    bot = SimpleNamespace(send_document=AsyncMock())
    monkeypatch.setattr(runtime, "app", SimpleNamespace(bot=bot))
    rec = SimpleNamespace(id=987654, tg_id=777, subject="Letter")
    monkeypatch.setattr(records, "get_record", AsyncMock(return_value=rec))
    monkeypatch.setattr(records, "read_eml_fallback", AsyncMock(return_value=b"raw mail"))
    remove = Mock()
    monkeypatch.setattr(rawcache, "remove", remove)
    message = SimpleNamespace(
        chat=SimpleNamespace(id=-1002099),
        message_thread_id=thread_id,
        answer=AsyncMock(),
    )
    query = SimpleNamespace(
        data="src:987654", from_user=SimpleNamespace(id=777),
        message=message, answer=AsyncMock(),
    )

    run_async(handlers_extras.cb_source(query))

    bot.send_document.assert_awaited_once()
    args, kwargs = bot.send_document.call_args
    assert args == (-1002099,)
    assert kwargs["message_thread_id"] == thread_id
    assert kwargs["document"].data == b"raw mail"
    remove.assert_called_once_with(rec.id)
