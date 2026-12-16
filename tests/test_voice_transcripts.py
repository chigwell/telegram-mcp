"""Integration tests: transcript mixing into message_to_dict / format_message_line /
list_messages, plus the transcribe_voice tool.

message_to_dict/format_message_line are also exercised directly (without a
chat_id) by test_reply_quote.py and test_forward_attribution.py with bare fake
messages that have no voice/video_note attribute - those keep passing
unmodified, which is the backward-compatibility contract these tests pin down
explicitly for the voice case.
"""

import json
import logging
import re
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from telethon.errors import RPCError, rpc_message_to_error
from telethon.tl import functions, types

from telegram_mcp import runtime, transcription
from telegram_mcp.tools import messages
from telegram_mcp.tools.messages import format_message_line, message_to_dict


def _async_return(value):
    async def _inner(*args, **kwargs):
        return value

    return _inner


def _msg(**overrides):
    base = dict(
        id=200,
        sender=None,
        sender_id=42,
        date=datetime(2024, 1, 1, tzinfo=timezone.utc),
        message=None,
        reply_to=None,
    )
    base.update(overrides)
    return SimpleNamespace(**base)


def _voice_msg(**overrides):
    base = dict(
        voice=SimpleNamespace(),
        video_note=None,
        file=SimpleNamespace(duration=23, ext=".oga", mime_type="audio/ogg"),
    )
    base.update(overrides)
    return _msg(**base)


class _FakeClient:
    def __init__(self, messages_list=None, messages_by_id=None):
        self._list = messages_list or []
        self._by_id = messages_by_id or {}
        self.download_calls = []

    async def get_messages(self, entity, limit=None, ids=None, **kwargs):
        if ids is not None:
            return self._by_id.get(ids)
        return self._list[:limit] if limit else list(self._list)

    async def get_input_entity(self, entity):
        return "peer"

    async def __call__(self, request):
        raise AssertionError("no raw RPC expected in this test")

    async def download_media(self, msg, file=None):
        self.download_calls.append(msg.id)
        return b"audio-bytes"


def _patch_client(monkeypatch, client, entity, numeric_chat_id):
    monkeypatch.setattr(messages, "get_client", lambda account=None: client)
    monkeypatch.setattr(messages, "resolve_entity", _async_return(entity))
    monkeypatch.setattr(messages, "get_marked_id", lambda e: numeric_chat_id)


# ---------------------------------------------------------------------------
# message_to_dict
# ---------------------------------------------------------------------------


def test_message_to_dict_voice_without_chat_id_is_backward_compatible():
    d = message_to_dict(_voice_msg())  # no chat_id, as existing callers use it
    assert d["media"] == "voice"
    assert d["duration"] == 23
    assert "transcript" not in d
    assert "transcript_status" not in d


def test_message_to_dict_voice_cache_miss_is_pending(monkeypatch, transcript_cache_dir):
    monkeypatch.setenv("TELEGRAM_TRANSCRIBE", "on-demand")
    d = message_to_dict(_voice_msg(id=5), chat_id=1)
    assert d["duration"] == 23
    assert d["transcript_status"] == "pending"
    assert "transcript" not in d


def test_message_to_dict_voice_cache_hit_includes_source_and_note(
    monkeypatch, transcript_cache_dir
):
    monkeypatch.setenv("TELEGRAM_TRANSCRIBE", "on-demand")
    transcription.save_transcript(1, 5, "groq", "hello there", duration=23)

    d = message_to_dict(_voice_msg(id=5), chat_id=1)

    assert d["transcript"] == "hello there"
    assert d["transcript_source"] == "groq"
    assert "not a verbatim quote" in d["transcript_note"]
    assert "transcript_status" not in d


def test_message_to_dict_voice_off_mode_shows_duration_only(monkeypatch, transcript_cache_dir):
    monkeypatch.setenv("TELEGRAM_TRANSCRIBE", "off")
    transcription.save_transcript(1, 5, "groq", "must not surface")

    d = message_to_dict(_voice_msg(id=5), chat_id=1)

    assert d["duration"] == 23
    assert "transcript" not in d
    assert "transcript_status" not in d


