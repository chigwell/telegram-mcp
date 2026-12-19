"""Tests for telegram_mcp/transcription.py: config, cache, engines, budget, render."""

import asyncio
import os
import stat
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from telethon.tl import types

from telegram_mcp import runtime, transcription
from telegram_mcp.floodgate import TelegramRateLimitedError


def _async_return(value):
    async def _inner(*args, **kwargs):
        return value

    return _inner


def _voice_msg(**overrides):
    base = dict(
        id=1,
        message=None,
        voice=SimpleNamespace(),
        video_note=None,
        file=SimpleNamespace(duration=23, ext=".oga", mime_type="audio/ogg"),
    )
    base.update(overrides)
    return SimpleNamespace(**base)


# ---------------------------------------------------------------------------
# Config toggles
# ---------------------------------------------------------------------------


def test_transcribe_mode_defaults_to_on_demand(monkeypatch):
    monkeypatch.delenv("TELEGRAM_TRANSCRIBE", raising=False)
    assert transcription.transcribe_mode() == "on-demand"


@pytest.mark.parametrize("value", ["off", "on-demand", "auto", "AUTO", " off "])
def test_transcribe_mode_accepts_known_values_case_and_space_insensitive(monkeypatch, value):
    monkeypatch.setenv("TELEGRAM_TRANSCRIBE", value)
    assert transcription.transcribe_mode() == value.strip().lower()


def test_transcribe_mode_rejects_unknown_value(monkeypatch):
    monkeypatch.setenv("TELEGRAM_TRANSCRIBE", "sometimes")
    with pytest.raises(SystemExit):
        transcription.transcribe_mode()


def test_default_engine_defaults_to_groq(monkeypatch):
    monkeypatch.delenv("TELEGRAM_TRANSCRIBE_ENGINE", raising=False)
    assert transcription.default_engine() == "groq"


def test_default_engine_accepts_telegram(monkeypatch):
    monkeypatch.setenv("TELEGRAM_TRANSCRIBE_ENGINE", "telegram")
    assert transcription.default_engine() == "telegram"


def test_default_engine_rejects_unknown_value(monkeypatch):
    monkeypatch.setenv("TELEGRAM_TRANSCRIBE_ENGINE", "whisper-local")
    with pytest.raises(SystemExit):
        transcription.default_engine()


def test_validate_transcription_config_raises_on_bad_mode(monkeypatch):
    monkeypatch.setenv("TELEGRAM_TRANSCRIBE", "always")
    with pytest.raises(SystemExit):
        transcription.validate_transcription_config()


# ---------------------------------------------------------------------------
# SQLite cache
# ---------------------------------------------------------------------------


def test_cache_miss_returns_none(transcript_cache_dir):
    assert transcription.get_cached_transcript(1, 2) is None


def test_cache_round_trip(transcript_cache_dir):
    transcription.save_transcript(1, 2, "groq", "hello world", duration=23, lang="ru")
    cached = transcription.get_cached_transcript(1, 2)
    assert cached["text"] == "hello world"
    assert cached["source"] == "groq"
    assert cached["duration"] == 23
    assert cached["lang"] == "ru"
    assert cached["created_at"]


def test_cache_upsert_overwrites_previous_entry(transcript_cache_dir):
    transcription.save_transcript(1, 2, "telegram", "first pass")
    transcription.save_transcript(1, 2, "groq", "second pass")
    cached = transcription.get_cached_transcript(1, 2)
    assert cached["text"] == "second pass"
    assert cached["source"] == "groq"


def test_cache_keyed_by_chat_and_message_independently(transcript_cache_dir):
    transcription.save_transcript(1, 100, "groq", "chat one")
    transcription.save_transcript(2, 100, "groq", "chat two")
    assert transcription.get_cached_transcript(1, 100)["text"] == "chat one"
    assert transcription.get_cached_transcript(2, 100)["text"] == "chat two"
    assert transcription.get_cached_transcript(1, 999) is None


def test_cache_pinned_to_an_engine_never_serves_the_other_engines_text(transcript_cache_dir):
    """The whole point of choosing groq is that the native engine drops the
    recording's last segment. A telegram transcript answering a groq request
    would hand back that truncated text with no way to tell."""
    transcription.save_transcript(1, 2, "telegram", "truncated tail")
    assert transcription.get_cached_transcript(1, 2, source="groq") is None
    assert transcription.get_cached_transcript(1, 2, source="telegram")["text"] == (
        "truncated tail"
    )


def test_cache_keeps_both_engines_side_by_side(transcript_cache_dir):
    transcription.save_transcript(1, 2, "telegram", "native text")
    transcription.save_transcript(1, 2, "groq", "groq text")
    assert transcription.get_cached_transcript(1, 2, source="telegram")["text"] == "native text"
    assert transcription.get_cached_transcript(1, 2, source="groq")["text"] == "groq text"


def test_legacy_cache_keyed_without_engine_is_migrated_in_place(transcript_cache_dir):
    """Builds before the fix keyed on (chat_id, message_id) alone. Rows must
    survive the rebuild, and the pinned lookup must start working on them."""
    import sqlite3

    path = transcription._cache_db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path))
    conn.executescript("""
        CREATE TABLE transcripts (
            chat_id INTEGER NOT NULL,
            message_id INTEGER NOT NULL,
            source TEXT NOT NULL,
            text TEXT NOT NULL,
            duration INTEGER,
            lang TEXT,
            created_at TEXT NOT NULL,
            PRIMARY KEY (chat_id, message_id)
        );
        INSERT INTO transcripts VALUES (1, 2, 'telegram', 'old row', 23, 'ru', '2026-08-20');
        """)
    conn.commit()
    conn.close()

    assert transcription.get_cached_transcript(1, 2, source="telegram")["text"] == "old row"
    assert transcription.get_cached_transcript(1, 2, source="groq") is None
    transcription.save_transcript(1, 2, "groq", "new row")
    assert transcription.get_cached_transcript(1, 2, source="groq")["text"] == "new row"
    assert transcription.get_cached_transcript(1, 2, source="telegram")["text"] == "old row"


@pytest.mark.skipif(os.name == "nt", reason="POSIX permissions only")
def test_cache_file_and_directory_get_restrictive_permissions(transcript_cache_dir):
    transcription.save_transcript(1, 2, "groq", "hi")
    db_path = transcription.cache_dir() / "transcripts.db"
    assert stat.S_IMODE(db_path.stat().st_mode) == 0o600
    assert stat.S_IMODE(transcript_cache_dir.stat().st_mode) == 0o700


# ---------------------------------------------------------------------------
# Voice/video-note detection and formatting
# ---------------------------------------------------------------------------


def test_is_transcribable_true_for_voice():
    assert transcription.is_transcribable(_voice_msg())


def test_is_transcribable_true_for_video_note():
    assert transcription.is_transcribable(_voice_msg(voice=None, video_note=SimpleNamespace()))


def test_is_transcribable_false_for_plain_message():
    assert not transcription.is_transcribable(_voice_msg(voice=None, file=None))


def test_voice_duration_reads_file_attribute():
    assert transcription.voice_duration(_voice_msg()) == 23


def test_voice_duration_none_without_file():
    assert transcription.voice_duration(_voice_msg(file=None)) is None


@pytest.mark.parametrize(
    "seconds,expected",
    [(0, "0:00"), (23, "0:23"), (83, "1:23"), (3661, "1:01:01"), (None, "?:??")],
)
def test_format_duration(seconds, expected):
    assert transcription.format_duration(seconds) == expected


# ---------------------------------------------------------------------------
# Batch budget
# ---------------------------------------------------------------------------


def test_budget_reads_defaults_from_env(monkeypatch):
    monkeypatch.setenv("TELEGRAM_TRANSCRIBE_MAX_VOICES", "2")
    monkeypatch.setenv("TELEGRAM_TRANSCRIBE_MAX_SECONDS", "60")
    budget = transcription.TranscribeBudget()
    assert budget.max_voices == 2
    assert budget.max_seconds == 60


def test_budget_voice_count_cap():
    budget = transcription.TranscribeBudget(max_voices=2, max_seconds=10_000)
    assert budget.can_afford(10)
    budget.charge(10)
    assert budget.can_afford(10)
    budget.charge(10)
    assert not budget.can_afford(1)


def test_budget_seconds_cap():
    budget = transcription.TranscribeBudget(max_voices=10, max_seconds=50)
    assert budget.can_afford(40)
    budget.charge(40)
    assert not budget.can_afford(20)  # 40 + 20 > 50
    assert budget.can_afford(10)  # 40 + 10 <= 50


# ---------------------------------------------------------------------------
# voice_attachment_info / render_voice_text
# ---------------------------------------------------------------------------


def test_voice_attachment_info_none_for_non_voice_message():
    msg = SimpleNamespace(id=1, voice=None, video_note=None, file=None)
    assert transcription.voice_attachment_info(msg, chat_id=1) is None


def test_voice_attachment_info_shows_duration_only_without_chat_id(monkeypatch):
    monkeypatch.setenv("TELEGRAM_TRANSCRIBE", "on-demand")
    info = transcription.voice_attachment_info(_voice_msg(), chat_id=None)
    assert info == {
        "duration": 23,
        "transcript": None,
        "transcript_source": None,
        "transcript_status": None,
    }


