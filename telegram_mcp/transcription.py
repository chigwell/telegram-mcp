"""Voice/video-note transcription: engines, SQLite cache, and batch budget.

Four engines behind one interface (see ``transcribe``):

* ``telegram`` - native Premium ``messages.transcribeAudio``. Free, but drops
  the last speech segment in roughly 2 of 3 real recordings (proven with
  per-segment timestamps against a local Whisper run on 2026-08-20 - see
  ``~/Workspace/AI Playground/docs/2026-08-20-telegram-voice-transcripts.md``).
  Async: a long recording comes back ``pending=True``; the final text is
  pushed as ``updateTranscribedAudio`` and waited for, not polled. Every send,
  including Telethon's own repeats, takes a floodgate slot; a FloodWait is not
  slept through.
* ``groq`` - Groq-hosted ``whisper-large-v3-turbo``. Does not drop the tail,
  but costs a download+upload per voice message and sends the audio to a
  third party. Primary engine by owner decision (2026-08-20); ``telegram``
  is the free/private fallback.
* ``openai`` - any OpenAI-compatible ``/audio/transcriptions`` endpoint
  (OpenAI itself, a self-hosted achetronic/parakeet or speaches server,
  LocalAI, a vLLM whisper, ...) at a configured base URL, with an optional
  API key.
* ``whisper`` - a local faster-whisper model loaded in this process. Never
  leaves the machine; needs the ``whisper`` extra installed.

``groq`` and ``openai`` share one HTTP path
(:func:`_transcribe_via_openai_compatible`); only their settings differ.

Every transcript is a machine reading, not a verbatim quote (proper names and
punctuation drift under both engines) - callers must surface ``source``
alongside ``text`` rather than presenting it as exact speech.
"""

import asyncio
import importlib.util
import io
import os
import sqlite3
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Optional

import httpx
from telethon import errors, events
from telethon.tl import functions, types

from telegram_mcp.floodgate import TelegramRateLimitedError
from telegram_mcp.runtime import (
    _CURRENT_ACCOUNT,
    FLOOD_WAIT_ERRORS,
    TRANSCRIBE_FLOODGATE_CATEGORY,
    _CachedFloodWait,
    account_is_premium,
    is_premium_rpc_error,
    logger,
    tool_time_left,
    try_floodgate_budget_admission,
)

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

_TRANSCRIBE_MODES = {"off", "on-demand", "auto"}
ENGINES = {"telegram", "groq", "openai", "whisper"}

GROQ_TRANSCRIBE_URL = "https://api.groq.com/openai/v1/audio/transcriptions"
GROQ_MODEL = "whisper-large-v3-turbo"

OPENAI_DEFAULT_MODEL = "whisper-1"

WHISPER_DEFAULT_MODEL = "small"

# Self-hosted servers on a CPU can take well over a minute for a long voice
# note, so the HTTP engines get more room than a hosted API would need.
HTTP_DEFAULT_TIMEOUT_SECONDS = 120.0

# Groq rejects an upload above its per-file limit, and the limit depends on
# the account tier (25 MB on the free tier at the time of writing, more on
# paid ones). Checked locally so an oversized recording fails with an
# actionable message instead of a 413 from the API after a full download.
GROQ_DEFAULT_MAX_MB = 25.0


def transcribe_mode() -> str:
    """``TELEGRAM_TRANSCRIBE``: off | on-demand | auto (default on-demand).

    ``off`` disables the dedicated tool and all auto-mixing. ``on-demand``
    (default) keeps the dedicated tool and fills cache hits into listings,
    but never spends a batch call fetching a new one. ``auto`` additionally
    prefetches missing transcripts into listings, bounded by
    :class:`TranscribeBudget`.
    """
    raw = os.getenv("TELEGRAM_TRANSCRIBE", "on-demand").strip().lower()
    if raw not in _TRANSCRIBE_MODES:
        accepted = ", ".join(sorted(_TRANSCRIBE_MODES))
        raise SystemExit(f"Invalid TELEGRAM_TRANSCRIBE '{raw}'. Expected one of: {accepted}.")
    return raw


def default_engine() -> str:
    """``TELEGRAM_TRANSCRIBE_ENGINE``: telegram | groq | openai | whisper
    (default groq).

    Groq is the primary engine (owner decision 2026-08-20: native Telegram
    transcription drops the last speech segment in ~2 of 3 recordings).
    Override to ``telegram`` for chats that should never leave the server,
    or when GROQ_API_KEY / quota is unavailable, or to one of the
    self-hosted engines. Per-call ``engine=`` on transcribe_voice always
    takes precedence over this default.
    """
    raw = os.getenv("TELEGRAM_TRANSCRIBE_ENGINE", "groq").strip().lower()
    if raw not in ENGINES:
        accepted = ", ".join(sorted(ENGINES))
        raise SystemExit(
            f"Invalid TELEGRAM_TRANSCRIBE_ENGINE '{raw}'. Expected one of: {accepted}."
        )
    return raw


def validate_transcription_config() -> None:
    """Fail loudly at startup on a bad toggle, matching TELEGRAM_EXPOSED_TOOLS."""
    transcribe_mode()
    default_engine()