def test_message_to_dict_text_message_untouched():
    d = message_to_dict(_msg(message="hello"))
    assert d["text"] == "hello"
    assert "duration" not in d
    assert "transcript" not in d


# ---------------------------------------------------------------------------
# format_message_line
# ---------------------------------------------------------------------------


def test_format_message_line_voice_without_chat_id_shows_duration_only():
    line = format_message_line(
        _voice_msg(file=SimpleNamespace(duration=83, ext=".oga", mime_type="audio/ogg"))
    )
    assert "Message: voice 1:23" in line
    assert "transcript" not in line


def test_format_message_line_voice_ready_includes_transcript_and_source(
    monkeypatch, transcript_cache_dir
):
    monkeypatch.setenv("TELEGRAM_TRANSCRIBE", "on-demand")
    transcription.save_transcript(1, 5, "telegram", "we should ship this")

    line = format_message_line(_voice_msg(id=5), chat_id=1)

    assert "voice 0:23 | transcript (telegram, not verbatim): we should ship this" in line


def test_format_message_line_voice_pending(monkeypatch, transcript_cache_dir):
    monkeypatch.setenv("TELEGRAM_TRANSCRIBE", "on-demand")

    line = format_message_line(_voice_msg(id=5), chat_id=1)

    assert "Message: voice 0:23 | transcript pending" in line


def test_format_message_line_text_message_still_shows_empty_literal():
    line = format_message_line(_msg(message=None))
    assert "Message: [empty]" in line


# ---------------------------------------------------------------------------
# list_messages: media-label bugfix + transcript mixing
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_list_messages_photo_shows_media_label(monkeypatch, transcript_cache_dir):
    """Upstream bug: list_messages built its record by hand and never called
    get_media_label, so any media-with-no-caption message looked exactly like
    an empty text message. Independent of transcription."""
    entity = SimpleNamespace()
    photo_msg = _msg(id=8, photo=SimpleNamespace())
    client = _FakeClient(messages_list=[photo_msg])
    _patch_client(monkeypatch, client, entity, 555)

    result = await messages.list_messages(chat_id=555, limit=10, account=None)

    rec = json.loads(result)["results"][0]
    assert rec["media"] == "photo"


@pytest.mark.asyncio
async def test_list_messages_voice_shows_media_label_and_cached_transcript(
    monkeypatch, transcript_cache_dir
):
    monkeypatch.setenv("TELEGRAM_TRANSCRIBE", "on-demand")
    entity = SimpleNamespace()
    voice_msg = _voice_msg(id=7)
    transcription.save_transcript(555, 7, "groq", "we should ship this", duration=23)
    client = _FakeClient(messages_list=[voice_msg])
    _patch_client(monkeypatch, client, entity, 555)

    result = await messages.list_messages(chat_id=555, limit=10, account=None)

    rec = json.loads(result)["results"][0]
    assert rec["media"] == "voice"
    assert rec["transcript"] == "we should ship this"
    assert rec["transcript_source"] == "groq"


@pytest.mark.asyncio
async def test_list_messages_voice_cache_miss_is_pending_on_demand(
    monkeypatch, transcript_cache_dir
):
    monkeypatch.setenv("TELEGRAM_TRANSCRIBE", "on-demand")
    entity = SimpleNamespace()
    client = _FakeClient(messages_list=[_voice_msg(id=7)])
    _patch_client(monkeypatch, client, entity, 555)

    result = await messages.list_messages(chat_id=555, limit=10, account=None)

    rec = json.loads(result)["results"][0]
    assert rec["transcript_status"] == "pending"
    assert "transcript" not in rec