def test_voice_attachment_info_disabled_when_mode_off(monkeypatch, transcript_cache_dir):
    monkeypatch.setenv("TELEGRAM_TRANSCRIBE", "off")
    transcription.save_transcript(1, 1, "groq", "should not surface")
    info = transcription.voice_attachment_info(_voice_msg(id=1), chat_id=1)
    assert info["transcript_status"] is None
    assert info["transcript"] is None
    assert info["duration"] == 23  # duration is free, shown regardless of the toggle


def test_voice_attachment_info_cache_hit_is_ready(monkeypatch, transcript_cache_dir):
    monkeypatch.setenv("TELEGRAM_TRANSCRIBE", "on-demand")
    transcription.save_transcript(1, 1, "groq", "hello", duration=23)
    info = transcription.voice_attachment_info(_voice_msg(id=1), chat_id=1)
    assert info["transcript_status"] == "ready"
    assert info["transcript"] == "hello"
    assert info["transcript_source"] == "groq"


def test_voice_attachment_info_cache_miss_is_pending(monkeypatch, transcript_cache_dir):
    monkeypatch.setenv("TELEGRAM_TRANSCRIBE", "on-demand")
    info = transcription.voice_attachment_info(_voice_msg(id=99), chat_id=1)
    assert info["transcript_status"] == "pending"
    assert info["transcript"] is None


def test_render_voice_text_ready_marks_source_and_not_verbatim():
    info = {
        "duration": 23,
        "transcript": "hi there",
        "transcript_source": "groq",
        "transcript_status": "ready",
    }
    assert (
        transcription.render_voice_text(info)
        == "voice 0:23 | transcript (groq, not verbatim): hi there"
    )


def test_render_voice_text_pending():
    info = {
        "duration": 23,
        "transcript": None,
        "transcript_source": None,
        "transcript_status": "pending",
    }
    assert transcription.render_voice_text(info) == "voice 0:23 | transcript pending"


def test_render_voice_text_disabled_shows_duration_only():
    info = {
        "duration": 23,
        "transcript": None,
        "transcript_source": None,
        "transcript_status": None,
    }
    assert transcription.render_voice_text(info) == "voice 0:23"


# ---------------------------------------------------------------------------
# Telegram engine: a pending result is waited for as updateTranscribedAudio
# ---------------------------------------------------------------------------


def _pending(transcription_id=1):
    return SimpleNamespace(pending=True, text=None, transcription_id=transcription_id)


def _ready(text="done"):
    return SimpleNamespace(pending=False, text=text, transcription_id=1)


def _update(transcription_id, text, pending=False):
    return types.UpdateTranscribedAudio(
        peer=types.PeerUser(user_id=1),
        msg_id=42,
        transcription_id=transcription_id,
        text=text,
        pending=pending or None,
    )


class _FakeTelegramClient:
    """Answers each TranscribeAudioRequest from ``responses``.

    ``updates`` maps a 1-based request number to updateTranscribedAudio objects
    that reach the handlers *before* that reply returns; ``emit_soon`` delivers
    one while the call is waiting.
    """

    def __init__(self, responses, updates=None):
        self._responses = list(responses)
        self._updates = updates or {}
        self.calls = 0
        self.handlers = []
        self._tasks = []
        self._flood_waited_requests = {}
        self.on_request = None  # runs on each request, before the reply

    # Telethon's _call hands the request to a sender; delegate to the fake's own logic.
    @property
    def _sender(self):
        return SimpleNamespace(send=lambda request, **kwargs: self(request))

    async def _call(self, sender, request, **kwargs):
        return await sender.send(request)

    def add_event_handler(self, callback, event=None):
        self.handlers.append((callback, event))

    def remove_event_handler(self, callback, event=None):
        # Like Telethon: only handlers registered for this event type are removed.
        self.handlers = [
            h
            for h in self.handlers
            if not (h[0] is callback and (event is None or type(h[1]) is type(event)))
        ]

    async def emit(self, update):
        for callback, event in list(self.handlers):
            if isinstance(update, event.types):
                await callback(update)

    def emit_soon(self, update, delay=0.01):
        async def _later():
            await asyncio.sleep(delay)
            await self.emit(update)

        self._tasks.append(asyncio.ensure_future(_later()))

    async def get_input_entity(self, entity):
        return "peer"

    async def __call__(self, request):
        self.calls += 1
        if self.on_request is not None:
            self.on_request()
        for update in self._updates.get(self.calls, []):
            await self.emit(update)
        resp = self._responses.pop(0)
        if isinstance(resp, Exception):
            raise resp
        return resp


async def _via_telegram(client, message_id=42):
    return await transcription._transcribe_via_telegram(
        client, object(), SimpleNamespace(id=message_id)
    )


@pytest.fixture
def short_wait(monkeypatch):
    """Do not wait half a minute for an update that the test never sends."""
    monkeypatch.setattr(transcription, "_UPDATE_WAIT_SECONDS", 0.05)


@pytest.fixture
def premium(monkeypatch):
    monkeypatch.setattr(transcription, "account_is_premium", _async_return(True))


@pytest.mark.asyncio
async def test_transcribe_via_telegram_first_call_ready_needs_no_wait(premium):
    client = _FakeTelegramClient([_ready("instant")])

    result = await _via_telegram(client)

    assert result == {"status": "ok", "text": "instant"}
    assert client.calls == 1
    assert client.handlers == []


@pytest.mark.asyncio
async def test_transcribe_via_telegram_waits_for_the_final_update(premium):
    client = _FakeTelegramClient([_pending()])
    client.emit_soon(_update(1, "full text, no dropped tail"))

    result = await _via_telegram(client)

    assert result == {"status": "ok", "text": "full text, no dropped tail"}
    assert client.calls == 1  # no second request when the update arrives
    assert client.handlers == []


@pytest.mark.asyncio
async def test_transcribe_via_telegram_keeps_an_update_that_beats_the_reply(premium):
    client = _FakeTelegramClient([_pending()], updates={1: [_update(1, "early")]})

    result = await _via_telegram(client)

    assert result == {"status": "ok", "text": "early"}
    assert client.calls == 1


@pytest.mark.asyncio
async def test_transcribe_via_telegram_ignores_intermediate_updates(premium):
    client = _FakeTelegramClient([_pending()])
    client.emit_soon(_update(1, "full text but", pending=True), delay=0.01)
    client.emit_soon(_update(1, "full text but not yet", pending=True), delay=0.02)
    client.emit_soon(_update(1, "full text, final"), delay=0.05)

    result = await _via_telegram(client)

    assert result == {"status": "ok", "text": "full text, final"}
    assert client.calls == 1


@pytest.mark.asyncio
async def test_transcribe_via_telegram_never_returns_intermediate_text(premium, short_wait):
    client = _FakeTelegramClient([_pending(), _pending()], updates={1: [_update(1, "half", True)]})

    result = await _via_telegram(client)

    assert result == {"status": "pending"}


@pytest.mark.asyncio
async def test_transcribe_via_telegram_ignores_another_transcription(premium, short_wait):
    client = _FakeTelegramClient([_pending(1), _pending(1)], updates={1: [_update(2, "not mine")]})

    result = await _via_telegram(client)

    assert result == {"status": "pending"}
    assert client.calls == 2


@pytest.mark.asyncio
async def test_transcribe_via_telegram_asks_once_more_when_no_update_arrives(premium, short_wait):
    client = _FakeTelegramClient([_pending(), _ready("second ask")])

    result = await _via_telegram(client)

    assert result == {"status": "ok", "text": "second ask"}
    assert client.calls == 2
    assert client.handlers == []


@pytest.mark.asyncio
async def test_transcribe_via_telegram_degrades_to_pending_after_one_extra_request(
    premium, short_wait, transcript_cache_dir
):
    client = _FakeTelegramClient([_pending()] * 10)

    result = await transcription.transcribe_cached(
        client, object(), SimpleNamespace(id=42), "telegram", chat_id=7
    )

    assert result["status"] == "pending"  # honest degradation, not a crash
    assert client.calls == 2  # never a polling loop
    assert transcription.get_cached_transcript(7, 42) is None


@pytest.mark.asyncio
async def test_transcribe_via_telegram_takes_a_late_update_during_the_second_request(
    premium, short_wait
):
    client = _FakeTelegramClient([_pending(), _pending()], updates={2: [_update(1, "just in")]})

    result = await _via_telegram(client)

    assert result == {"status": "ok", "text": "just in"}


@pytest.mark.asyncio
async def test_transcribe_via_telegram_second_request_error_is_reported(premium, short_wait):
    failure = RuntimeError("boom")
    client = _FakeTelegramClient([_pending(), failure])

    result = await _via_telegram(client)

    assert result["status"] == "error"
    assert result["exception"] is failure
    assert client.handlers == []


@pytest.mark.asyncio
async def test_transcribe_via_telegram_keeps_an_update_when_the_second_request_fails(
    premium, short_wait
):
    client = _FakeTelegramClient(
        [_pending(), RuntimeError("boom")], updates={2: [_update(1, "arrived anyway")]}
    )

    result = await _via_telegram(client)

    assert result == {"status": "ok", "text": "arrived anyway"}


