"""Shared pytest setup for import-time Telegram configuration."""

import json
import os

import pytest

os.environ.setdefault("TELEGRAM_API_ID", "12345")
os.environ.setdefault("TELEGRAM_API_HASH", "dummy_hash")
os.environ.setdefault("TELEGRAM_SESSION_NAME", "test_session")


@pytest.fixture
def setup_file_sender(tmp_path, monkeypatch):
    """Use the supplied Telegram client and return the allowed directory of test files."""
    from telegram_mcp import runtime
    from telegram_mcp.tools import media

    root = (tmp_path / "root").resolve()
    root.mkdir()
    for name in ("shot.png", "one.png", "two.png"):
        (root / name).write_bytes(b"png")

    async def resolve_entity(chat_id, cl):
        return f"entity:{chat_id}"

    monkeypatch.setattr(runtime, "SERVER_ALLOWED_ROOTS", [root])
    monkeypatch.setattr(media, "resolve_entity", resolve_entity)

    def setup(client):
        monkeypatch.setattr(media, "clients", {"default": client})
        monkeypatch.setattr(media, "get_client", lambda account=None: client)
        return root

    return setup


@pytest.fixture
def javascript_client():
    """Call tools through MCP as a client that keeps every JSON number as a double.

    Both the arguments and the answer go through JSON, so an ID past 2^53 comes
    out rounded wherever it travels as a number.
    """
    from telegram_mcp import runtime

    def parse(text):
        return json.loads(text, parse_int=lambda digits: int(float(digits)))

    async def call(tool, **arguments):
        arguments = parse(json.dumps({"account": "default", **arguments}))
        result = await runtime.mcp.call_tool(tool, arguments)
        # Tools with a declared return type answer (content, structured content).
        (block,) = result[0] if isinstance(result, tuple) else result
        if block.type != "text":
            return block
        try:
            return parse(block.text)
        except json.JSONDecodeError:
            return block.text

    return call


@pytest.fixture
def transcript_cache_dir(tmp_path, monkeypatch):
    """Isolated, per-test SQLite transcript cache directory."""
    d = tmp_path / "transcripts"
    monkeypatch.setenv("TELEGRAM_TRANSCRIPT_CACHE_DIR", str(d))
    return d


@pytest.fixture(autouse=True)
def _clear_local_account_settings(monkeypatch):
    """Keep local account checks, dialog preferences and live grants out of test clients."""
    monkeypatch.delenv("TELEGRAM_DIALOG_METADATA", raising=False)
    monkeypatch.delenv("TELEGRAM_LOCAL_STREAM_GRANT", raising=False)
    for key in list(os.environ):
        if key.startswith("TELEGRAM_EXPECTED_USERNAME"):
            monkeypatch.delenv(key, raising=False)


@pytest.fixture(autouse=True)
def _reset_floodgate():
    """Empty the shared floodgate buckets between tests so calls recorded in
    one test never defer a tool call in another."""
    from telegram_mcp import runtime

    yield
    runtime._FLOOD_SEEN.set(False)  # direct report_flood calls otherwise leak
    if runtime._floodgate_gate is not None:
        runtime._floodgate_gate.reset()
    if runtime._floodgate_breaker is not None:
        runtime._floodgate_breaker.reset()


@pytest.fixture(autouse=True)
def _isolated_event_subscriptions(tmp_path, monkeypatch):
    """Never load or write the developer's real webhook subscription state."""
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.delenv("TELEGRAM_MCP_HTTP_TOKEN", raising=False)