@pytest.mark.asyncio
async def test_list_messages_auto_mode_prefetches_and_caches(monkeypatch, transcript_cache_dir):
    monkeypatch.setenv("TELEGRAM_TRANSCRIBE", "auto")
    monkeypatch.setenv("TELEGRAM_TRANSCRIBE_MAX_VOICES", "5")
    monkeypatch.setenv("TELEGRAM_TRANSCRIBE_MAX_SECONDS", "500")
    entity = SimpleNamespace()
    client = _FakeClient(messages_list=[_voice_msg(id=9)])
    _patch_client(monkeypatch, client, entity, 555)
    monkeypatch.setattr(
        transcription,
        "transcribe",
        _async_return({"status": "ok", "text": "prefetched text", "lang": "ru"}),
    )

    result = await messages.list_messages(chat_id=555, limit=10, account=None)

    rec = json.loads(result)["results"][0]
    assert rec["transcript"] == "prefetched text"
    assert transcription.get_cached_transcript(555, 9)["text"] == "prefetched text"


@pytest.mark.asyncio
async def test_list_messages_on_demand_mode_never_prefetches(monkeypatch, transcript_cache_dir):
    """The expensive Groq path must never fire on a plain listing call - only
    auto mode (or an explicit transcribe_voice call) is allowed to spend it."""
    monkeypatch.setenv("TELEGRAM_TRANSCRIBE", "on-demand")
    entity = SimpleNamespace()
    client = _FakeClient(messages_list=[_voice_msg(id=9)])
    _patch_client(monkeypatch, client, entity, 555)

    async def _must_not_be_called(*a, **kw):
        raise AssertionError("on-demand mode must not call the transcription engine")

    monkeypatch.setattr(transcription, "transcribe", _must_not_be_called)

    await messages.list_messages(chat_id=555, limit=10, account=None)  # must not raise


# ---------------------------------------------------------------------------
# get_history / get_messages threading chat_id through to the cache
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_get_history_fills_cached_transcript(monkeypatch, transcript_cache_dir):
    monkeypatch.setenv("TELEGRAM_TRANSCRIBE", "on-demand")
    entity = SimpleNamespace()
    client = _FakeClient(messages_list=[_voice_msg(id=7)])
    _patch_client(monkeypatch, client, entity, 555)
    transcription.save_transcript(555, 7, "telegram", "hello from cache")

    result = await messages.get_history(chat_id=555, limit=10, account=None)

    rec = json.loads(result)["results"][0]
    assert rec["transcript"] == "hello from cache"


@pytest.mark.asyncio
async def test_get_messages_fills_cached_transcript_in_text_line(
    monkeypatch, transcript_cache_dir
):
    monkeypatch.setenv("TELEGRAM_TRANSCRIBE", "on-demand")
    entity = SimpleNamespace()
    client = _FakeClient(messages_list=[_voice_msg(id=7)])
    _patch_client(monkeypatch, client, entity, 555)
    transcription.save_transcript(555, 7, "groq", "cached line text")

    result = await messages.get_messages(chat_id=555, page=1, page_size=10, account=None)

    assert "cached line text" in result
    assert "(groq, not verbatim)" in result


# ---------------------------------------------------------------------------
# transcribe_voice tool
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_transcribe_voice_disabled_by_toggle(monkeypatch, transcript_cache_dir):
    monkeypatch.setenv("TELEGRAM_TRANSCRIBE", "off")

    result = await messages.transcribe_voice(chat_id=1, message_id=1, account=None)

    payload = json.loads(result)
    assert payload["transcribed"] is False
    assert payload["reason"] == "transcription_disabled"


@pytest.mark.asyncio
async def test_transcribe_voice_returns_cached_without_calling_engine(
    monkeypatch, transcript_cache_dir
):
    monkeypatch.setenv("TELEGRAM_TRANSCRIBE", "on-demand")
    transcription.save_transcript(555, 42, "groq", "cached text", duration=23)
    entity = SimpleNamespace()
    client = _FakeClient()
    _patch_client(monkeypatch, client, entity, 555)

    async def _must_not_be_called(*a, **kw):
        raise AssertionError("must not call the engine on a cache hit")

    monkeypatch.setattr(transcription, "transcribe", _must_not_be_called)

    result = await messages.transcribe_voice(chat_id=555, message_id=42, account=None)

    payload = json.loads(result)
    assert payload == {
        "transcribed": True,
        "cached": True,
        "text": "cached text",
        "source": "groq",
        "duration": 23,
        "note": "Machine transcript, not a verbatim quote.",
    }