@pytest.mark.asyncio
async def test_transcribe_via_telegram_takes_an_update_for_the_restarted_transcription(
    premium, short_wait
):
    client = _FakeTelegramClient(
        [_pending(1), _pending(2)], updates={2: [_update(2, "restarted")]}
    )

    result = await _via_telegram(client)

    assert result == {"status": "ok", "text": "restarted"}


@pytest.mark.asyncio
async def test_transcribe_via_telegram_second_request_is_not_mapped_to_premium(
    monkeypatch, premium, short_wait
):
    monkeypatch.setattr(transcription, "is_premium_rpc_error", lambda e: True)
    client = _FakeTelegramClient([_pending(), RuntimeError("PREMIUM_ACCOUNT_REQUIRED")])

    result = await _via_telegram(client)

    assert result["status"] == "error"


@pytest.mark.asyncio
async def test_transcribe_via_telegram_removes_the_handler_when_the_request_fails(premium):
    client = _FakeTelegramClient([RuntimeError("boom")])

    result = await _via_telegram(client)

    assert result["status"] == "error"
    assert client.handlers == []


@pytest.mark.asyncio
async def test_transcribe_via_telegram_removes_the_handler_when_cancelled_while_waiting(premium):
    client = _FakeTelegramClient([_pending()])
    task = asyncio.ensure_future(_via_telegram(client))
    for _ in range(5):
        await asyncio.sleep(0)
    assert len(client.handlers) == 1  # waiting for the update

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert client.handlers == []


@pytest.mark.asyncio
async def test_transcribe_via_telegram_concurrent_calls_get_their_own_text(premium):
    client = _FakeTelegramClient([_pending(1), _pending(2)])
    first = asyncio.ensure_future(_via_telegram(client, message_id=10))
    second = asyncio.ensure_future(_via_telegram(client, message_id=20))
    for _ in range(5):
        await asyncio.sleep(0)
    assert len(client.handlers) == 2
    await client.emit(_update(2, "text two"))
    await client.emit(_update(1, "text one"))

    assert await first == {"status": "ok", "text": "text one"}
    assert await second == {"status": "ok", "text": "text two"}
    assert client.calls == 2
    assert client.handlers == []


@pytest.mark.asyncio
async def test_transcribe_via_telegram_requires_premium(monkeypatch):
    monkeypatch.setattr(transcription, "account_is_premium", _async_return(False))
    client = _FakeTelegramClient([])

    result = await transcription._transcribe_via_telegram(client, object(), SimpleNamespace(id=1))

    assert result == {"status": "premium_required"}
    assert client.calls == 0  # never even attempted the RPC


@pytest.mark.asyncio
async def test_transcribe_via_telegram_rpc_error_maps_to_premium_required(monkeypatch):
    monkeypatch.setattr(transcription, "account_is_premium", _async_return(True))
    monkeypatch.setattr(transcription, "is_premium_rpc_error", lambda e: True)
    client = _FakeTelegramClient([RuntimeError("PREMIUM_ACCOUNT_REQUIRED")])

    result = await transcription._transcribe_via_telegram(client, object(), SimpleNamespace(id=1))

    assert result == {"status": "premium_required"}


# ---------------------------------------------------------------------------
# Telegram engine: every request takes a slot of the "transcribe" floodgate category
# ---------------------------------------------------------------------------


@pytest.fixture
def account_label():
    """Run the test as a call made through ``with_account`` for account "acc"."""
    token = runtime._CURRENT_ACCOUNT.set("acc")
    yield "acc"
    runtime._CURRENT_ACCOUNT.reset(token)


def _fill_transcribe_window(label, count=9):
    for _ in range(count):
        assert not runtime.try_floodgate_budget_admission(label, "transcribe")


def test_transcribe_category_is_nine_per_32_seconds(account_label):
    gate, _ = runtime._floodgate()
    gate.try_acquire(account_label, "transcribe")

    spec = gate.snapshot(account_label)["categories"]["transcribe"]

    assert (spec["max_calls"], spec["window_sec"]) == (9, 32.0)


def test_transcribe_category_is_independent_of_other_categories(account_label):
    _fill_transcribe_window(account_label)
    assert runtime.try_floodgate_budget_admission(account_label, "transcribe")

    assert not runtime.try_floodgate_budget_admission(account_label, "default")
    assert not runtime.try_floodgate_budget_admission(account_label, "history")


def test_other_categories_do_not_block_transcribe(account_label):
    gate, _ = runtime._floodgate()
    for _ in range(30):  # far past the history and default windows
        gate.try_acquire(account_label, "history")
        gate.try_acquire(account_label, "default")
    assert gate.try_acquire(account_label, "history") > 0

    assert not runtime.try_floodgate_budget_admission(account_label, "transcribe")


@pytest.mark.asyncio
async def test_transcribe_via_telegram_tenth_request_in_the_window_is_refused(
    monkeypatch, account_label
):
    monkeypatch.setattr(transcription, "account_is_premium", _async_return(True))
    client = _FakeTelegramClient([_ready("t")] * 20)

    results = [
        await transcription._transcribe_via_telegram(client, object(), SimpleNamespace(id=i))
        for i in range(10)
    ]

    assert [r["status"] for r in results] == ["ok"] * 9 + ["error"]
    assert client.calls == 9  # the refused request never left
    refused = results[-1]
    assert isinstance(refused["exception"], TelegramRateLimitedError)
    assert refused["exception"].category == "transcribe"
    assert refused["exception"].retry_after_sec > 0
    assert "rate limit" in refused["error"]


@pytest.mark.asyncio
async def test_transcribe_via_telegram_window_reopens_with_time(monkeypatch, account_label):
    monkeypatch.setattr(transcription, "account_is_premium", _async_return(True))
    clock = {"now": 1000.0}
    real_gate = runtime.TelegramRateLimitGate
    monkeypatch.setattr(runtime, "_floodgate_gate", None)
    monkeypatch.setattr(
        runtime,
        "TelegramRateLimitGate",
        lambda **kw: real_gate(time_func=lambda: clock["now"], jitter_func=lambda a, b: 0.0, **kw),
    )
    client = _FakeTelegramClient([_ready("t")] * 20)
    _fill_transcribe_window(account_label)
    refused = await transcription._transcribe_via_telegram(client, object(), SimpleNamespace(id=1))
    assert refused["status"] == "error"

    assert refused["exception"].retry_after_sec == 32.0
    clock["now"] += 32.0
    result = await transcription._transcribe_via_telegram(client, object(), SimpleNamespace(id=1))

    assert result["status"] == "ok"
    assert client.calls == 1


@pytest.mark.asyncio
async def test_transcribe_via_telegram_takes_one_slot_per_request(
    monkeypatch, premium, account_label, short_wait
):
    client = _FakeTelegramClient([_pending(), _ready("x")])
    taken = []
    real = runtime.try_floodgate_budget_admission

    def _spy(label, category):
        taken.append((label, category))
        return real(label, category)

    monkeypatch.setattr(transcription, "try_floodgate_budget_admission", _spy)

    result = await _via_telegram(client)

    assert result == {"status": "ok", "text": "x"}
    assert taken == [("acc", "transcribe")] * 2  # the request and the one extra ask
    assert client.calls == 2


@pytest.mark.asyncio
async def test_transcribe_via_telegram_an_update_costs_a_single_slot(premium, account_label):
    client = _FakeTelegramClient([_pending()])
    client.emit_soon(_update(1, "waited"))

    result = await _via_telegram(client)

    assert result == {"status": "ok", "text": "waited"}
    gate, _ = runtime._floodgate()
    assert gate.snapshot(account_label)["categories"]["transcribe"]["used"] == 1


@pytest.mark.asyncio
async def test_transcribe_via_telegram_refused_second_request_stops_without_caching(
    premium, account_label, short_wait, transcript_cache_dir
):
    client = _FakeTelegramClient([_pending()] * 10)
    _fill_transcribe_window(account_label, count=8)  # one slot left: the first request

    result = await _via_telegram(client)

    assert result["status"] == "error"
    assert isinstance(result["exception"], TelegramRateLimitedError)
    assert result["exception"].category == "transcribe"
    assert client.calls == 1  # the second request never left
    assert client.handlers == []
    cached = await transcription.transcribe_cached(
        client, object(), SimpleNamespace(id=42), "telegram", chat_id=7
    )
    assert cached["status"] == "error"
    assert transcription.get_cached_transcript(7, 42) is None


@pytest.mark.asyncio
async def test_transcribe_via_telegram_refused_first_request_installs_no_lasting_handler(
    premium, account_label
):
    client = _FakeTelegramClient([])
    _fill_transcribe_window(account_label)

    result = await _via_telegram(client)

    assert result["status"] == "error"
    assert client.calls == 0
    assert client.handlers == []