def transcribe_language() -> Optional[str]:
    """``TELEGRAM_TRANSCRIBE_LANGUAGE``: ISO-639-1 hint (``nl``, ``en``, ...).

    Unset lets whisper-style engines detect the language themselves. Some
    OpenAI-compatible servers do not detect it: achetronic/parakeet assumes
    ``en`` when no language is sent, so non-English chats need this set.
    """
    raw = os.getenv("TELEGRAM_TRANSCRIBE_LANGUAGE", "").strip().lower()
    return raw or None


def _env_float(name: str, default: float) -> float:
    raw = os.getenv(name, "").strip()
    try:
        value = float(raw) if raw else default
    except ValueError:
        value = default
    return value if value > 0 else default


def _endpoint(base: str) -> str:
    """Accept either a base URL (``https://api.openai.com/v1``, like the
    OpenAI SDKs' base_url) or the full transcriptions URL."""
    url = base.strip().rstrip("/")
    if url.endswith("/audio/transcriptions"):
        return url
    return url + "/audio/transcriptions"


@dataclass(frozen=True)
class HttpEngineConfig:
    """Settings for one OpenAI-compatible transcription endpoint."""

    engine: str
    label: str
    url: Optional[str]
    api_key: Optional[str]
    model: str
    response_format: str
    max_bytes: Optional[int]
    max_mb_env: str
    timeout: float


def _http_timeout() -> float:
    return _env_float("TELEGRAM_TRANSCRIBE_TIMEOUT", HTTP_DEFAULT_TIMEOUT_SECONDS)


def http_engine_config(engine: str) -> Optional[HttpEngineConfig]:
    """Config for an HTTP engine, or None for telegram/whisper."""
    if engine == "groq":
        return HttpEngineConfig(
            engine="groq",
            label="Groq",
            url=GROQ_TRANSCRIBE_URL,
            api_key=os.getenv("GROQ_API_KEY") or None,
            model=GROQ_MODEL,
            response_format="verbose_json",
            max_bytes=groq_max_upload_bytes(),
            max_mb_env="TELEGRAM_TRANSCRIBE_GROQ_MAX_MB",
            timeout=_http_timeout(),
        )
    if engine == "openai":
        base = os.getenv("TELEGRAM_TRANSCRIBE_OPENAI_URL", "").strip()
        return HttpEngineConfig(
            engine="openai",
            label="OpenAI-compatible",
            url=_endpoint(base) if base else None,
            api_key=os.getenv("TELEGRAM_TRANSCRIBE_OPENAI_API_KEY") or None,
            model=os.getenv("TELEGRAM_TRANSCRIBE_OPENAI_MODEL", "").strip()
            or OPENAI_DEFAULT_MODEL,
            # "json" is the one format every compatible server and every
            # OpenAI model (gpt-4o-transcribe included) accepts; verbose_json
            # is whisper-only.
            response_format="json",
            max_bytes=int(_env_float("TELEGRAM_TRANSCRIBE_OPENAI_MAX_MB", 25.0) * 1048576),
            max_mb_env="TELEGRAM_TRANSCRIBE_OPENAI_MAX_MB",
            timeout=_http_timeout(),
        )
    return None


def whisper_available() -> bool:
    return importlib.util.find_spec("faster_whisper") is not None


def engine_config_error(engine: str) -> Optional[str]:
    """Why ``engine`` cannot run with the current settings, or None.

    Checked before any download, so a misconfigured engine costs nothing.
    """
    if engine == "groq" and not os.getenv("GROQ_API_KEY"):
        return (
            "GROQ_API_KEY is not configured on this server. "
            "Use another engine or set GROQ_API_KEY."
        )
    if engine == "openai" and not os.getenv("TELEGRAM_TRANSCRIBE_OPENAI_URL", "").strip():
        return (
            "TELEGRAM_TRANSCRIBE_OPENAI_URL is not configured on this server. Set it to the "
            "base URL of an OpenAI-compatible API (e.g. https://api.openai.com/v1)."
        )
    if engine == "whisper" and not whisper_available():
        return (
            "faster-whisper is not installed on this server. Install it with "
            "pip install 'telegram-mcp[whisper]' (or pip install faster-whisper)."
        )
    return None


# ---------------------------------------------------------------------------
# SQLite cache
# ---------------------------------------------------------------------------
#
# This is a personal-chat transcript store in plaintext on the VPS - mode 600,
# its own directory (not the session/app directory), mounted as a volume so a
# rebuild doesn't silently drop it (docker-compose.yml has no volume by
# default).


def groq_max_upload_bytes() -> int:
    """Upload ceiling for the groq engine, in bytes.

    ``TELEGRAM_TRANSCRIBE_GROQ_MAX_MB`` raises or lowers it: a paid Groq tier
    accepts larger files than the free one, and hardcoding the free-tier number
    would refuse recordings the account can actually transcribe.
    """
    limit_mb = _env_float("TELEGRAM_TRANSCRIBE_GROQ_MAX_MB", GROQ_DEFAULT_MAX_MB)
    return int(limit_mb * 1024 * 1024)


def _too_large(size: int, limit: int, cfg: HttpEngineConfig) -> dict:
    return {
        "status": "error",
        "reason": "too_large",
        "error": (
            f"recording is {size / 1048576:.1f} MB, above the "
            f"{limit / 1048576:.0f} MB {cfg.label} upload limit. Transcribe it with "
            f"engine='telegram' or engine='whisper', or raise {cfg.max_mb_env} if the "
            f"{cfg.label} endpoint accepts larger uploads."
        ),
    }