@pytest.mark.asyncio
async def test_transcribe_voice_rejects_non_voice_message(monkeypatch, transcript_cache_dir):
    monkeypatch.setenv("TELEGRAM_TRANSCRIBE", "on-demand")
    entity = SimpleNamespace()
    text_msg = _msg(id=9, message="hi")
    client = _FakeClient(messages_by_id={9: text_msg})
    _patch_client(monkeypatch, client, entity, 1)

    result = await messages.transcribe_voice(chat_id=1, message_id=9, account=None)

    assert "no voice message" in result


@pytest.mark.asyncio
async def test_transcribe_voice_rejects_unknown_engine(monkeypatch, transcript_cache_dir):
    monkeypatch.setenv("TELEGRAM_TRANSCRIBE", "on-demand")
    entity = SimpleNamespace()
    client = _FakeClient(messages_by_id={5: _voice_msg(id=5)})
    _patch_client(monkeypatch, client, entity, 1)

    result = await messages.transcribe_voice(
        chat_id=1, message_id=5, engine="whisper-cloud", account=None
    )

    assert "Invalid engine" in result


@pytest.mark.asyncio
async def test_transcribe_voice_groq_without_api_key(monkeypatch, transcript_cache_dir):
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    monkeypatch.setenv("TELEGRAM_TRANSCRIBE", "on-demand")
    entity = SimpleNamespace()
    client = _FakeClient(messages_by_id={5: _voice_msg(id=5)})
    _patch_client(monkeypatch, client, entity, 1)

    result = await messages.transcribe_voice(chat_id=1, message_id=5, engine="groq", account=None)

    assert "GROQ_API_KEY" in result


@pytest.mark.asyncio
async def test_transcribe_voice_pending_degrades_gracefully_without_caching(
    monkeypatch, transcript_cache_dir
):
    monkeypatch.setenv("TELEGRAM_TRANSCRIBE", "on-demand")
    entity = SimpleNamespace()
    client = _FakeClient(messages_by_id={5: _voice_msg(id=5)})
    _patch_client(monkeypatch, client, entity, 1)
    monkeypatch.setattr(transcription, "transcribe", _async_return({"status": "pending"}))

    result = await messages.transcribe_voice(
        chat_id=1, message_id=5, engine="telegram", account=None
    )

    payload = json.loads(result)
    assert payload["transcribed"] is False
    assert payload["reason"] == "pending"
    assert transcription.get_cached_transcript(1, 5) is None


@pytest.mark.asyncio
async def test_transcribe_voice_premium_required_degrades_gracefully(
    monkeypatch, transcript_cache_dir
):
    monkeypatch.setenv("TELEGRAM_TRANSCRIBE", "on-demand")
    entity = SimpleNamespace()
    client = _FakeClient(messages_by_id={5: _voice_msg(id=5)})
    _patch_client(monkeypatch, client, entity, 1)
    monkeypatch.setattr(transcription, "transcribe", _async_return({"status": "premium_required"}))

    result = await messages.transcribe_voice(
        chat_id=1, message_id=5, engine="telegram", account=None
    )

    payload = json.loads(result)
    assert payload["sent"] is False
    assert payload["reason"] == "telegram_premium_required"


@pytest.mark.asyncio
async def test_transcribe_voice_success_caches_result(monkeypatch, transcript_cache_dir):
    monkeypatch.setenv("TELEGRAM_TRANSCRIBE", "on-demand")
    entity = SimpleNamespace()
    client = _FakeClient(messages_by_id={5: _voice_msg(id=5)})
    _patch_client(monkeypatch, client, entity, 1)
    monkeypatch.setattr(
        transcription, "transcribe", _async_return({"status": "ok", "text": "hi", "lang": "ru"})
    )

    result = await messages.transcribe_voice(
        chat_id=1, message_id=5, engine="telegram", account=None
    )

    payload = json.loads(result)
    assert payload["transcribed"] is True
    assert payload["cached"] is False
    assert payload["text"] == "hi"
    assert payload["source"] == "telegram"
    cached = transcription.get_cached_transcript(1, 5)
    assert cached["text"] == "hi"
    assert cached["lang"] == "ru"