@pytest.mark.asyncio
async def test_transcribe_via_telegram_without_account_label_takes_no_slot(monkeypatch, caplog):
    monkeypatch.setattr(transcription, "account_is_premium", _async_return(True))
    client = _FakeTelegramClient([_ready("x")] * 12)

    with caplog.at_level("DEBUG", logger="telegram_mcp"):
        results = [
            await transcription._transcribe_via_telegram(client, object(), SimpleNamespace(id=i))
            for i in range(12)
        ]

    assert [r["status"] for r in results] == ["ok"] * 12  # never metered
    assert "budget check failed" not in caplog.text
    assert caplog.records == []


@pytest.mark.asyncio
async def test_transcribe_via_telegram_takes_no_slot_when_the_floodgate_is_off(
    monkeypatch, account_label
):
    monkeypatch.setenv("TELEGRAM_FLOODGATE", "0")
    monkeypatch.setattr(transcription, "account_is_premium", _async_return(True))
    client = _FakeTelegramClient([_ready("x")] * 12)

    results = [
        await transcription._transcribe_via_telegram(client, object(), SimpleNamespace(id=i))
        for i in range(12)
    ]

    assert [r["status"] for r in results] == ["ok"] * 12


@pytest.mark.asyncio
async def test_transcribe_via_telegram_checks_premium_before_taking_a_slot(
    monkeypatch, account_label
):
    monkeypatch.setattr(transcription, "account_is_premium", _async_return(False))
    client = _FakeTelegramClient([])

    result = await transcription._transcribe_via_telegram(client, object(), SimpleNamespace(id=1))

    assert result == {"status": "premium_required"}
    gate, _ = runtime._floodgate()
    assert gate.snapshot(account_label)["categories"]["transcribe"]["used"] == 0


@pytest.mark.asyncio
async def test_other_engines_do_not_spend_transcribe_slots(monkeypatch, account_label):
    async def _fake_groq(cl, msg):
        return {"status": "ok", "text": "t"}

    monkeypatch.setattr(transcription, "_transcribe_via_groq", _fake_groq)

    for _ in range(12):
        result = await transcription.transcribe(None, None, SimpleNamespace(id=1), "groq")
        assert result["status"] == "ok"

    assert not runtime.try_floodgate_budget_admission(account_label, "transcribe")


# ---------------------------------------------------------------------------
# Groq engine: in-memory download, never touches disk
# ---------------------------------------------------------------------------


class _FakeGroqResponse:
    def __init__(self, payload):
        self._payload = payload

    def raise_for_status(self):
        pass

    def json(self):
        return self._payload


class _FakeHttpxClient:
    def __init__(self, response, capture):
        self._response = response
        self._capture = capture

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def post(self, url, headers=None, data=None, files=None):
        self._capture.append({"url": url, "headers": headers, "data": data, "files": files})
        return self._response


@pytest.mark.asyncio
async def test_transcribe_via_groq_success(monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "test-key")
    calls = []
    response = _FakeGroqResponse({"text": " hello world ", "language": "ru"})
    monkeypatch.setattr(
        transcription.httpx, "AsyncClient", lambda **kw: _FakeHttpxClient(response, calls)
    )

    msg = _voice_msg()

    async def _download_media(m, file=None):
        assert m is msg
        assert file is bytes  # in-memory download, no disk path
        return b"raw-audio-bytes"

    client = SimpleNamespace(download_media=_download_media)

    result = await transcription._transcribe_via_groq(client, msg)

    assert result == {"status": "ok", "text": "hello world", "lang": "ru"}
    assert calls[0]["headers"]["Authorization"] == "Bearer test-key"
    assert calls[0]["files"]["file"][0] == "voice.ogg"
    assert calls[0]["data"]["model"] == transcription.GROQ_MODEL


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "ext_in,expected_filename",
    [
        (".oga", "voice.ogg"),
        ("oga", "voice.ogg"),
        (".ogg", "voice.ogg"),
        (".mp3", "voice.mp3"),
        (".wav", "voice.wav"),
        (None, "voice.ogg"),
    ],
)
async def test_transcribe_via_groq_normalizes_audio_file_extension(
    monkeypatch, ext_in, expected_filename
):
    """Groq API audio transcription only accepts [flac mp3 mp4 mpeg mpga m4a ogg opus wav webm].
    Telegram voice notes arrive as .oga, which Groq rejects with 400
    unsupported_audio_format.
    Naming the upload as .ogg satisfies Groq while preserving the identical
    audio content (issue #219).
    """
    monkeypatch.setenv("GROQ_API_KEY", "test-key")
    calls = []
    response = _FakeGroqResponse({"text": "ok", "language": "en"})
    monkeypatch.setattr(
        transcription.httpx, "AsyncClient", lambda **kw: _FakeHttpxClient(response, calls)
    )

    file_obj = (
        SimpleNamespace(duration=10, ext=ext_in, mime_type="audio/ogg")
        if ext_in is not None
        else None
    )
    msg = _voice_msg(file=file_obj)

    async def _download_media(m, file=None):
        return b"audio-bytes"

    client = SimpleNamespace(download_media=_download_media)
    result = await transcription._transcribe_via_groq(client, msg)

    assert result["status"] == "ok"
    assert calls[0]["files"]["file"][0] == expected_filename


@pytest.mark.asyncio
async def test_transcribe_via_groq_requires_api_key(monkeypatch):
    monkeypatch.delenv("GROQ_API_KEY", raising=False)

    result = await transcription._transcribe_via_groq(SimpleNamespace(), _voice_msg())

    assert result["status"] == "error"
    assert "GROQ_API_KEY" in result["error"]


@pytest.mark.asyncio
async def test_transcribe_via_groq_empty_download_is_error(monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "k")

    async def _download_media(m, file=None):
        return b""

    client = SimpleNamespace(download_media=_download_media)
    result = await transcription._transcribe_via_groq(client, _voice_msg())

    assert result["status"] == "error"


@pytest.mark.asyncio
async def test_transcribe_via_groq_empty_transcript_is_error(monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "test-key")
    response = _FakeGroqResponse({"text": "", "language": "ru"})
    monkeypatch.setattr(
        transcription.httpx, "AsyncClient", lambda **kw: _FakeHttpxClient(response, [])
    )

    async def _download_media(m, file=None):
        return b"raw-audio-bytes"

    client = SimpleNamespace(download_media=_download_media)
    result = await transcription._transcribe_via_groq(client, _voice_msg())

    assert result["status"] == "error"


# ---------------------------------------------------------------------------
# transcribe() dispatcher
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_transcribe_dispatches_to_telegram_engine(monkeypatch):
    monkeypatch.setattr(
        transcription, "_transcribe_via_telegram", _async_return({"status": "ok", "text": "tg"})
    )
    result = await transcription.transcribe(None, None, None, "telegram")
    assert result["text"] == "tg"


@pytest.mark.asyncio
async def test_transcribe_dispatches_to_groq_engine(monkeypatch):
    monkeypatch.setattr(
        transcription, "_transcribe_via_groq", _async_return({"status": "ok", "text": "groq"})
    )
    result = await transcription.transcribe(None, None, None, "groq")
    assert result["text"] == "groq"


@pytest.mark.asyncio
async def test_transcribe_unknown_engine_is_an_error():
    result = await transcription.transcribe(None, None, None, "bogus")
    assert result["status"] == "error"


# ---------------------------------------------------------------------------
# Batch prefetch (mode="auto")
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_prefetch_is_noop_outside_auto_mode(monkeypatch, transcript_cache_dir):
    monkeypatch.setenv("TELEGRAM_TRANSCRIBE", "on-demand")
    monkeypatch.setattr(transcription, "transcribe", _async_return({"status": "ok", "text": "x"}))

    await transcription.prefetch_transcripts(None, None, 1, [_voice_msg(id=1)])

    assert transcription.get_cached_transcript(1, 1) is None


@pytest.mark.asyncio
async def test_prefetch_fills_cache_up_to_voice_budget(monkeypatch, transcript_cache_dir):
    monkeypatch.setenv("TELEGRAM_TRANSCRIBE", "auto")
    monkeypatch.setenv("TELEGRAM_TRANSCRIBE_MAX_VOICES", "1")
    monkeypatch.setenv("TELEGRAM_TRANSCRIBE_MAX_SECONDS", "1000")

    calls = []

    async def _fake_transcribe(cl, entity, msg, engine):
        calls.append(msg.id)
        return {"status": "ok", "text": f"text-{msg.id}", "lang": "ru"}

    monkeypatch.setattr(transcription, "transcribe", _fake_transcribe)

    await transcription.prefetch_transcripts(None, None, 7, [_voice_msg(id=1), _voice_msg(id=2)])

    assert calls == [1]  # budget exhausted after the first voice message
    assert transcription.get_cached_transcript(7, 1)["text"] == "text-1"
    assert transcription.get_cached_transcript(7, 2) is None  # left for next explicit call


@pytest.mark.asyncio
async def test_prefetch_caches_the_text_that_arrives_as_an_update(
    monkeypatch, premium, transcript_cache_dir
):
    monkeypatch.setenv("TELEGRAM_TRANSCRIBE", "auto")
    monkeypatch.setenv("TELEGRAM_TRANSCRIBE_ENGINE", "telegram")
    client = _FakeTelegramClient([_pending()])
    client.emit_soon(_update(1, "from the update"))

    await transcription.prefetch_transcripts(client, object(), 7, [_voice_msg(id=42)])

    cached = transcription.get_cached_transcript(7, 42)
    assert cached["text"] == "from the update"
    assert client.calls == 1
    assert client.handlers == []


