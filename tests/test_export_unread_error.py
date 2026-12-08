"""A failed export_unread_messages must report its own error.

The handler was called with the sibling tool's name in the exception slot and
the caught exception in the error-code prefix slot, so the reply carried the
exception text (leaking it into the code) and the exception itself was dropped.
"""

import pytest

from telegram_mcp.tools import messages


@pytest.mark.asyncio
async def test_export_unread_does_not_report_the_sibling_tool_name(monkeypatch):
    async def _fails(**kwargs):
        raise RuntimeError("disk full")

    monkeypatch.setattr(messages, "_resolve_writable_file_path", _fails)

    result = await messages.export_unread_messages(chat_ids=[42], output_path="unread.json")

    assert "disk full" not in result
    assert result.startswith("An error occurred (code: GEN-ERR-")