@pytest.mark.asyncio
async def test_transcribe_voice_defaults_to_configured_engine(monkeypatch, transcript_cache_dir):
    monkeypatch.setenv("TELEGRAM_TRANSCRIBE", "on-demand")
    monkeypatch.setenv("TELEGRAM_TRANSCRIBE_ENGINE", "telegram")
    entity = SimpleNamespace()
    client = _FakeClient(messages_by_id={5: _voice_msg(id=5)})
    _patch_client(monkeypatch, client, entity, 1)

    seen_engine = {}

    async def _fake_transcribe(cl, ent, msg, engine):
        seen_engine["engine"] = engine
        return {"status": "ok", "text": "x"}

    monkeypatch.setattr(transcription, "transcribe", _fake_transcribe)

    await messages.transcribe_voice(chat_id=1, message_id=5, account=None)  # no engine= passed

    assert seen_engine["engine"] == "telegram"


@pytest.mark.asyncio
async def test_transcribe_voice_explicit_engine_overrides_default(
    monkeypatch, transcript_cache_dir
):
    monkeypatch.setenv("TELEGRAM_TRANSCRIBE", "on-demand")
    monkeypatch.setenv("TELEGRAM_TRANSCRIBE_ENGINE", "groq")
    entity = SimpleNamespace()
    client = _FakeClient(messages_by_id={5: _voice_msg(id=5)})
    _patch_client(monkeypatch, client, entity, 1)

    seen_engine = {}

    async def _fake_transcribe(cl, ent, msg, engine):
        seen_engine["engine"] = engine
        return {"status": "ok", "text": "x"}

    monkeypatch.setattr(transcription, "transcribe", _fake_transcribe)

    await messages.transcribe_voice(chat_id=1, message_id=5, engine="telegram", account=None)

    assert seen_engine["engine"] == "telegram"


@pytest.mark.asyncio
async def test_transcribe_voice_openai_without_url(monkeypatch, transcript_cache_dir):
    monkeypatch.delenv("TELEGRAM_TRANSCRIBE_OPENAI_URL", raising=False)
    monkeypatch.setenv("TELEGRAM_TRANSCRIBE", "on-demand")
    entity = SimpleNamespace()
    client = _FakeClient(messages_by_id={5: _voice_msg(id=5)})
    _patch_client(monkeypatch, client, entity, 1)

    result = await messages.transcribe_voice(
        chat_id=1, message_id=5, engine="openai", account=None
    )

    assert "TELEGRAM_TRANSCRIBE_OPENAI_URL" in result


@pytest.mark.asyncio
async def test_transcribe_voice_openai_caches_under_its_own_engine(
    monkeypatch, transcript_cache_dir
):
    monkeypatch.setenv("TELEGRAM_TRANSCRIBE", "on-demand")
    monkeypatch.setenv("TELEGRAM_TRANSCRIBE_OPENAI_URL", "http://localhost:5092/v1")
    transcription.save_transcript(1, 5, "groq", "groq text")
    monkeypatch.setattr(
        transcription,
        "transcribe",
        _async_return({"status": "ok", "text": "openai text", "lang": "nl"}),
    )
    entity = SimpleNamespace()
    client = _FakeClient(messages_by_id={5: _voice_msg(id=5)})
    _patch_client(monkeypatch, client, entity, 1)

    result = json.loads(
        await messages.transcribe_voice(chat_id=1, message_id=5, engine="OpenAI", account=None)
    )

    assert result["text"] == "openai text"
    assert result["source"] == "openai"
    assert transcription.get_cached_transcript(1, 5, source="openai")["text"] == "openai text"


# ---------------------------------------------------------------------------
# transcribe_voice: telegram engine errors reach the caller by name
# ---------------------------------------------------------------------------

# Synthetic ids, none of which may appear in a reply or a log record.
ERR_CHAT_ID = 731000555
ERR_MESSAGE_ID = 4242
ERR_ACCESS_HASH = 8765432123456789
PRIVATE_DETAIL = "private-detail-7f3a"
FAILED_LOG_LINE = "Telegram MCP operation failed; see the returned stable error code."