@pytest.mark.asyncio
async def test_prefetch_skips_cached_and_already_texted_messages(
    monkeypatch, transcript_cache_dir
):
    monkeypatch.setenv("TELEGRAM_TRANSCRIBE", "auto")
    transcription.save_transcript(7, 1, "telegram", "already have it")
    calls = []

    async def _fake_transcribe(cl, entity, msg, engine):
        calls.append(msg.id)
        return {"status": "ok", "text": "new"}

    monkeypatch.setattr(transcription, "transcribe", _fake_transcribe)

    messages = [_voice_msg(id=1), _voice_msg(id=2, message="already has text")]
    await transcription.prefetch_transcripts(None, None, 7, messages)

    assert calls == []


@pytest.mark.asyncio
async def test_prefetch_swallows_engine_errors_without_raising(monkeypatch, transcript_cache_dir):
    monkeypatch.setenv("TELEGRAM_TRANSCRIBE", "auto")

    async def _boom(cl, entity, msg, engine):
        raise RuntimeError("network down")

    monkeypatch.setattr(transcription, "transcribe", _boom)

    await transcription.prefetch_transcripts(None, None, 7, [_voice_msg(id=5)])  # must not raise

    assert transcription.get_cached_transcript(7, 5) is None


@pytest.mark.asyncio
async def test_prefetch_does_not_cache_pending_results(monkeypatch, transcript_cache_dir):
    monkeypatch.setenv("TELEGRAM_TRANSCRIBE", "auto")
    monkeypatch.setattr(transcription, "transcribe", _async_return({"status": "pending"}))

    await transcription.prefetch_transcripts(None, None, 7, [_voice_msg(id=5)])

    assert transcription.get_cached_transcript(7, 5) is None


@pytest.mark.asyncio
async def test_prefetch_stops_after_the_first_floodgate_refusal(monkeypatch, transcript_cache_dir):
    monkeypatch.setenv("TELEGRAM_TRANSCRIBE", "auto")
    calls = []

    async def _paced(cl, entity, msg, engine):
        calls.append(msg.id)
        if msg.id == 2:
            return {
                "status": "error",
                "error": "local rate limit for native transcription",
                "exception": TelegramRateLimitedError("acc", "transcribe", 12.0),
            }
        return {"status": "ok", "text": f"t{msg.id}"}

    monkeypatch.setattr(transcription, "transcribe", _paced)
    messages = [_voice_msg(id=i) for i in (1, 2, 3, 4)]

    await transcription.prefetch_transcripts(None, None, 7, messages)  # must not raise

    assert calls == [1, 2]  # 3 and 4 are not touched
    assert transcription.get_cached_transcript(7, 1)["text"] == "t1"
    assert transcription.get_cached_transcript(7, 2) is None
    assert transcription.get_cached_transcript(7, 3) is None


@pytest.mark.asyncio
async def test_prefetch_keeps_going_after_an_ordinary_error(monkeypatch, transcript_cache_dir):
    monkeypatch.setenv("TELEGRAM_TRANSCRIBE", "auto")
    calls = []

    async def _flaky(cl, entity, msg, engine):
        calls.append(msg.id)
        if msg.id == 1:
            return {"status": "error", "error": "boom", "exception": RuntimeError("boom")}
        return {"status": "ok", "text": "fine"}

    monkeypatch.setattr(transcription, "transcribe", _flaky)

    await transcription.prefetch_transcripts(None, None, 7, [_voice_msg(id=1), _voice_msg(id=2)])

    assert calls == [1, 2]


# ---------------------------------------------------------------------------
# Prefetch is bounded by the time left for the tool call
# ---------------------------------------------------------------------------


@pytest.fixture
def tool_deadline(monkeypatch):
    """Context manager: the running call has ``seconds`` before its tool timeout.

    The deadline is set and reset inside the test's own context, as the MCP handler does.
    The margin kept for the rest of the tool is dropped to zero.
    """
    monkeypatch.setattr(transcription, "_PREFETCH_TOOL_MARGIN_SECONDS", 0.0)

    @contextmanager
    def _deadline(seconds):
        token = runtime._TOOL_DEADLINE.set(asyncio.get_running_loop().time() + seconds)
        try:
            yield
        finally:
            runtime._TOOL_DEADLINE.reset(token)

    return _deadline


@pytest.fixture
def jump_clock(monkeypatch):
    """Move the event loop's clock forward, as if ``seconds`` had gone by.

    The deadline tests must not depend on how fast the machine is: the first use of the
    transcript cache (creating the SQLite file) alone can take over a second on a slow disk.
    So the tests give the call a far deadline and let the fake engine run it out at the
    point under test. Timers already scheduled are due at once, as after a real wait.
    """

    def _jump(seconds):
        loop = asyncio.get_running_loop()
        before = loop.time
        monkeypatch.setattr(loop, "time", lambda: before() + seconds)

    return _jump


_PAST_THE_DEADLINE = 61  # the tests set a 60 s deadline
# Only stops a test that hangs. It has to be longer than the jump above, which makes every
# timer due that is set for less than that.
_SAFETY_NET = 120


def _hanging_after(calls, ready=(), on_hang=None):
    """An engine that answers the ids in ``ready`` and waits forever on any other.

    ``on_hang`` runs just before the wait, with the engine already under the deadline.
    """

    async def _engine(cl, entity, msg, engine):
        calls.append(msg.id)
        if msg.id in ready:
            return {"status": "ok", "text": f"t{msg.id}"}
        if on_hang is not None:
            on_hang()
        await asyncio.Event().wait()

    return _engine


def _assert_nothing_left_behind():
    assert transcription._INFLIGHT_LOCKS == {}


@pytest.mark.asyncio
async def test_prefetch_stops_at_the_tool_deadline_and_leaves_the_rest_pending(
    monkeypatch, transcript_cache_dir, tool_deadline, jump_clock
):
    monkeypatch.setenv("TELEGRAM_TRANSCRIBE", "auto")
    calls = []
    hang = _hanging_after(calls, on_hang=lambda: jump_clock(_PAST_THE_DEADLINE))
    monkeypatch.setattr(transcription, "transcribe", hang)

    with tool_deadline(60):
        await asyncio.wait_for(
            transcription.prefetch_transcripts(
                None, None, 7, [_voice_msg(id=1), _voice_msg(id=2)]
            ),
            timeout=_SAFETY_NET,
        )

    assert calls == [1]  # the second recording was never started
    assert transcription.get_cached_transcript(7, 1) is None
    _assert_nothing_left_behind()


@pytest.mark.asyncio
async def test_prefetch_keeps_what_finished_before_the_deadline(
    monkeypatch, transcript_cache_dir, tool_deadline, jump_clock
):
    monkeypatch.setenv("TELEGRAM_TRANSCRIBE", "auto")
    calls = []
    hang = _hanging_after(calls, ready={1}, on_hang=lambda: jump_clock(_PAST_THE_DEADLINE))
    monkeypatch.setattr(transcription, "transcribe", hang)
    messages = [_voice_msg(id=i) for i in (1, 2, 3)]

    with tool_deadline(60):
        await asyncio.wait_for(
            transcription.prefetch_transcripts(None, None, 7, messages), timeout=_SAFETY_NET
        )

    assert calls == [1, 2]  # 2 timed out, 3 was not touched
    assert transcription.get_cached_transcript(7, 1)["text"] == "t1"
    assert transcription.get_cached_transcript(7, 2) is None
    assert transcription.get_cached_transcript(7, 3) is None
    _assert_nothing_left_behind()


@pytest.mark.asyncio
async def test_prefetch_starts_nothing_when_the_deadline_has_passed(
    monkeypatch, transcript_cache_dir, tool_deadline
):
    monkeypatch.setenv("TELEGRAM_TRANSCRIBE", "auto")
    calls = []
    monkeypatch.setattr(transcription, "transcribe", _hanging_after(calls, ready={1}))

    with tool_deadline(-1):
        await transcription.prefetch_transcripts(None, None, 7, [_voice_msg(id=1)])

    assert calls == []
    assert transcription.get_cached_transcript(7, 1) is None


@pytest.mark.asyncio
async def test_prefetch_keeps_a_margin_for_the_rest_of_the_tool(monkeypatch, transcript_cache_dir):
    monkeypatch.setenv("TELEGRAM_TRANSCRIBE", "auto")
    calls = []
    monkeypatch.setattr(transcription, "transcribe", _hanging_after(calls, ready={1}))
    token = runtime._TOOL_DEADLINE.set(asyncio.get_running_loop().time() + 4)
    try:  # 4 s left, the margin is 5 s
        await transcription.prefetch_transcripts(None, None, 7, [_voice_msg(id=1)])
    finally:
        runtime._TOOL_DEADLINE.reset(token)

    assert calls == []


