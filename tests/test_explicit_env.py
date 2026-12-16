"""Offline startup tests for explicit server environment selection."""

import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parents[1]
PROBE = """
import json, os
import telethon
import dotenv.main
# Keep discovery inside the fixture, even when the checkout has a real .env.
dotenv.main.find_dotenv = dotenv.find_dotenv = lambda: os.path.abspath('.env')
class StubClient:
    def __init__(self, *args, **kwargs):
        pass
telethon.TelegramClient = StubClient
from telegram_mcp import runtime
print(json.dumps({
    'id': runtime.TELEGRAM_API_ID,
    'hash': runtime.TELEGRAM_API_HASH,
    'marker': os.getenv('ENV_TEST_MARKER'),
    'implicit': os.getenv('ENV_IMPLICIT_ONLY'),
    'selector': runtime._EXPLICIT_ENV_FILE,
    'session': runtime._resolve_session_path('sessions/account'),
    'absolute': runtime._resolve_session_path('/absolute/account'),
    'memory': runtime._resolve_session_path(':memory:'),
}))
"""


def run_probe(cwd, **values):
    env = {
        "PATH": os.environ.get("PATH", ""),
        "PYTHONPATH": str(ROOT),
        "TELEGRAM_SESSION_NAME": ":memory:",
        **values,
    }
    return subprocess.run(
        [sys.executable, "-c", PROBE],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )


def test_explicit_file_isolated_and_sessions_follow_it(tmp_path):
    chosen = tmp_path / "chosen"
    chosen.mkdir()
    (chosen / "account.env").write_text(
        "TELEGRAM_API_ID=101\nTELEGRAM_API_HASH=chosen\nENV_TEST_MARKER=chosen\n"
    )
    (tmp_path / ".env").write_text("ENV_IMPLICIT_ONLY=wrong\n")
    result = run_probe(tmp_path, TELEGRAM_ENV_FILE="chosen/account.env")
    assert result.returncode == 0, result.stderr
    data = json.loads(result.stdout)
    assert (data["id"], data["hash"], data["marker"]) == (101, "chosen", "chosen")
    assert data["selector"] == str(chosen / "account.env")
    assert data["implicit"] is None
    assert data["session"] == str(chosen / "sessions/account")
    assert data["absolute"] == "/absolute/account"
    assert data["memory"] == ":memory:"


def test_explicit_file_preserves_inherited_variables(tmp_path):
    selected = tmp_path / "account.env"
    selected.write_text("TELEGRAM_API_ID=101\nTELEGRAM_API_HASH=file\nENV_TEST_MARKER=file\n")
    result = run_probe(
        tmp_path,
        TELEGRAM_ENV_FILE=str(selected),
        TELEGRAM_API_ID="202",
        ENV_TEST_MARKER="inherited",
    )
    assert result.returncode == 0, result.stderr
    data = json.loads(result.stdout)
    assert (data["id"], data["hash"], data["marker"]) == (202, "file", "inherited")


@pytest.mark.parametrize("selection", ["", "  ", "missing-secret-file", ".", "invalid-utf8"])
def test_invalid_selection_fails_without_exposing_path(tmp_path, selection):
    (tmp_path / "invalid-utf8").write_bytes(b"\xff")
    result = run_probe(
        tmp_path,
        TELEGRAM_ENV_FILE=selection,
        TELEGRAM_API_ID="1",
        TELEGRAM_API_HASH="synthetic-secret",
    )
    assert result.returncode != 0
    assert "TELEGRAM_ENV_FILE" in result.stderr
    assert "missing-secret-file" not in result.stderr
    assert "synthetic-secret" not in result.stderr


def test_dotenv_disabled_keeps_inherited_values_and_explicit_session_root(tmp_path):
    selected = tmp_path / "account.env"
    selected.write_text("ENV_TEST_MARKER=file\nTELEGRAM_API_ID=101\nTELEGRAM_API_HASH=file\n")
    result = run_probe(
        tmp_path,
        TELEGRAM_ENV_FILE=str(selected),
        PYTHON_DOTENV_DISABLED="1",
        TELEGRAM_API_ID="202",
        TELEGRAM_API_HASH="inherited",
    )
    assert result.returncode == 0, result.stderr
    data = json.loads(result.stdout)
    assert (data["id"], data["hash"], data["marker"]) == (202, "inherited", None)
    assert data["session"] == str(tmp_path / "sessions/account")


def test_unset_selector_uses_existing_implicit_discovery(tmp_path):
    (tmp_path / ".env").write_text(
        "TELEGRAM_API_ID=202\nTELEGRAM_API_HASH=test\nENV_IMPLICIT_ONLY=loaded\n"
    )
    result = run_probe(tmp_path)
    assert result.returncode == 0, result.stderr
    data = json.loads(result.stdout)
    assert data["selector"] is None
    assert data["implicit"] == "loaded"


def test_unreadable_selection_is_redacted(tmp_path, monkeypatch):
    from telegram_mcp import runtime

    path = tmp_path / "private-name.env"
    path.touch()
    monkeypatch.setenv("TELEGRAM_ENV_FILE", str(path))

    def deny(*args, **kwargs):
        raise PermissionError("private-name.env")

    monkeypatch.setattr("builtins.open", deny)
    with pytest.raises(SystemExit) as exc:
        runtime._load_server_environment()
    assert "TELEGRAM_ENV_FILE" in str(exc.value)
    assert "private-name" not in str(exc.value)