def _transcribe_request():
    peer = types.InputPeerUser(user_id=ERR_CHAT_ID, access_hash=ERR_ACCESS_HASH)
    return functions.messages.TranscribeAudioRequest(peer=peer, msg_id=ERR_MESSAGE_ID)


def _telegram_answer(code, message):
    """The exception Telethon raises when Telegram answers with this rpc_error."""
    rpc_error = types.RpcError(error_code=code, error_message=message)
    return rpc_message_to_error(rpc_error, _transcribe_request())


class _TranscribingClient(_FakeClient):
    """Answers TranscribeAudioRequest with "pending" `pending_polls` times, then `final`.

    No updateTranscribedAudio ever arrives, so a pending first answer is followed by
    the one extra request: only 0 and 1 are meaningful (the call never sends a third).
    """

    def __init__(self, pending_polls, final):
        super().__init__(messages_by_id={ERR_MESSAGE_ID: _voice_msg(id=ERR_MESSAGE_ID)})
        self.answers = [
            SimpleNamespace(pending=True, text=None, transcription_id=1)
        ] * pending_polls + [final]
        self.requests = []

    def add_event_handler(self, callback, event=None):
        pass

    def remove_event_handler(self, callback, event=None):
        pass

    async def get_input_entity(self, entity):
        return _transcribe_request().peer

    async def __call__(self, request):
        self.requests.append(request)
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer


async def _transcribe_with(monkeypatch, caplog, client):
    monkeypatch.setenv("TELEGRAM_TRANSCRIBE", "on-demand")
    monkeypatch.setattr(transcription, "account_is_premium", _async_return(True))
    monkeypatch.setattr(transcription, "_UPDATE_WAIT_SECONDS", 0)
    _patch_client(monkeypatch, client, SimpleNamespace(), ERR_CHAT_ID)
    with caplog.at_level(logging.DEBUG, logger="telegram_mcp"):
        return await messages.transcribe_voice(
            chat_id=ERR_CHAT_ID, message_id=ERR_MESSAGE_ID, engine="telegram", account=None
        )