@pytest.mark.asyncio
async def test_prefetch_without_a_deadline_is_unbounded(monkeypatch, transcript_cache_dir):
    monkeypatch.setenv("TELEGRAM_TRANSCRIBE", "auto")
    calls = []
    monkeypatch.setattr(transcription, "transcribe", _hanging_after(calls, ready={1, 2}))
    assert runtime.tool_time_left() is None

    await transcription.prefetch_transcripts(None, None, 7, [_voice_msg(id=1), _voice_msg(id=2)])

    assert calls == [1, 2]


@pytest.mark.asyncio
@pytest.mark.parametrize("tool_seconds", [None, 60])
async def test_prefetch_does_not_swallow_an_outer_timeout(
    monkeypatch, transcript_cache_dir, tool_deadline, tool_seconds
):
    monkeypatch.setenv("TELEGRAM_TRANSCRIBE", "auto")
    calls = []

    async def _engine(cl, entity, msg, engine):
        calls.append(msg.id)
        # The outer timeout runs out while the engine is working, not at a wall-clock moment.
        outer.reschedule(asyncio.get_running_loop().time())
        await asyncio.Event().wait()

    monkeypatch.setattr(transcription, "transcribe", _engine)

    with pytest.raises(TimeoutError):
        async with asyncio.timeout(None) as outer:
            if tool_seconds is None:
                await transcription.prefetch_transcripts(None, None, 7, [_voice_msg(id=1)])
            else:  # prefetch has a deadline of its own, still far away
                with tool_deadline(tool_seconds):
                    await transcription.prefetch_transcripts(None, None, 7, [_voice_msg(id=1)])

    assert calls == [1]
    _assert_nothing_left_behind()


@pytest.mark.asyncio
async def test_prefetch_does_not_swallow_a_cancel_before_its_own_deadline(
    monkeypatch, transcript_cache_dir, tool_deadline
):
    monkeypatch.setenv("TELEGRAM_TRANSCRIBE", "auto")
    calls = []
    monkeypatch.setattr(transcription, "transcribe", _hanging_after(calls))
    with tool_deadline(60):
        task = asyncio.ensure_future(
            transcription.prefetch_transcripts(None, None, 7, [_voice_msg(id=1)])
        )
        while not calls:
            await asyncio.sleep(0.01)

        task.cancel()

        with pytest.raises(asyncio.CancelledError):
            await task
    _assert_nothing_left_behind()


@pytest.mark.asyncio
async def test_prefetch_treats_an_engine_timeout_as_an_ordinary_error(
    monkeypatch, transcript_cache_dir, tool_deadline
):
    monkeypatch.setenv("TELEGRAM_TRANSCRIBE", "auto")
    calls = []

    async def _engine(cl, entity, msg, engine):
        calls.append(msg.id)
        if msg.id == 1:
            raise TimeoutError("the engine's own timeout")
        return {"status": "ok", "text": "fine"}

    monkeypatch.setattr(transcription, "transcribe", _engine)

    with tool_deadline(60):
        await transcription.prefetch_transcripts(
            None, None, 7, [_voice_msg(id=1), _voice_msg(id=2)]
        )

    assert calls == [1, 2]


@pytest.mark.asyncio
async def test_prefetch_releases_the_telegram_handler_at_the_deadline(
    monkeypatch, transcript_cache_dir, tool_deadline, premium, jump_clock
):
    monkeypatch.setenv("TELEGRAM_TRANSCRIBE", "auto")
    monkeypatch.setenv("TELEGRAM_TRANSCRIBE_ENGINE", "telegram")
    client = _FakeTelegramClient([_pending(), _pending()])  # no final update ever arrives
    client.on_request = lambda: jump_clock(_PAST_THE_DEADLINE)  # the wait for it runs out

    with tool_deadline(60):
        await asyncio.wait_for(
            transcription.prefetch_transcripts(client, object(), 7, [_voice_msg(id=1)]),
            timeout=_SAFETY_NET,
        )

    assert client.calls == 1
    assert client.handlers == []
    assert transcription.get_cached_transcript(7, 1) is None
    _assert_nothing_left_behind()


# ---------------------------------------------------------------------------
# One paid call per recording
# ---------------------------------------------------------------------------
#
# Reviewed on PR #197: two concurrent callers both missed the cache, both
# downloaded the same audio and both paid Groq for it.


def _counting_engine(counter, text="hello"):
    async def _fake(cl, entity, msg, engine):
        counter["calls"] += 1
        # Long enough for a second caller to reach the same key meanwhile.
        await asyncio.sleep(0.02)
        return {"status": "ok", "text": text, "lang": "en"}

    return _fake


@pytest.mark.asyncio
async def test_concurrent_callers_pay_the_engine_once(transcript_cache_dir, monkeypatch):
    counter = {"calls": 0}
    monkeypatch.setattr(transcription, "transcribe", _counting_engine(counter))
    msg = _voice_msg(id=77)

    results = await asyncio.gather(
        *[
            transcription.transcribe_cached(None, None, msg, "groq", -100, duration=23)
            for _ in range(5)
        ]
    )

    assert counter["calls"] == 1, "each concurrent caller paid the engine separately"
    assert all(r["status"] == "ok" and r["text"] == "hello" for r in results)
    assert sum(1 for r in results if not r["cached"]) == 1
    assert transcription.get_cached_transcript(-100, 77, source="groq")["text"] == "hello"


@pytest.mark.asyncio
async def test_second_caller_after_the_first_finished_is_a_plain_cache_hit(
    transcript_cache_dir, monkeypatch
):
    counter = {"calls": 0}
    monkeypatch.setattr(transcription, "transcribe", _counting_engine(counter))
    msg = _voice_msg(id=78)

    first = await transcription.transcribe_cached(None, None, msg, "groq", -100)
    second = await transcription.transcribe_cached(None, None, msg, "groq", -100)

    assert counter["calls"] == 1
    assert first["cached"] is False and second["cached"] is True


@pytest.mark.asyncio
async def test_dedup_is_keyed_by_engine(transcript_cache_dir, monkeypatch):
    counter = {"calls": 0}
    monkeypatch.setattr(transcription, "transcribe", _counting_engine(counter))
    msg = _voice_msg(id=79)

    await transcription.transcribe_cached(None, None, msg, "groq", -100)
    await transcription.transcribe_cached(None, None, msg, "telegram", -100)

    # A groq request must never be answered with a telegram transcript, so the
    # two engines are two separate paid calls, not one shared one.
    assert counter["calls"] == 2


@pytest.mark.asyncio
async def test_failed_transcription_is_not_cached_and_leaks_no_lock(
    transcript_cache_dir, monkeypatch
):
    async def _failing(cl, entity, msg, engine):
        return {"status": "error", "error": "groq request failed: 503"}

    monkeypatch.setattr(transcription, "transcribe", _failing)
    msg = _voice_msg(id=80)

    result = await transcription.transcribe_cached(None, None, msg, "groq", -100)

    assert result["status"] == "error"
    assert transcription.get_cached_transcript(-100, 80, source="groq") is None
    # The registry must not grow with every message ever attempted.
    assert transcription._INFLIGHT_LOCKS == {}


# ---------------------------------------------------------------------------
# Groq upload ceiling
# ---------------------------------------------------------------------------


def test_groq_limit_defaults_to_the_free_tier(monkeypatch):
    monkeypatch.delenv("TELEGRAM_TRANSCRIBE_GROQ_MAX_MB", raising=False)
    assert transcription.groq_max_upload_bytes() == 25 * 1024 * 1024


@pytest.mark.parametrize("raw", ["", "nonsense", "0", "-4"])
def test_groq_limit_falls_back_on_unusable_values(monkeypatch, raw):
    monkeypatch.setenv("TELEGRAM_TRANSCRIBE_GROQ_MAX_MB", raw)
    assert transcription.groq_max_upload_bytes() == 25 * 1024 * 1024


def test_groq_limit_is_raisable_for_paid_tiers(monkeypatch):
    monkeypatch.setenv("TELEGRAM_TRANSCRIBE_GROQ_MAX_MB", "100")
    assert transcription.groq_max_upload_bytes() == 100 * 1024 * 1024


@pytest.mark.asyncio
async def test_oversized_recording_is_refused_without_downloading(monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "test-key")
    downloads = {"calls": 0}

    async def _download(*args, **kwargs):
        downloads["calls"] += 1
        return b"x"

    cl = SimpleNamespace(download_media=_download)
    msg = _voice_msg(
        file=SimpleNamespace(
            duration=9000, ext=".oga", mime_type="audio/ogg", size=40 * 1024 * 1024
        )
    )

    result = await transcription._transcribe_via_groq(cl, msg)

    assert result["status"] == "error"
    assert result["reason"] == "too_large"
    assert "40.0 MB" in result["error"] and "25 MB" in result["error"]
    assert downloads["calls"] == 0, "paid for a download of a file that cannot be uploaded"


