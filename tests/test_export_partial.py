"""A history export that fails on a later chat keeps the chats it already finished."""

import json
import os
import stat
from types import SimpleNamespace

import pytest
from telethon.errors import FloodWaitError

from telegram_mcp import runtime
from telegram_mcp.tools import messages

TOOLS = ["export_chat_history", "export_unread_messages"]


class Client:
    """Chats 1 to 3 hold one unread message each; reading chat `failing` raises."""

    def __init__(self, failing=None):
        self.failing = failing
        self.read = []

    async def get_dialogs(self, limit=500):
        return [
            SimpleNamespace(entity=SimpleNamespace(id=chat_id), unread_count=1)
            for chat_id in (1, 2, 3)
        ]

    async def get_messages(self, entity, **kwargs):
        self.read.append(entity.id)
        if entity.id == self.failing:
            raise FloodWaitError(request=None, capture=30)
        return [SimpleNamespace(id=entity.id * 10)]


@pytest.fixture
def export(monkeypatch, tmp_path):
    async def resolve(identifier, cl):
        return SimpleNamespace(id=int(identifier), title=f"Chat {identifier}")

    monkeypatch.setattr(runtime, "SERVER_ALLOWED_ROOTS", [tmp_path.resolve()])
    monkeypatch.setattr(messages, "resolve_entity", resolve)
    monkeypatch.setattr(messages, "get_marked_id", lambda entity: entity.id)
    monkeypatch.setattr(messages, "get_media_label", lambda msg: None)
    monkeypatch.setattr(messages, "message_to_dict", lambda msg, chat_id: {"id": msg.id})

    async def run(tool, client, **kwargs):
        monkeypatch.setattr(runtime, "clients", {"default": client})
        monkeypatch.setattr(messages, "get_client", lambda account=None: client)
        chats = "chat_id" if tool == "export_chat_history" else "chat_ids"
        return await getattr(messages, tool)(
            output_path=str(tmp_path / "export.json"), **{chats: [1, 2, 3]}, **kwargs
        )

    return run


def _saved(tmp_path):
    chats = json.loads((tmp_path / "export.json").read_text(encoding="utf-8"))["chats"]
    return {chat_id: entry["messages"] for chat_id, entry in chats.items()}


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", TOOLS)
async def test_failed_export_saves_finished_chats_and_resumes(export, tmp_path, tool):
    result = await export(tool, Client(failing=3))

    assert result.startswith("Rate limit exceeded (FloodWait)")
    assert result.endswith(
        f" The 2 chat(s) exported before this were saved to {(tmp_path / 'export.json').resolve()}. "
        "A later call with resume=True continues with the rest."
    )
    assert _saved(tmp_path) == {"1": [{"id": 10}], "2": [{"id": 20}]}

    client = Client()
    summary = json.loads(await export(tool, client))

    assert client.read == [3]
    assert (summary["chats_processed"], summary["chats_skipped"]) == (1, 2)
    assert _saved(tmp_path) == {"1": [{"id": 10}], "2": [{"id": 20}], "3": [{"id": 30}]}


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", TOOLS)
async def test_failed_export_without_a_finished_chat_writes_nothing(export, tmp_path, tool):
    result = await export(tool, Client(failing=1))

    assert "exported before this" not in result
    assert not (tmp_path / "export.json").exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", TOOLS)
async def test_failed_export_without_resume_keeps_the_existing_file(export, tmp_path, tool):
    out = tmp_path / "export.json"
    out.write_text('{"chats": {"9": {}}}', encoding="utf-8")

    result = await export(tool, Client(failing=3), resume=False)

    assert "The 2 chat(s) exported before this were not saved" in result
    assert out.read_text(encoding="utf-8") == '{"chats": {"9": {}}}'


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", TOOLS)
async def test_failed_write_is_reported(export, monkeypatch, tmp_path, tool):
    def fail(*args):
        raise OSError("disk full")

    monkeypatch.setattr(messages, "_write_export", fail)

    result = await export(tool, Client())

    assert result.startswith("An error occurred")
    assert result.endswith(" The 3 chat(s) exported before this could not be saved.")


@pytest.mark.asyncio
@pytest.mark.parametrize("failing", [3, None], ids=["partial", "complete"])
@pytest.mark.parametrize("tool", TOOLS)
async def test_write_failing_midway_keeps_the_existing_file(
    export, monkeypatch, tmp_path, tool, failing
):
    out = tmp_path / "export.json"
    before = '{"chats": {"9": {"messages": [{"id": 90}]}}}'
    out.write_text(before, encoding="utf-8")
    written = []

    def fail_midway(obj, fh, **kwargs):
        fh.write('{"chats": {')
        fh.flush()
        written.append(fh.name)
        raise OSError("disk full")

    monkeypatch.setattr(messages.json, "dump", fail_midway)

    result = await export(tool, Client(failing=failing))

    assert written
    assert "could not be saved" in result
    assert out.read_text(encoding="utf-8") == before
    assert list(tmp_path.iterdir()) == [out]


@pytest.mark.asyncio
@pytest.mark.skipif(os.name == "nt", reason="POSIX file modes")
@pytest.mark.parametrize("failing", [3, None], ids=["partial", "complete"])
@pytest.mark.parametrize(
    "existing_mode, final_mode", [(None, 0o644), (0o600, 0o600), (0o664, 0o664)]
)
async def test_temporary_file_is_private_until_the_export_is_written(
    export, monkeypatch, tmp_path, failing, existing_mode, final_mode
):
    out = tmp_path / "export.json"
    if existing_mode is not None:
        out.write_text('{"chats": {}}', encoding="utf-8")
        out.chmod(existing_mode)
    dump = json.dump
    modes = []

    def recording_dump(obj, fh, **kwargs):
        modes.append(stat.S_IMODE(os.fstat(fh.fileno()).st_mode))
        dump(obj, fh, **kwargs)
        fh.flush()
        modes.append(stat.S_IMODE(os.fstat(fh.fileno()).st_mode))

    monkeypatch.setattr(messages.json, "dump", recording_dump)
    previous_umask = os.umask(0o022)
    try:
        await export("export_chat_history", Client(failing=failing))
        assert os.umask(0o022) == 0o022
    finally:
        os.umask(previous_umask)

    assert modes == [0o600, 0o600]
    assert stat.S_IMODE(out.stat().st_mode) == final_mode
    assert list(tmp_path.iterdir()) == [out]
    assert set(_saved(tmp_path)) == ({"1", "2"} if failing else {"1", "2", "3"})


@pytest.mark.asyncio
async def test_unknown_unread_count_saves_finished_chats(export, monkeypatch, tmp_path):
    client = Client()

    async def dialogs(limit=500):
        ids = [1, 2, *range(1000, 1498)]
        return [SimpleNamespace(entity=SimpleNamespace(id=i), unread_count=1) for i in ids]

    monkeypatch.setattr(client, "get_dialogs", dialogs)

    result = await export("export_unread_messages", client)

    assert "could not get the unread count of chat 3" in result
    assert "The 2 chat(s) exported before this were saved" in result
    assert "Nothing was written" not in result
    assert set(_saved(tmp_path)) == {"1", "2"}