def _assert_private_context_stays_out(reply, caplog, log_line):
    private = (
        str(ERR_CHAT_ID),
        str(ERR_MESSAGE_ID),
        str(ERR_ACCESS_HASH),
        PRIVATE_DETAIL,
        "TranscribeAudioRequest",
        "caused by",
    )
    assert [value for value in private if value in reply] == []
    # One fixed log line: no exception text, ids or traceback.
    assert [(record.getMessage(), record.exc_info) for record in caplog.records] == [
        (log_line, None)
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("pending_polls", [0, 1], ids=["first_call", "second_request"])
async def test_transcribe_voice_names_the_telegram_error(
    monkeypatch, transcript_cache_dir, caplog, pending_polls
):
    client = _TranscribingClient(pending_polls, _telegram_answer(400, "TRANSCRIPTION_FAILED"))

    reply = await _transcribe_with(monkeypatch, caplog, client)

    assert re.fullmatch(
        r"An error occurred \(code: GEN-ERR-\d{3}\): "
        r"Telegram returned TRANSCRIPTION_FAILED \(\w+Error\)\.",
        reply,
    )
    assert len(client.requests) == pending_polls + 1
    assert transcription.get_cached_transcript(ERR_CHAT_ID, ERR_MESSAGE_ID) is None
    _assert_private_context_stays_out(reply, caplog, FAILED_LOG_LINE)


@pytest.mark.asyncio
@pytest.mark.parametrize("pending_polls", [0, 1], ids=["first_call", "second_request"])
async def test_transcribe_voice_flood_wait_says_how_long_to_wait(
    monkeypatch, transcript_cache_dir, caplog, pending_polls
):
    reported = []
    monkeypatch.setattr(
        runtime,
        "_floodgate_report_flood",
        lambda tool, seconds, **kwargs: reported.append((tool, seconds)),
    )
    client = _TranscribingClient(pending_polls, _telegram_answer(420, "FLOOD_WAIT_300"))

    reply = await _transcribe_with(monkeypatch, caplog, client)

    assert reply.startswith(
        "Rate limit exceeded (FloodWait): Telegram requires waiting 300 seconds"
    )
    assert "Do NOT retry immediately" in reply
    assert reported == [("transcribe_voice", 300)]
    assert len(client.requests) == pending_polls + 1
    _assert_private_context_stays_out(
        reply, caplog, "Telegram FloodWait; retry only after the reported delay."
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure, expected",
    [
        (
            ConnectionError(f"{PRIVATE_DETAIL} {ERR_CHAT_ID}/{ERR_MESSAGE_ID}"),
            r"An error occurred \(code: GEN-ERR-\d{3}\)\.",
        ),
        (
            RPCError(_transcribe_request(), f"{PRIVATE_DETAIL} is not a Telegram name", 400),
            r"An error occurred \(code: GEN-ERR-\d{3}\): Telegram returned RPCError\.",
        ),
    ],
    ids=["not_from_telegram", "unnamed_rpc_error"],
)
async def test_transcribe_voice_error_text_stays_private(
    monkeypatch, transcript_cache_dir, caplog, failure, expected
):
    client = _TranscribingClient(0, failure)

    reply = await _transcribe_with(monkeypatch, caplog, client)

    assert re.fullmatch(expected, reply)
    _assert_private_context_stays_out(reply, caplog, FAILED_LOG_LINE)


@pytest.mark.asyncio
async def test_transcribe_voice_says_how_long_to_wait_when_the_floodgate_paces_it(
    monkeypatch, transcript_cache_dir, caplog
):
    for _ in range(9):  # the whole "transcribe" window of the account is spent
        assert not runtime.try_floodgate_budget_admission("acc", "transcribe")
    client = _TranscribingClient(0, SimpleNamespace(pending=False, text="never asked"))
    monkeypatch.setenv("TELEGRAM_TRANSCRIBE", "on-demand")
    monkeypatch.setattr(transcription, "account_is_premium", _async_return(True))
    _patch_client(monkeypatch, client, SimpleNamespace(), ERR_CHAT_ID)

    with caplog.at_level(logging.DEBUG, logger="telegram_mcp"):
        reply = await messages.transcribe_voice(
            chat_id=ERR_CHAT_ID, message_id=ERR_MESSAGE_ID, engine="telegram", account="acc"
        )

    assert reply.startswith("Rate limit exceeded (FloodGate)")
    assert re.search(r"waiting \d+ seconds", reply)
    assert "Do NOT retry immediately" in reply
    assert client.requests == []  # no TranscribeAudioRequest went out
    assert transcription.get_cached_transcript(ERR_CHAT_ID, ERR_MESSAGE_ID) is None
    _assert_private_context_stays_out(
        reply, caplog, "Floodgate defers internal operation; returning a rate-limit reply."
    )


@pytest.mark.asyncio
async def test_list_messages_in_auto_mode_survives_a_paced_transcription(
    monkeypatch, transcript_cache_dir
):
    for _ in range(9):
        assert not runtime.try_floodgate_budget_admission("acc", "transcribe")
    monkeypatch.setenv("TELEGRAM_TRANSCRIBE", "auto")
    monkeypatch.setenv("TELEGRAM_TRANSCRIBE_ENGINE", "telegram")
    monkeypatch.setattr(transcription, "account_is_premium", _async_return(True))

    class _CountingClient(_FakeClient):
        entity_lookups = 0
        requests = 0

        async def get_input_entity(self, entity):
            self.entity_lookups += 1
            return "peer"

        async def __call__(self, request):
            self.requests += 1
            raise AssertionError("the floodgate must keep the request back")

    client = _CountingClient(messages_list=[_voice_msg(id=i) for i in (1, 2, 3)])
    _patch_client(monkeypatch, client, SimpleNamespace(), 1)

    out = json.loads(await messages.list_messages(chat_id=1, limit=10, account="acc"))

    assert [m["transcript_status"] for m in out["results"]] == ["pending"] * 3
    assert client.requests == 0
    assert client.entity_lookups == 1  # prefetch stopped at the first refusal