@pytest.mark.asyncio
async def test_oversized_download_is_refused_when_the_size_was_not_declared(monkeypatch):
    """Telegram does not always state a size, and the stated one can be stale."""
    monkeypatch.setenv("GROQ_API_KEY", "test-key")
    monkeypatch.setenv("TELEGRAM_TRANSCRIBE_GROQ_MAX_MB", "1")
    posted = {"calls": 0}

    async def _download(*args, **kwargs):
        return b"0" * (2 * 1024 * 1024)

    def _fail_post(*args, **kwargs):
        posted["calls"] += 1
        raise AssertionError("uploaded a file above the limit")

    monkeypatch.setattr(transcription.httpx, "AsyncClient", _fail_post)
    cl = SimpleNamespace(download_media=_download)
    msg = _voice_msg(file=SimpleNamespace(duration=600, ext=".oga", mime_type="audio/ogg"))

    result = await transcription._transcribe_via_groq(cl, msg)

    assert result["reason"] == "too_large"
    assert posted["calls"] == 0


@pytest.mark.asyncio
async def test_recording_within_the_limit_still_uploads(monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "test-key")
    monkeypatch.setenv("TELEGRAM_TRANSCRIBE_GROQ_MAX_MB", "25")

    async def _download(*args, **kwargs):
        return b"0" * 1024

    class _Resp:
        def raise_for_status(self):
            return None

        def json(self):
            return {"text": " transcribed ", "language": "ru"}

    class _FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, *args, **kwargs):
            return _Resp()

    monkeypatch.setattr(transcription.httpx, "AsyncClient", _FakeClient)
    cl = SimpleNamespace(download_media=_download)
    msg = _voice_msg(
        file=SimpleNamespace(duration=30, ext=".oga", mime_type="audio/ogg", size=1024)
    )

    result = await transcription._transcribe_via_groq(cl, msg)

    assert result == {"status": "ok", "text": "transcribed", "lang": "ru"}


# ---------------------------------------------------------------------------
# Custom engines: openai-compatible (incl. self-hosted Parakeet), local whisper
# ---------------------------------------------------------------------------


def _bytes_client(payload=b"raw-audio-bytes"):
    async def _download_media(m, file=None):
        assert file is bytes
        return payload

    return SimpleNamespace(download_media=_download_media)


@pytest.mark.parametrize("engine", ["openai", "whisper"])
def test_default_engine_accepts_new_engines(monkeypatch, engine):
    monkeypatch.setenv("TELEGRAM_TRANSCRIBE_ENGINE", engine)
    assert transcription.default_engine() == engine


@pytest.mark.parametrize(
    "base,expected",
    [
        ("https://api.openai.com/v1", "https://api.openai.com/v1/audio/transcriptions"),
        ("http://localhost:5092/v1/", "http://localhost:5092/v1/audio/transcriptions"),
        (
            "https://x.example/v1/audio/transcriptions",
            "https://x.example/v1/audio/transcriptions",
        ),
    ],
)
def test_endpoint_accepts_base_or_full_url(base, expected):
    assert transcription._endpoint(base) == expected


@pytest.mark.asyncio
async def test_openai_compatible_keyless_server_with_language_hint(monkeypatch):
    """E.g. a local Parakeet server: no auth, and it assumes English unless
    told otherwise."""
    monkeypatch.setenv("TELEGRAM_TRANSCRIBE_OPENAI_URL", "http://localhost:5092/v1")
    monkeypatch.delenv("TELEGRAM_TRANSCRIBE_OPENAI_API_KEY", raising=False)
    monkeypatch.setenv("TELEGRAM_TRANSCRIBE_LANGUAGE", "NL")
    calls = []
    response = _FakeGroqResponse({"text": " hallo daar ", "language": "nl"})
    monkeypatch.setattr(
        transcription.httpx, "AsyncClient", lambda **kw: _FakeHttpxClient(response, calls)
    )

    result = await transcription.transcribe(_bytes_client(), None, _voice_msg(), "openai")

    assert result == {"status": "ok", "text": "hallo daar", "lang": "nl"}
    assert calls[0]["url"] == "http://localhost:5092/v1/audio/transcriptions"
    assert calls[0]["headers"] == {}
    assert calls[0]["data"]["language"] == "nl"
    assert calls[0]["files"]["file"][0] == "voice.ogg"


@pytest.mark.asyncio
async def test_openai_compatible_oversized_recording_names_its_own_limit(monkeypatch):
    monkeypatch.setenv("TELEGRAM_TRANSCRIBE_OPENAI_URL", "http://localhost:5092/v1")
    monkeypatch.setenv("TELEGRAM_TRANSCRIBE_OPENAI_MAX_MB", "1")
    msg = _voice_msg(
        file=SimpleNamespace(duration=900, ext=".oga", mime_type="audio/ogg", size=3 * 1048576)
    )

    result = await transcription.transcribe(_bytes_client(), None, msg, "openai")

    assert result["reason"] == "too_large"
    assert "OpenAI-compatible" in result["error"]
    assert "TELEGRAM_TRANSCRIBE_OPENAI_MAX_MB" in result["error"]


@pytest.mark.asyncio
async def test_openai_compatible_uses_configured_url_key_and_model(monkeypatch):
    monkeypatch.setenv("TELEGRAM_TRANSCRIBE_OPENAI_URL", "https://api.example.com/v1/")
    monkeypatch.setenv("TELEGRAM_TRANSCRIBE_OPENAI_API_KEY", "sk-test")
    monkeypatch.setenv("TELEGRAM_TRANSCRIBE_OPENAI_MODEL", "gpt-4o-mini-transcribe")
    monkeypatch.delenv("TELEGRAM_TRANSCRIBE_LANGUAGE", raising=False)
    calls = []
    timeouts = []
    response = _FakeGroqResponse({"text": " hi "})

    def _client(**kw):
        timeouts.append(kw.get("timeout"))
        return _FakeHttpxClient(response, calls)

    monkeypatch.setattr(transcription.httpx, "AsyncClient", _client)

    result = await transcription.transcribe(_bytes_client(), None, _voice_msg(), "openai")

    assert result == {"status": "ok", "text": "hi", "lang": None}
    assert calls[0]["url"] == "https://api.example.com/v1/audio/transcriptions"
    assert calls[0]["headers"]["Authorization"] == "Bearer sk-test"
    assert calls[0]["data"] == {"model": "gpt-4o-mini-transcribe", "response_format": "json"}
    assert timeouts == [transcription.HTTP_DEFAULT_TIMEOUT_SECONDS]


@pytest.mark.asyncio
async def test_openai_compatible_without_url_is_config_error_and_skips_download(monkeypatch):
    monkeypatch.delenv("TELEGRAM_TRANSCRIBE_OPENAI_URL", raising=False)

    async def _download(*args, **kwargs):
        raise AssertionError("downloaded audio for an engine that cannot run")

    result = await transcription.transcribe(
        SimpleNamespace(download_media=_download), None, _voice_msg(), "openai"
    )

    assert result["status"] == "error"
    assert "TELEGRAM_TRANSCRIBE_OPENAI_URL" in result["error"]


@pytest.mark.asyncio
async def test_openai_compatible_http_failure_is_error(monkeypatch):
    monkeypatch.setenv("TELEGRAM_TRANSCRIBE_OPENAI_URL", "http://local:8000/v1")

    class _Boom:
        def raise_for_status(self):
            raise RuntimeError("500 Internal Server Error")

    monkeypatch.setattr(
        transcription.httpx, "AsyncClient", lambda **kw: _FakeHttpxClient(_Boom(), [])
    )

    result = await transcription.transcribe(_bytes_client(), None, _voice_msg(), "openai")

    assert result["status"] == "error"
    assert "openai request failed" in result["error"]


def test_engine_config_error(monkeypatch):
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    monkeypatch.delenv("TELEGRAM_TRANSCRIBE_OPENAI_URL", raising=False)
    monkeypatch.setattr(transcription, "whisper_available", lambda: False)

    assert "GROQ_API_KEY" in transcription.engine_config_error("groq")
    assert "TELEGRAM_TRANSCRIBE_OPENAI_URL" in transcription.engine_config_error("openai")
    assert "faster-whisper" in transcription.engine_config_error("whisper")
    assert transcription.engine_config_error("telegram") is None


class _FakeWhisperModel:
    instances = []

    def __init__(self, name, device=None, compute_type=None, download_root=None):
        self.args = (name, device, compute_type, download_root)
        self.calls = []
        _FakeWhisperModel.instances.append(self)

    def transcribe(self, audio, language=None, vad_filter=False):
        self.calls.append({"audio": audio.read(), "language": language})
        segments = (SimpleNamespace(text=t) for t in [" hallo", " wereld "])
        return segments, SimpleNamespace(language="nl")


@pytest.fixture
def fake_whisper(monkeypatch):
    import sys

    _FakeWhisperModel.instances = []
    monkeypatch.setitem(
        sys.modules, "faster_whisper", SimpleNamespace(WhisperModel=_FakeWhisperModel)
    )
    monkeypatch.setattr(transcription, "whisper_available", lambda: True)
    monkeypatch.setattr(transcription, "_WHISPER_MODELS", {})
    monkeypatch.setattr(transcription, "_WHISPER_SEMAPHORE", None)
    return _FakeWhisperModel