DEFAULT_CACHE_DIR = "data/transcripts"


def cache_dir() -> Path:
    raw = os.getenv("TELEGRAM_TRANSCRIPT_CACHE_DIR")
    if raw:
        d = Path(raw)
        d.mkdir(parents=True, exist_ok=True)
    else:
        # The default is relative to the working directory, which is wherever the MCP client
        # started the server: often "/" or another read-only folder when the installed
        # `telegram-mcp` script is used. Fall back to a per-user cache instead of failing
        # every listing that contains a voice message.
        d = Path(DEFAULT_CACHE_DIR)
        try:
            d.mkdir(parents=True, exist_ok=True)
        except OSError:
            d = Path.home() / ".cache" / "telegram-mcp" / "transcripts"
            d.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(d, 0o700)
    except OSError:
        pass
    return d


def _cache_db_path() -> Path:
    return cache_dir() / "transcripts.db"


def _connect() -> sqlite3.Connection:
    path = _cache_db_path()
    conn = sqlite3.connect(str(path))
    conn.execute("""
        CREATE TABLE IF NOT EXISTS transcripts (
            chat_id INTEGER NOT NULL,
            message_id INTEGER NOT NULL,
            source TEXT NOT NULL,
            text TEXT NOT NULL,
            duration INTEGER,
            lang TEXT,
            created_at TEXT NOT NULL,
            PRIMARY KEY (chat_id, message_id, source)
        )
        """)
    _migrate_source_into_key(conn)
    conn.commit()
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    return conn


def _migrate_source_into_key(conn: sqlite3.Connection) -> None:
    """Older builds keyed the cache on (chat_id, message_id) alone, so a cheap
    telegram transcript permanently shadowed the groq one - including for
    callers that asked for groq explicitly. Rebuild such a table in place."""
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'transcripts'"
    ).fetchone()
    if not row or not row[0]:
        return
    if "PRIMARY KEY (chat_id, message_id, source)" in row[0]:
        return
    conn.executescript("""
        ALTER TABLE transcripts RENAME TO transcripts_legacy;
        CREATE TABLE transcripts (
            chat_id INTEGER NOT NULL,
            message_id INTEGER NOT NULL,
            source TEXT NOT NULL,
            text TEXT NOT NULL,
            duration INTEGER,
            lang TEXT,
            created_at TEXT NOT NULL,
            PRIMARY KEY (chat_id, message_id, source)
        );
        INSERT OR IGNORE INTO transcripts
            (chat_id, message_id, source, text, duration, lang, created_at)
        SELECT chat_id, message_id, source, text, duration, lang, created_at
        FROM transcripts_legacy;
        DROP TABLE transcripts_legacy;
        """)


def get_cached_transcript(
    chat_id: int, message_id: int, source: Optional[str] = None
) -> Optional[dict]:
    """Cached transcript for a message.

    ``source`` pins the engine: asking for groq must never be answered with a
    telegram transcript, because the native engine drops the recording's last
    segment and the loss is invisible in the text. Callers that only want to
    display whatever exists (listings, backfill skip checks) pass None and get
    the default engine's row when there is one, any row otherwise.
    """
    conn = _connect()
    try:
        if source is not None:
            row = conn.execute(
                "SELECT source, text, duration, lang, created_at FROM transcripts "
                "WHERE chat_id = ? AND message_id = ? AND source = ?",
                (chat_id, message_id, source),
            ).fetchone()
        else:
            row = conn.execute(
                "SELECT source, text, duration, lang, created_at FROM transcripts "
                "WHERE chat_id = ? AND message_id = ? "
                "ORDER BY source = ? DESC, created_at DESC LIMIT 1",
                (chat_id, message_id, default_engine()),
            ).fetchone()
    finally:
        conn.close()
    if row is None:
        return None
    source, text, duration, lang, created_at = row
    return {
        "source": source,
        "text": text,
        "duration": duration,
        "lang": lang,
        "created_at": created_at,
    }


def save_transcript(
    chat_id: int,
    message_id: int,
    source: str,
    text: str,
    *,
    duration: Optional[int] = None,
    lang: Optional[str] = None,
) -> None:
    conn = _connect()
    try:
        conn.execute(
            "INSERT OR REPLACE INTO transcripts "
            "(chat_id, message_id, source, text, duration, lang, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                chat_id,
                message_id,
                source,
                text,
                duration,
                lang,
                datetime.now(timezone.utc).isoformat(),
            ),
        )
        conn.commit()
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Voice/video-note detection and formatting helpers
# ---------------------------------------------------------------------------


def is_transcribable(msg) -> bool:
    """True for voice notes and video notes (video circles) - both go through
    the same engine path."""
    return getattr(msg, "voice", None) is not None or getattr(msg, "video_note", None) is not None


def voice_duration(msg) -> Optional[int]:
    """Seconds, from the already-fetched message - no extra API call.

    Any non-numeric value counts as unknown: a malformed duration must not fail
    the listing that happens to contain the message.
    """
    f = getattr(msg, "file", None)
    if f is None:
        return None
    d = getattr(f, "duration", None)
    if d is None:
        return None
    try:
        return int(d)
    except (TypeError, ValueError, OverflowError):
        return None


def format_duration(seconds: Optional[int]) -> str:
    if seconds is None:
        return "?:??"
    seconds = int(seconds)
    hours, rem = divmod(seconds, 3600)
    minutes, secs = divmod(rem, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes}:{secs:02d}"