@pytest.mark.asyncio
async def test_whisper_transcribes_locally_and_reuses_the_model(monkeypatch, fake_whisper):
    monkeypatch.setenv("TELEGRAM_TRANSCRIBE_WHISPER_MODEL", "large-v3-turbo")
    monkeypatch.setenv("TELEGRAM_TRANSCRIBE_WHISPER_DEVICE", "cpu")
    monkeypatch.setenv("TELEGRAM_TRANSCRIBE_WHISPER_COMPUTE_TYPE", "int8")
    monkeypatch.delenv("TELEGRAM_TRANSCRIBE_WHISPER_MODEL_DIR", raising=False)
    monkeypatch.delenv("TELEGRAM_TRANSCRIBE_LANGUAGE", raising=False)

    def _no_http(**kw):
        raise AssertionError("whisper engine must not make HTTP calls")

    monkeypatch.setattr(transcription.httpx, "AsyncClient", _no_http)

    first = await transcription.transcribe(_bytes_client(b"audio"), None, _voice_msg(), "whisper")
    second = await transcription.transcribe(_bytes_client(b"audio"), None, _voice_msg(), "whisper")

    assert first == {"status": "ok", "text": "hallo wereld", "lang": "nl"}
    assert second["status"] == "ok"
    assert len(fake_whisper.instances) == 1
    model = fake_whisper.instances[0]
    assert model.args == ("large-v3-turbo", "cpu", "int8", None)
    assert model.calls[0] == {"audio": b"audio", "language": None}


@pytest.mark.asyncio
async def test_whisper_passes_language_hint(monkeypatch, fake_whisper):
    monkeypatch.setenv("TELEGRAM_TRANSCRIBE_LANGUAGE", "nl")

    await transcription.transcribe(_bytes_client(), None, _voice_msg(), "whisper")

    assert fake_whisper.instances[0].calls[0]["language"] == "nl"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("runner", "expected"),
    [
        (transcription._run_whisper, "hello world"),
        (
            transcription._run_whisper_segments,
            [
                {"start": 0.0, "end": 1.0, "text": "hello"},
                {"start": 1.0, "end": 2.0, "text": "world"},
            ],
        ),
    ],
)
async def test_whisper_runners_consume_segments_in_worker(monkeypatch, runner, expected):
    import threading

    main_thread = threading.get_ident()
    calls = []

    class Model:
        def transcribe(self, audio, language, vad_filter):
            calls.append((audio.read(), language, vad_filter, threading.get_ident()))

            def segments():
                assert threading.get_ident() != main_thread
                yield SimpleNamespace(start=0, end=1, text=" hello")
                yield SimpleNamespace(start=1, end=2, text=" world ")

            return segments(), SimpleNamespace(language="en")

    monkeypatch.setattr(transcription, "_WHISPER_SEMAPHORE", None)
    monkeypatch.setattr(transcription, "_load_whisper_model", lambda settings: Model())
    result = await transcription._whisper_in_thread(runner, b"audio", (), "en")

    assert result == (expected, "en")
    assert len(calls) == 1
    assert calls[0][:3] == (b"audio", "en", True)
    assert calls[0][3] != main_thread


@pytest.mark.asyncio
async def test_whisper_not_installed_is_error(monkeypatch):
    monkeypatch.setattr(transcription, "whisper_available", lambda: False)

    result = await transcription.transcribe(_bytes_client(), None, _voice_msg(), "whisper")

    assert result["status"] == "error"
    assert "telegram-mcp[whisper]" in result["error"]


@pytest.mark.asyncio
async def test_whisper_inference_failure_is_error(monkeypatch, fake_whisper):
    def _explode(self, audio, language=None, vad_filter=False):
        raise RuntimeError("bad audio")

    monkeypatch.setattr(_FakeWhisperModel, "transcribe", _explode)

    result = await transcription.transcribe(_bytes_client(), None, _voice_msg(), "whisper")

    assert result["status"] == "error"
    assert "bad audio" in result["error"]


def test_default_cache_falls_back_to_a_user_cache_when_cwd_is_unusable(tmp_path, monkeypatch):
    # A server started by an MCP client often has a read-only working directory. A regular
    # file named "data" makes the relative default unusable even for root.
    workdir = tmp_path / "cwd"
    workdir.mkdir()
    (workdir / "data").write_text("not a directory")
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.chdir(workdir)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))  # Path.home() on Windows
    monkeypatch.delenv("TELEGRAM_TRANSCRIPT_CACHE_DIR", raising=False)

    path = transcription.cache_dir()

    assert path == home / ".cache" / "telegram-mcp" / "transcripts"
    assert path.is_dir()


def test_default_cache_stays_in_the_working_directory_when_it_is_writable(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("TELEGRAM_TRANSCRIPT_CACHE_DIR", raising=False)

    assert transcription.cache_dir() == Path("data/transcripts")
    assert (tmp_path / "data" / "transcripts").is_dir()


def test_explicit_cache_dir_that_cannot_be_created_still_fails(tmp_path, monkeypatch):
    blocker = tmp_path / "blocker"
    blocker.write_text("file")
    monkeypatch.setenv("TELEGRAM_TRANSCRIPT_CACHE_DIR", str(blocker / "cache"))

    with pytest.raises(OSError):
        transcription.cache_dir()


@pytest.mark.asyncio
async def test_whisper_lock_is_held_until_the_worker_finishes(monkeypatch):
    import threading

    monkeypatch.setattr(transcription, "_WHISPER_SEMAPHORE", None)
    release = threading.Event()

    def _slow():
        release.wait(5)
        return "done"

    task = asyncio.ensure_future(transcription._whisper_in_thread(_slow))
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert transcription._WHISPER_SEMAPHORE.locked(), "lock freed while inference still runs"
    release.set()
    for _ in range(100):
        if not transcription._WHISPER_SEMAPHORE.locked():
            break
        await asyncio.sleep(0.01)
    assert not transcription._WHISPER_SEMAPHORE.locked()


# --- transcribe_audio: a sound track with segment timestamps


class _Response:
    def __init__(self, status, payload):
        self.status_code, self._payload = status, payload

    def raise_for_status(self):
        if self.status_code >= 400:
            request = httpx.Request("POST", "http://asr/v1/audio/transcriptions")
            raise httpx.HTTPStatusError(
                "bad", request=request, response=httpx.Response(self.status_code)
            )

    def json(self):
        return self._payload


def _fake_http(monkeypatch, replies):
    sent = []

    class _Client:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def post(self, url, headers=None, data=None, files=None):
            sent.append(dict(data))
            return replies.pop(0)

    monkeypatch.setattr(transcription.httpx, "AsyncClient", _Client)
    return sent


@pytest.fixture
def openai_engine(monkeypatch):
    monkeypatch.setenv("TELEGRAM_TRANSCRIBE_OPENAI_URL", "http://asr/v1")
    monkeypatch.delenv("TELEGRAM_TRANSCRIBE_LANGUAGE", raising=False)


@pytest.mark.asyncio
async def test_transcribe_audio_returns_segments(monkeypatch, openai_engine):
    sent = _fake_http(
        monkeypatch,
        [
            _Response(
                200,
                {
                    "text": "hello two",
                    "segments": [
                        {"start": 0.0, "end": 1.0, "text": " hello "},
                        {"start": 1.0, "end": 1.5, "text": "  "},
                        {"start": 2.0, "end": 3.0, "text": "two"},
                    ],
                },
            )
        ],
    )
    result = await transcription.transcribe_audio(b"fLaC...", "openai")
    assert result["status"] == "ok"
    assert result["segments"] == [
        {"start": 0.0, "end": 1.0, "text": "hello"},
        {"start": 2.0, "end": 3.0, "text": "two"},
    ]
    assert sent[0]["response_format"] == "verbose_json"


@pytest.mark.asyncio
async def test_transcribe_audio_falls_back_when_verbose_json_is_refused(
    monkeypatch, openai_engine
):
    sent = _fake_http(monkeypatch, [_Response(400, {}), _Response(200, {"text": "plain"})])
    result = await transcription.transcribe_audio(b"fLaC...", "openai")
    assert (result["status"], result["text"], result["segments"]) == ("ok", "plain", [])
    assert [form["response_format"] for form in sent] == ["verbose_json", "json"]


@pytest.mark.asyncio
async def test_transcribe_audio_refuses_telegram_and_oversized(monkeypatch, openai_engine):
    refused = await transcription.transcribe_audio(b"x", "telegram")
    assert refused["status"] == "error" and "video notes" in refused["error"]
    monkeypatch.setenv("TELEGRAM_TRANSCRIBE_OPENAI_MAX_MB", "0.000001")
    too_big = await transcription.transcribe_audio(b"x" * 100, "openai")
    assert too_big["status"] != "ok"


@pytest.mark.asyncio
async def test_voice_transcription_still_uses_the_plain_format(monkeypatch, openai_engine):
    sent = _fake_http(monkeypatch, [_Response(200, {"text": "voice text"})])

    class _Msg:
        file = SimpleNamespace(ext=".oga", mime_type="audio/ogg", size=10)

    async def _download(msg, file=None):
        return b"OggS"

    client = SimpleNamespace(download_media=_download)
    result = await transcription.transcribe(client, None, _Msg(), "openai")
    assert result == {"status": "ok", "text": "voice text", "lang": None}
    assert sent[0]["response_format"] == "json"