# ---------------------------------------------------------------------------
# Engines
# ---------------------------------------------------------------------------

# How long to wait for the final updateTranscribedAudio before asking again.
# Measured live: 27 of 28 updates for recordings up to 219 s arrived within
# 22.4 s; the rest of the way (9-12 minute recordings take 40-95 s) is covered
# by returning "pending" and asking again later - Telegram keeps the text.
_UPDATE_WAIT_SECONDS = 30.0


class _FloodWaited(Exception):
    """A FloodWait seen inside the sender, carried past Telethon's own handling of it."""

    def __init__(self, error):
        super().__init__(error)
        self.error = error


async def _send_transcribe_request(cl, request):
    """Send one ``TranscribeAudioRequest`` so that every send takes a floodgate slot.

    Telethon's ``_call`` may send the same request several times (it repeats on server
    errors and after a DC migration), and a plain ``await cl(request)`` would count that
    as one call. So ``_call`` gets a sender that takes a ``transcribe`` slot right before
    each real send - the same approach as ``media_stream._PartClient``. Outside a
    ``with_account`` call there is no account label to meter, so no slot is taken.

    A FloodWait is not slept through: the slot budget is meant to keep this account
    below Telegram's limit, so a real FloodWait means somebody else used the window, and
    sleeping inside a tool call would end in the tool timeout instead of a clear "wait N
    seconds". The sender raises it past ``_call`` and it is recorded in Telethon's own
    flood cache here, as ``_call`` would have done, so the next request is turned away
    locally. The threshold of 0 makes ``_call`` raise on a cached flood instead of
    sleeping for it; that one is reported as ``_CachedFloodWait`` (nothing was sent).
    """
    label = _CURRENT_ACCOUNT.get()
    dispatched = False

    async def send(rpc, **kwargs):
        nonlocal dispatched
        # _call looks at its flood cache only on entry; a flood recorded meanwhile (by a
        # parallel call during Telethon's pause before a repeat) must stop this repeat too.
        due = cl._flood_waited_requests.get(request.CONSTRUCTOR_ID)
        if due and (remaining := round(due - time.time())) > 3:  # Telethon ignores shorter ones
            raise _CachedFloodWait(remaining)
        if label:
            wait = try_floodgate_budget_admission(label, TRANSCRIBE_FLOODGATE_CATEGORY)
            if wait:
                raise TelegramRateLimitedError(label, TRANSCRIBE_FLOODGATE_CATEGORY, wait)
        dispatched = True
        try:
            # Read at every send, so a repeat always uses the client's current sender.
            return await cl._sender.send(rpc, **kwargs)
        except (errors.FloodWaitError, errors.FloodPremiumWaitError) as error:
            raise _FloodWaited(error) from None

    try:
        return await cl._call(SimpleNamespace(send=send), request, flood_sleep_threshold=0)
    except _FloodWaited as flood:
        error = flood.error
        cl._flood_waited_requests[request.CONSTRUCTOR_ID] = time.time() + error.seconds
        if error.seconds == 0:  # Telethon does the same for FLOOD_WAIT_0 on test servers
            error.seconds = 1
        raise error from None
    except (errors.FloodWaitError, errors.FloodPremiumWaitError) as error:
        # Telethon rejected it from its flood cache before sending anything.
        if dispatched:
            raise
        raise _CachedFloodWait(error.seconds) from None


def _slot_refusal(error: TelegramRateLimitedError) -> dict:
    """The error result for a request the floodgate did not let out."""
    return {
        "status": "error",
        "error": "local rate limit for native transcription",
        "exception": error,
    }


async def _transcribe_via_telegram(cl, entity, msg) -> dict:
    """Native Premium transcription.

    A short recording comes back ready. A long one comes back ``pending=True``
    and Telegram pushes the final text as ``updateTranscribedAudio`` with the
    same ``transcription_id`` (intermediate updates keep ``pending=True`` and
    carry a growing prefix, so they are never taken for the result). Without
    waiting for it, long voice messages come back empty.

    One request per message in the normal case; if no final update arrives in
    ``_UPDATE_WAIT_SECONDS`` (updates are best-effort) one more request asks for
    the text again, and the message stays ``pending`` if it is still not ready.
    Every send, including Telethon's own repeats, takes a floodgate slot right
    before it goes out, and a FloodWait is returned at once instead of slept through.
    """
    if not await account_is_premium(cl):
        return {"status": "premium_required"}
    peer = await cl.get_input_entity(entity)

    # Final texts by transcription_id. The handler is installed before the
    # request: the update may be dispatched before the reply is awaited.
    finished: dict = {}
    arrived = asyncio.Event()

    async def _on_update(update) -> None:
        if getattr(update, "pending", None):
            return
        finished[update.transcription_id] = update.text
        arrived.set()

    event = events.Raw(types=types.UpdateTranscribedAudio)
    cl.add_event_handler(_on_update, event)
    try:
        try:
            result = await _send_transcribe_request(
                cl, functions.messages.TranscribeAudioRequest(peer=peer, msg_id=msg.id)
            )
        except TelegramRateLimitedError as e:
            return _slot_refusal(e)
        except Exception as e:
            if is_premium_rpc_error(e):
                return {"status": "premium_required"}
            return {"status": "error", "error": str(e), "exception": e}
        if not getattr(result, "pending", False):
            return {"status": "ok", "text": result.text}

        transcription_id = result.transcription_id
        deadline = asyncio.get_running_loop().time() + _UPDATE_WAIT_SECONDS
        while transcription_id not in finished:
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                break
            arrived.clear()
            try:
                await asyncio.wait_for(arrived.wait(), remaining)
            except asyncio.TimeoutError:
                break
        if transcription_id in finished:
            return {"status": "ok", "text": finished[transcription_id]}

        # No final update in time: ask once more.
        try:
            result = await _send_transcribe_request(
                cl, functions.messages.TranscribeAudioRequest(peer=peer, msg_id=msg.id)
            )
        except Exception as e:
            if transcription_id in finished:  # the update arrived while the request was in flight
                return {"status": "ok", "text": finished[transcription_id]}
            if isinstance(e, TelegramRateLimitedError):
                return _slot_refusal(e)
            return {"status": "error", "error": str(e), "exception": e}
        if not getattr(result, "pending", False):
            return {"status": "ok", "text": result.text}
        for known in (transcription_id, result.transcription_id):
            if known in finished:  # arrived while the second request was in flight
                return {"status": "ok", "text": finished[known]}
        return {"status": "pending"}
    finally:
        cl.remove_event_handler(_on_update, event)


async def _download_audio(cl, msg, limit: Optional[int], cfg=None):
    """Voice note bytes, in memory only (never touches disk).

    Returns ``(data, None)`` or ``(None, error_dict)``. With a ``limit`` an
    oversized recording is refused before it is downloaded when Telegram
    states the size up front, and again after the download when it did not.
    """
    declared = getattr(getattr(msg, "file", None), "size", None)
    if limit is not None and isinstance(declared, int) and declared > limit:
        return None, _too_large(declared, limit, cfg)
    try:
        data = await cl.download_media(msg, file=bytes)
    except Exception as e:
        return None, {"status": "error", "error": f"download failed: {e}"}
    if not data:
        return None, {"status": "error", "error": "empty media download"}
    # The declared size can be missing or stale; the bytes in hand cannot.
    if limit is not None and len(data) > limit:
        size = len(data)
        del data
        return None, _too_large(size, limit, cfg)
    return data, None


def _upload_name(msg) -> tuple:
    file_attr = getattr(msg, "file", None)
    ext = (getattr(file_attr, "ext", None) or "ogg").lstrip(".")
    # Telegram voice notes carry 'oga' (Opus-in-Ogg), which Groq (and OpenAI)
    # reject with 400 unsupported_audio_format. Same bytes, named .ogg.
    if ext.lower() == "oga":
        ext = "ogg"
    mime = getattr(file_attr, "mime_type", None) or "audio/ogg"
    return f"voice.{ext}", mime


async def _transcribe_via_openai_compatible(cl, msg, cfg: HttpEngineConfig) -> dict:
    """POST the recording to an OpenAI-style ``/audio/transcriptions``
    endpoint (groq, openai). Deletes the bytes as soon as the
    request returns."""
    if not cfg.url:
        return {"status": "error", "error": engine_config_error(cfg.engine)}

    data, error = await _download_audio(cl, msg, cfg.max_bytes, cfg)
    if error is not None:
        return error

    filename, mime = _upload_name(msg)
    language = transcribe_language()
    try:
        payload = await _post_audio(cfg, data, filename, mime, cfg.response_format, language)
    except Exception as e:
        return {"status": "error", "error": f"{cfg.engine} request failed: {e}"}
    finally:
        del data

    text = (payload.get("text") or "").strip()
    if not text:
        return {"status": "error", "error": f"empty transcript from {cfg.engine}"}
    return {"status": "ok", "text": text, "lang": payload.get("language") or language}


async def _post_audio(
    cfg: HttpEngineConfig,
    data,
    filename: str,
    mime: str,
    response_format: str,
    language: Optional[str],
    extra: Optional[dict] = None,
) -> dict:
    """One multipart POST to an OpenAI-style transcription endpoint; raises on failure."""
    form = {"model": cfg.model, "response_format": response_format}
    if language:
        form["language"] = language
    form.update(extra or {})
    headers = {"Authorization": f"Bearer {cfg.api_key}"} if cfg.api_key else {}
    async with httpx.AsyncClient(timeout=cfg.timeout) as client:
        resp = await client.post(
            cfg.url,
            headers=headers,
            data=form,
            files={"file": (filename, bytes(data), mime)},
        )
    resp.raise_for_status()
    return resp.json()


async def _transcribe_via_groq(cl, msg) -> dict:
    """Groq whisper-large-v3-turbo."""
    if not os.getenv("GROQ_API_KEY"):
        return {"status": "error", "error": "GROQ_API_KEY is not configured"}
    return await _transcribe_via_openai_compatible(cl, msg, http_engine_config("groq"))


# Local faster-whisper. Loading a model takes seconds and hundreds of MB, so
# one instance per (model, device, compute type) lives for the process. The
# semaphore runs one inference at a time: two concurrent CPU transcriptions
# only slow each other down.
_WHISPER_MODELS: dict = {}
_WHISPER_SEMAPHORE: Optional[asyncio.Semaphore] = None


def _whisper_settings() -> tuple:
    return (
        os.getenv("TELEGRAM_TRANSCRIBE_WHISPER_MODEL", "").strip() or WHISPER_DEFAULT_MODEL,
        os.getenv("TELEGRAM_TRANSCRIBE_WHISPER_DEVICE", "").strip() or "auto",
        os.getenv("TELEGRAM_TRANSCRIBE_WHISPER_COMPUTE_TYPE", "").strip() or "default",
        os.getenv("TELEGRAM_TRANSCRIBE_WHISPER_MODEL_DIR", "").strip() or None,
    )


def _load_whisper_model(settings: tuple):
    model = _WHISPER_MODELS.get(settings)
    if model is None:
        from faster_whisper import WhisperModel

        name, device, compute_type, download_root = settings
        model = WhisperModel(
            name, device=device, compute_type=compute_type, download_root=download_root
        )
        _WHISPER_MODELS[settings] = model
    return model


def _whisper_inference(data: bytes, settings: tuple, language: Optional[str]) -> tuple:
    model = _load_whisper_model(settings)
    return model.transcribe(io.BytesIO(data), language=language, vad_filter=True)


def _run_whisper(data: bytes, settings: tuple, language: Optional[str]) -> tuple:
    segments, info = _whisper_inference(data, settings, language)
    # segments is a lazy generator: the actual decoding happens here, so it
    # must be consumed inside the worker thread.
    text = "".join(segment.text for segment in segments).strip()
    return text, getattr(info, "language", None)


async def _whisper_in_thread(fn, *args):
    """Run one inference in a worker thread, one at a time.

    The lock is released when the thread finishes, not when the caller is cancelled:
    cancelling the await does not stop the thread, and a second inference must not
    start on the shared model while the first is still running.
    """
    global _WHISPER_SEMAPHORE
    if _WHISPER_SEMAPHORE is None:
        _WHISPER_SEMAPHORE = asyncio.Semaphore(1)
    semaphore = _WHISPER_SEMAPHORE
    await semaphore.acquire()
    try:
        future = asyncio.get_running_loop().run_in_executor(None, fn, *args)
    except BaseException:
        semaphore.release()
        raise

    def _finished(done):
        semaphore.release()
        if not done.cancelled():
            done.exception()  # retrieved, so an abandoned failure is not logged as unhandled

    future.add_done_callback(_finished)
    return await asyncio.shield(future)


async def _transcribe_via_whisper(cl, msg) -> dict:
    """Local faster-whisper. The audio never leaves this machine."""
    error = engine_config_error("whisper")
    if error:
        return {"status": "error", "error": error}

    data, error = await _download_audio(cl, msg, None)
    if error is not None:
        return error

    language = transcribe_language()
    try:
        text, lang = await _whisper_in_thread(
            _run_whisper, bytes(data), _whisper_settings(), language
        )
    except Exception as e:
        return {"status": "error", "error": f"whisper failed: {e}"}
    finally:
        del data

    if not text:
        return {"status": "error", "error": "empty transcript from whisper"}
    return {"status": "ok", "text": text, "lang": lang or language}


def _segments(raw) -> list:
    """[{start, end, text}] from an engine's segment list, empty texts dropped."""
    out = []
    for segment in raw or []:
        get = segment.get if isinstance(segment, dict) else lambda k: getattr(segment, k, None)
        text = (get("text") or "").strip()
        start, end = get("start"), get("end")
        if not text or start is None or end is None:
            continue
        out.append({"start": float(start), "end": float(end), "text": text})
    return out


def _run_whisper_segments(data: bytes, settings: tuple, language: Optional[str]) -> tuple:
    segments, info = _whisper_inference(data, settings, language)
    return _segments(list(segments)), getattr(info, "language", None)


# Engines that refuse verbose_json answer with one of these; the plain format still works.
_FORMAT_REJECTED = {400, 404, 415, 422}


async def transcribe_audio(
    data: bytes, engine: str, filename: str = "audio.flac", mime: str = "audio/flac"
) -> dict:
    """Transcribe audio that is not a Telegram message (a video's sound track), with
    per-segment timestamps when the engine gives them. Nothing is cached.

    Returns {"status": "ok", "text", "lang", "segments": [{"start", "end", "text"}]}
    (segments may be empty) or {"status": "error", "error"} / a too_large dict. The
    telegram engine only transcribes messages, so it is refused here.
    """
    if engine == "telegram":
        return {
            "status": "error",
            "error": "the telegram engine only transcribes voice messages and video notes",
        }
    error = engine_config_error(engine)
    if error:
        return {"status": "error", "error": error}
    language = transcribe_language()

    if engine == "whisper":
        try:
            segments, lang = await _whisper_in_thread(
                _run_whisper_segments, bytes(data), _whisper_settings(), language
            )
        except Exception as e:
            return {"status": "error", "error": f"whisper failed: {e}"}
        text = " ".join(segment["text"] for segment in segments).strip()
        if not text:
            return {"status": "error", "error": "empty transcript from whisper"}
        return {"status": "ok", "text": text, "lang": lang or language, "segments": segments}

    cfg = http_engine_config(engine)
    if cfg is None:
        return {"status": "error", "error": f"Unknown engine '{engine}'"}
    if cfg.max_bytes is not None and len(data) > cfg.max_bytes:
        return _too_large(len(data), cfg.max_bytes, cfg)
    try:
        try:
            payload = await _post_audio(
                cfg,
                data,
                filename,
                mime,
                "verbose_json",
                language,
                {"timestamp_granularities[]": "segment"},
            )
        except httpx.HTTPStatusError as e:
            if (
                e.response.status_code not in _FORMAT_REJECTED
                or cfg.response_format == "verbose_json"
            ):
                raise
            payload = await _post_audio(cfg, data, filename, mime, cfg.response_format, language)
    except Exception as e:
        return {"status": "error", "error": f"{cfg.engine} request failed: {e}"}
    text = (payload.get("text") or "").strip()
    if not text:
        return {"status": "error", "error": f"empty transcript from {cfg.engine}"}
    return {
        "status": "ok",
        "text": text,
        "lang": payload.get("language") or language,
        "segments": _segments(payload.get("segments")),
    }


async def transcribe(cl, entity, msg, engine: str) -> dict:
    """Dispatch to one engine. Returns a status dict:
    {"status": "ok", "text": ..., "lang": ...} |
    {"status": "pending"} | {"status": "premium_required"} |
    {"status": "error", "error": ...}

    A telegram-engine error also carries the caught exception as "exception".
    Callers pass it to log_and_format_error, which names a Telegram error and
    formats a FloodWait without returning the exception text.
    """
    if engine == "telegram":
        return await _transcribe_via_telegram(cl, entity, msg)
    if engine == "groq":
        return await _transcribe_via_groq(cl, msg)
    if engine == "whisper":
        return await _transcribe_via_whisper(cl, msg)
    cfg = http_engine_config(engine)
    if cfg is not None:
        return await _transcribe_via_openai_compatible(cl, msg, cfg)
    return {"status": "error", "error": f"Unknown engine '{engine}'"}


# ---------------------------------------------------------------------------
# One paid call per recording
# ---------------------------------------------------------------------------
#
# transcribe_voice and the auto-mode prefetch both do "miss the cache,
# transcribe, save". Two concurrent requests for the same uncached message
# would both miss, both download the audio and both pay Groq for it. The lock
# is keyed by (chat, message, engine) and the cache is re-read inside it, so
# the second caller returns the first one's transcript without a second call.
#
# Scope is one process: the server is a single asyncio process over one SQLite
# cache. Running it as several worker processes would need an atomic claim in
# the database instead - the lock below would not see the other workers.

_INFLIGHT_LOCKS: dict = {}


@asynccontextmanager
async def _transcribe_lock(key):
    entry = _INFLIGHT_LOCKS.get(key)
    if entry is None:
        entry = [asyncio.Lock(), 0]
        _INFLIGHT_LOCKS[key] = entry
    entry[1] += 1
    try:
        async with entry[0]:
            yield
    finally:
        entry[1] -= 1
        # Dropping the entry keeps the registry from growing with every
        # message ever transcribed, and keeps a lock from outliving the loop
        # it was first awaited on.
        if entry[1] <= 0:
            _INFLIGHT_LOCKS.pop(key, None)


def _cached_result(row: dict) -> dict:
    return {
        "status": "ok",
        "cached": True,
        "text": row["text"],
        "lang": row.get("lang"),
        "duration": row.get("duration"),
        "source": row.get("source"),
    }


async def transcribe_cached(
    cl, entity, msg, engine: str, chat_id: int, duration: Optional[int] = None
) -> dict:
    """Cache-first transcription, at most one paid call per recording.

    Same status dict as :func:`transcribe`, plus ``cached``. Every caller that
    would otherwise write to the transcript cache should go through here.
    """
    message_id = getattr(msg, "id", None)
    hit = get_cached_transcript(chat_id, message_id, source=engine)
    if hit is not None:
        return _cached_result(hit)

    async with _transcribe_lock((chat_id, message_id, engine)):
        # Re-read: a concurrent caller may have paid for this one while we
        # were waiting for the lock.
        hit = get_cached_transcript(chat_id, message_id, source=engine)
        if hit is not None:
            return _cached_result(hit)

        if duration is None:
            duration = voice_duration(msg)
        result = await transcribe(cl, entity, msg, engine)
        if result.get("status") == "ok":
            save_transcript(
                chat_id,
                message_id,
                engine,
                result["text"],
                duration=duration,
                lang=result.get("lang"),
            )
        out = dict(result)
        out["cached"] = False
        out.setdefault("duration", duration)
        out.setdefault("source", engine)
        return out


# ---------------------------------------------------------------------------
# Batch budget for auto-mixing (mode="auto" only)
# ---------------------------------------------------------------------------
#
# Groq is not a free call like native transcription: each voice message costs
# a download + upload (and a self-hosted engine costs CPU time). Without a
# budget, get_history(limit=100) on a chat with a few dozen voice messages
# would turn into a few dozen downloads/uploads on every read.
# See TELEGRAM_TRANSCRIBE_MAX_VOICES / _MAX_SECONDS.


class TranscribeBudget:
    def __init__(
        self,
        max_voices: Optional[int] = None,
        max_seconds: Optional[int] = None,
    ):
        self.max_voices = max_voices if max_voices is not None else _max_voices_env()
        self.max_seconds = max_seconds if max_seconds is not None else _max_seconds_env()
        self.used_voices = 0
        self.used_seconds = 0

    def can_afford(self, duration: Optional[int]) -> bool:
        if self.used_voices >= self.max_voices:
            return False
        if self.used_seconds + (duration or 0) > self.max_seconds:
            return False
        return True

    def charge(self, duration: Optional[int]) -> None:
        self.used_voices += 1
        self.used_seconds += duration or 0


def _max_voices_env() -> int:
    try:
        return int(os.getenv("TELEGRAM_TRANSCRIBE_MAX_VOICES", "5"))
    except ValueError:
        return 5


def _max_seconds_env() -> int:
    try:
        return int(os.getenv("TELEGRAM_TRANSCRIBE_MAX_SECONDS", "300"))
    except ValueError:
        return 300


# The tools that prefetch still look up topics and format the reply afterwards, so prefetch
# stops this long before the tool timeout (same margin as the event-wait tools).
_PREFETCH_TOOL_MARGIN_SECONDS = 5.0


async def prefetch_transcripts(cl, entity, chat_id: int, messages) -> None:
    """Fill the cache for cache-miss voice/video-note messages, within budget.

    Only called for TELEGRAM_TRANSCRIBE=auto. on-demand mode leaves cache
    misses to render as "transcript pending" - callers must invoke
    transcribe_voice explicitly to pay for them.

    Besides the voice/seconds budget, prefetch is bounded by the time left for the tool
    call (see runtime.tool_time_left): once that, minus a margin for the rest of the
    tool, is spent it stops and the remaining recordings stay "transcript pending", so
    the message history still comes back. Without a tool timeout there is no such bound.
    """
    if transcribe_mode() != "auto":
        return
    left = tool_time_left()
    loop = asyncio.get_running_loop()
    stop_at = None if left is None else loop.time() + left - _PREFETCH_TOOL_MARGIN_SECONDS
    budget = TranscribeBudget()
    engine = default_engine()
    for msg in messages:
        if not is_transcribable(msg):
            continue
        if getattr(msg, "message", None):
            continue  # already has text, nothing to fill
        try:
            cached = get_cached_transcript(chat_id, msg.id)
        except (OSError, sqlite3.Error):
            _log_cache_unavailable()
            return
        if cached is not None:
            continue
        duration = voice_duration(msg)
        if not budget.can_afford(duration):
            continue
        if stop_at is not None and loop.time() >= stop_at:
            return
        budget.charge(duration)
        try:
            # Shares the lock with transcribe_voice: a prefetch and an explicit
            # call for the same recording pay for it once between them.
            deadline = asyncio.timeout_at(stop_at)
            async with deadline:
                outcome = await transcribe_cached(
                    cl, entity, msg, engine, chat_id, duration=duration
                )
        except TimeoutError:
            # TimeoutError is an Exception, so this has to come before the catch-all
            # below. An outer timeout or cancel never gets here (it propagates as
            # CancelledError); a TimeoutError raised by an engine is an ordinary error.
            if deadline.expired():
                return
            continue
        except Exception:
            continue
        # Paced out or flooded: every further recording would only pay get_me and
        # get_input_entity for a certain refusal. Leave them "pending".
        if isinstance(outcome.get("exception"), (TelegramRateLimitedError, FLOOD_WAIT_ERRORS)):
            return


# ---------------------------------------------------------------------------
# Render helper shared by message_to_dict / format_message_line / list_messages
# ---------------------------------------------------------------------------

_CACHE_WARNED = False


def _log_cache_unavailable() -> None:
    """Report a cache failure once without exposing paths or raising in readers."""
    global _CACHE_WARNED
    if _CACHE_WARNED:
        return
    _CACHE_WARNED = True
    logger.error(
        "The transcript cache is unavailable. Message listings will continue. "
        "Set TELEGRAM_TRANSCRIPT_CACHE_DIR to a writable path to keep transcripts."
    )


def voice_attachment_info(msg, chat_id: Optional[int]) -> Optional[dict]:
    """None for non-voice-like messages. Otherwise:
    {"duration": int|None,
     "transcript": str|None, "transcript_source": str|None,
     "transcript_status": "ready"|"pending"|None}

    transcript_status is None when transcription is off or no chat_id is
    available (duration still fills in - it's free, already on the fetched
    message). "pending" covers both "never attempted" (on-demand mode,
    budget exhausted) and "attempted but Telegram is still processing" -
    callers don't need to tell those apart, both mean "call transcribe_voice
    later".
    """
    if not is_transcribable(msg):
        return None
    info = {
        "duration": voice_duration(msg),
        "transcript": None,
        "transcript_source": None,
        "transcript_status": None,
    }
    if chat_id is None or transcribe_mode() == "off":
        return info
    try:
        cached = get_cached_transcript(chat_id, msg.id)
    except (OSError, sqlite3.Error):
        _log_cache_unavailable()
        cached = None
    if cached is not None:
        info["transcript"] = cached["text"]
        info["transcript_source"] = cached["source"]
        info["transcript_status"] = "ready"
    else:
        info["transcript_status"] = "pending"
    return info


def render_voice_text(info: dict) -> str:
    """`voice 0:23` / `voice 0:23 | transcript: ... (source: groq)` / with a
    pending marker - never presented as a verbatim quote."""
    label = f"voice {format_duration(info['duration'])}"
    status = info["transcript_status"]
    if status == "ready":
        return (
            f"{label} | transcript ({info['transcript_source']}, not verbatim): "
            f"{info['transcript']}"
        )
    if status == "pending":
        return f"{label} | transcript pending"
    return label
