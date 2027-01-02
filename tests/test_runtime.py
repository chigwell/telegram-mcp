import asyncio
import logging
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from mcp.server.fastmcp import FastMCP
from mcp.shared.exceptions import McpError
from mcp.types import ErrorData, ToolAnnotations
from telethon.sessions import MemorySession, SQLiteSession
from telethon.tl.types import (
    Channel,
    Chat,
    MessageReactions,
    PeerUser,
    ReactionCount,
    ReactionCustomEmoji,
    ReactionEmoji,
    ReactionPaid,
    User,
)

import main
from telegram_mcp import runtime


def _clear_session_env(monkeypatch):
    for key in list(runtime.os.environ):
        if key.startswith("TELEGRAM_SESSION_STRING") or key.startswith("TELEGRAM_SESSION_NAME"):
            monkeypatch.delenv(key, raising=False)


class _FakeTelegramClient:
    def __init__(self, *args, **kwargs):
        self.args = args
        self.kwargs = kwargs


def _tool_names(server):
    return {tool.name for tool in server._tool_manager.list_tools()}


def _synthetic_mcp():
    server = FastMCP("test")

    @server.tool(annotations=ToolAnnotations(title="Read", readOnlyHint=True))
    def read_tool():
        return "read"

    @server.tool(annotations=ToolAnnotations(title="Write", destructiveHint=True))
    def write_tool():
        return "write"

    return server


def test_shared_server_uses_stateless_http_transport():
    """A service restart must not invalidate long-lived Streamable HTTP clients."""
    assert runtime.mcp.settings.stateless_http is True


def test_get_exposed_tools_mode_defaults_to_all(monkeypatch):
    monkeypatch.delenv("TELEGRAM_EXPOSED_TOOLS", raising=False)

    assert runtime._get_exposed_tools_mode() == "all"


def test_apply_exposed_tools_all_keeps_tools():
    server = _synthetic_mcp()

    removed = runtime._apply_exposed_tools_mode(server, "all")

    assert removed == ([], [])
    assert _tool_names(server) == {"read_tool", "write_tool"}


def test_apply_exposed_tools_read_only_removes_non_read_only_tools():
    server = _synthetic_mcp()

    removed = runtime._apply_exposed_tools_mode(server, "read-only")

    assert removed == (["write_tool"], [])
    assert _tool_names(server) == {"read_tool"}


def test_get_exposed_tools_mode_rejects_invalid_value(monkeypatch):
    monkeypatch.setenv("TELEGRAM_EXPOSED_TOOLS", "send-everything")

    with pytest.raises(SystemExit) as excinfo:
        runtime._get_exposed_tools_mode()

    message = str(excinfo.value)
    assert "TELEGRAM_EXPOSED_TOOLS" in message
    assert "all" in message
    assert "read-only" in message


def test_missing_api_credentials_exit_with_readable_error(monkeypatch, capsys):
    monkeypatch.delenv("TELEGRAM_API_ID", raising=False)
    monkeypatch.delenv("TELEGRAM_API_HASH", raising=False)

    with pytest.raises(SystemExit) as excinfo:
        runtime._require_api_credentials()

    assert excinfo.value.code == 1
    err = capsys.readouterr().err
    assert "TELEGRAM_API_ID and TELEGRAM_API_HASH must be set" in err
    assert "my.telegram.org" in err  # hint, not a bare traceback


def test_non_integer_api_id_exits_with_readable_error(monkeypatch, capsys):
    monkeypatch.setenv("TELEGRAM_API_ID", "not-a-number")
    monkeypatch.setenv("TELEGRAM_API_HASH", "hash")

    with pytest.raises(SystemExit):
        runtime._require_api_credentials()

    assert "TELEGRAM_API_ID must be an integer" in capsys.readouterr().err


def _synthetic_mcp_with_two_writes():
    server = _synthetic_mcp()

    @server.tool(annotations=ToolAnnotations(title="Send", destructiveHint=True))
    def send_tool():
        return "send"

    return server


def test_get_exposed_tools_mode_normalises_allowlist(monkeypatch):
    monkeypatch.setenv("TELEGRAM_EXPOSED_TOOLS", " Read-Only+ send_tool , write_tool ")

    assert runtime._get_exposed_tools_mode() == "read-only+send_tool,write_tool"


def test_apply_exposed_tools_allowlist_keeps_named_write_tools():
    server = _synthetic_mcp_with_two_writes()

    removed = runtime._apply_exposed_tools_mode(server, "read-only+send_tool")

    assert removed == (["write_tool"], [])
    assert _tool_names(server) == {"read_tool", "send_tool"}


def test_apply_exposed_tools_allowlist_rejects_unknown_tool():
    server = _synthetic_mcp_with_two_writes()

    with pytest.raises(SystemExit) as excinfo:
        runtime._apply_exposed_tools_mode(server, "read-only+send_mesage")

    assert "send_mesage" in str(excinfo.value)
    assert "underscores" not in str(excinfo.value)
    assert _tool_names(server) == {"read_tool", "write_tool", "send_tool"}


def test_get_exposed_tools_mode_rejects_allowlist_with_all():
    with pytest.raises(SystemExit) as excinfo:
        runtime._get_exposed_tools_mode("all+send_tool")

    assert "read-only" in str(excinfo.value)


def test_get_exposed_tools_mode_rejects_empty_allowlist():
    with pytest.raises(SystemExit) as excinfo:
        runtime._get_exposed_tools_mode("read-only+")

    assert "at least one tool" in str(excinfo.value)


# --- "-" exclusion list -----------------------------------------------------


@pytest.mark.parametrize(
    "value, expected",
    [
        # Every form that was valid before the "-" list existed normalises as before.
        ("all", "all"),
        (" ALL ", "all"),
        ("read-only", "read-only"),
        ("Read-Only", "read-only"),
        ("read-only+send_tool", "read-only+send_tool"),
        ("read-only+send_tool,,write_tool,", "read-only+send_tool,write_tool"),
        ("read-only+send_tool,send_tool", "read-only+send_tool,send_tool"),
        ("read-only+read_tool", "read-only+read_tool"),
        # New forms.
        ("all-write_tool", "all-write_tool"),
        (" All- write_tool , send_tool ", "all-write_tool,send_tool"),
        ("all-write_tool,write_tool", "all-write_tool,write_tool"),
        ("read-only-read_tool", "read-only-read_tool"),
        ("read-only+send_tool-read_tool", "read-only+send_tool-read_tool"),
        ("read-only+send_tool,write_tool-read_tool,", "read-only+send_tool,write_tool-read_tool"),
        ("none+send_tool", "none+send_tool"),
        (" NONE+ read_tool , send_tool , ", "none+read_tool,send_tool"),
    ],
)
def test_get_exposed_tools_mode_normalises(value, expected):
    assert runtime._get_exposed_tools_mode(value) == expected


def test_parse_exposed_tools_mode_reads_env(monkeypatch):
    monkeypatch.setenv("TELEGRAM_EXPOSED_TOOLS", "Read-Only+send_tool-read_tool")

    assert runtime._parse_exposed_tools_mode() == ("read-only", ["send_tool"], ["read_tool"])

    monkeypatch.delenv("TELEGRAM_EXPOSED_TOOLS")
    assert runtime._parse_exposed_tools_mode() == ("all", [], [])


@pytest.mark.parametrize(
    "value",
    ["", "allx", "read-onlyx", "read_only", "readonly-write_tool", "-write_tool"],
)
def test_get_exposed_tools_mode_rejects_unknown_base(value):
    with pytest.raises(SystemExit) as excinfo:
        runtime._get_exposed_tools_mode(value)

    assert "Expected one of: all, read-only, none+tool,tool." in str(excinfo.value)


@pytest.mark.parametrize("value", ["none", "none-read_tool"])
def test_get_exposed_tools_mode_rejects_none_without_allowlist(value):
    with pytest.raises(SystemExit) as excinfo:
        runtime._get_exposed_tools_mode(value)

    assert "requires a '+tool,tool' allowlist" in str(excinfo.value)


def test_get_exposed_tools_mode_rejects_empty_none_allowlist():
    with pytest.raises(SystemExit) as excinfo:
        runtime._get_exposed_tools_mode("none+")

    assert "at least one tool" in str(excinfo.value)


def test_get_exposed_tools_mode_rejects_exclusions_with_none():
    with pytest.raises(SystemExit) as excinfo:
        runtime._get_exposed_tools_mode("none+send_tool-write_tool")

    message = str(excinfo.value)
    assert "cannot be used with none" in message
    assert "underscores" in message


@pytest.mark.parametrize("value", ["all-", "read-only-", "read-only+send_tool-", "all- , "])
def test_get_exposed_tools_mode_rejects_empty_exclusions(value):
    with pytest.raises(SystemExit) as excinfo:
        runtime._get_exposed_tools_mode(value)

    assert "'-' exclusion list must name at least one tool" in str(excinfo.value)


def test_get_exposed_tools_mode_rejects_empty_allowlist_before_exclusions():
    with pytest.raises(SystemExit) as excinfo:
        runtime._get_exposed_tools_mode("read-only+-read_tool")

    assert "at least one tool" in str(excinfo.value)
    assert "'+'" in str(excinfo.value)


def test_get_exposed_tools_mode_rejects_allowlist_with_all_and_exclusions():
    with pytest.raises(SystemExit) as excinfo:
        runtime._get_exposed_tools_mode("all+send_tool-write_tool")

    assert "only valid with read-only" in str(excinfo.value)


def test_get_exposed_tools_mode_rejects_tool_in_both_lists():
    with pytest.raises(SystemExit) as excinfo:
        runtime._get_exposed_tools_mode("read-only+send_tool,write_tool-write_tool")

    message = str(excinfo.value)
    assert "both exposed with '+' and excluded with '-'" in message
    assert "write_tool" in message


@pytest.mark.parametrize(
    "value", ["read-only-read_tool+send_tool", "all-write_tool-send_tool", "all-write_tool+"]
)
def test_get_exposed_tools_mode_rejects_misordered_or_repeated_lists(value):
    with pytest.raises(SystemExit) as excinfo:
        runtime._get_exposed_tools_mode(value)

    assert "one '+' list followed by one '-' list" in str(excinfo.value)


def test_apply_exposed_tools_all_with_exclusions_removes_only_named_tools():
    server = _synthetic_mcp_with_two_writes()

    result = runtime._apply_exposed_tools_mode(server, "all-write_tool")

    assert result == ([], ["write_tool"])
    assert _tool_names(server) == {"read_tool", "send_tool"}


def test_apply_exposed_tools_all_can_exclude_read_only_tools():
    server = _synthetic_mcp_with_two_writes()

    result = runtime._apply_exposed_tools_mode(server, "all-read_tool,send_tool")

    assert result == ([], ["read_tool", "send_tool"])
    assert _tool_names(server) == {"write_tool"}


def test_apply_exposed_tools_exclusions_accept_repeated_names():
    server = _synthetic_mcp_with_two_writes()

    result = runtime._apply_exposed_tools_mode(server, "all-write_tool,write_tool")

    assert result == ([], ["write_tool"])
    assert _tool_names(server) == {"read_tool", "send_tool"}


def test_apply_exposed_tools_read_only_with_exclusions_hides_read_tools():
    server = _synthetic_mcp_with_two_writes()

    result = runtime._apply_exposed_tools_mode(server, "read-only-read_tool")

    assert result == (["write_tool", "send_tool"], ["read_tool"])
    assert _tool_names(server) == set()


def test_apply_exposed_tools_allowlist_and_exclusions_combine():
    server = _synthetic_mcp_with_two_writes()

    result = runtime._apply_exposed_tools_mode(server, "read-only+send_tool-read_tool")

    assert result == (["write_tool"], ["read_tool"])
    assert _tool_names(server) == {"send_tool"}


def test_apply_exposed_tools_allowlist_accepts_already_exposed_tool():
    """Unchanged behaviour: naming a read-only tool after '+' is harmless."""
    server = _synthetic_mcp_with_two_writes()

    result = runtime._apply_exposed_tools_mode(server, "read-only+read_tool,send_tool")

    assert result == (["write_tool"], [])
    assert _tool_names(server) == {"read_tool", "send_tool"}


@pytest.mark.parametrize(
    "mode", ["all-write_tol", "read-only-read_tol", "read-only+send_tool-read_tol"]
)
def test_apply_exposed_tools_exclusions_reject_unknown_tool(mode):
    server = _synthetic_mcp_with_two_writes()

    with pytest.raises(SystemExit) as excinfo:
        runtime._apply_exposed_tools_mode(server, mode)

    message = str(excinfo.value)
    assert "exclusion list: unknown tool(s)" in message
    assert "_tol" in message
    assert _tool_names(server) == {"read_tool", "write_tool", "send_tool"}


@pytest.mark.parametrize(
    "mode, expected",
    [
        ("read-only-write_tool", "write_tool is already hidden by read-only; remove it"),
        (
            "read-only-send_tool,write_tool",
            "send_tool, write_tool are already hidden by read-only; remove them",
        ),
    ],
)
def test_apply_exposed_tools_rejects_excluding_already_hidden_tool(mode, expected):
    server = _synthetic_mcp_with_two_writes()

    with pytest.raises(SystemExit) as excinfo:
        runtime._apply_exposed_tools_mode(server, mode)

    message = str(excinfo.value)
    assert expected in message
    assert "underscores" not in message
    assert _tool_names(server) == {"read_tool", "write_tool", "send_tool"}


def test_apply_exposed_tools_hints_at_hyphen_typo_in_allowlist_name():
    """'+send-tool' splits into '+send' and '-tool'; the error says why."""
    server = _synthetic_mcp_with_two_writes()

    with pytest.raises(SystemExit) as excinfo:
        runtime._apply_exposed_tools_mode(server, "read-only+send-tool")

    message = str(excinfo.value)
    assert "allowlist: unknown tool(s) send." in message
    assert "Tool names use underscores; '-' starts the exclusion list." in message
    assert _tool_names(server) == {"read_tool", "write_tool", "send_tool"}


def test_apply_exposed_tools_hints_at_hyphen_typo_between_allowlist_names():
    """'+send_tool-write_tool' meant two '+' names, not an exclusion."""
    server = _synthetic_mcp_with_two_writes()

    with pytest.raises(SystemExit) as excinfo:
        runtime._apply_exposed_tools_mode(server, "read-only+send_tool-write_tool")

    message = str(excinfo.value)
    assert "write_tool is already hidden by read-only" in message
    assert "Tool names use underscores; '-' starts the exclusion list." in message
    assert _tool_names(server) == {"read_tool", "write_tool", "send_tool"}


def _copy_of_registered_tools():
    server = FastMCP("copy")
    for tool in runtime.mcp._tool_manager.list_tools():
        server._tool_manager._tools[tool.name] = tool
    return server


@pytest.mark.parametrize(
    "mode",
    [
        "all-delete_message,delete_messages_bulk",
        "read-only-get_participants",
        "read-only+send_message,reply_to_message-get_participants",
    ],
)
def test_apply_exposed_tools_exclusions_on_registered_tools(mode):
    server = _copy_of_registered_tools()
    before = _tool_names(server)
    selected = runtime._parse_exposed_tools_mode(mode)
    read_only = {
        tool.name
        for tool in server._tool_manager.list_tools()
        if getattr(tool.annotations, "readOnlyHint", False)
    }
    base_exposed = before if selected.base == "all" else read_only | set(selected.allowlist)

    hidden, excluded = runtime._apply_exposed_tools_mode(server, mode)

    assert _tool_names(server) == base_exposed - set(selected.exclusions)
    assert sorted(excluded) == sorted(selected.exclusions)
    assert set(hidden) == before - base_exposed


def test_apply_exposed_tools_none_allowlist_exposes_only_named_tools():
    server = _synthetic_mcp_with_two_writes()

    result = runtime._apply_exposed_tools_mode(server, "none+send_tool")

    assert _tool_names(server) == {"send_tool"}
    assert sorted(result.hidden) == ["read_tool", "write_tool"]
    assert result.excluded == []


def test_apply_exposed_tools_none_allowlist_rejects_unknown_tool():
    server = _synthetic_mcp_with_two_writes()

    with pytest.raises(SystemExit) as excinfo:
        runtime._apply_exposed_tools_mode(server, "none+send_mesage")

    assert "send_mesage" in str(excinfo.value)
    assert _tool_names(server) == {"read_tool", "write_tool", "send_tool"}


def test_apply_exposed_tools_none_allowlist_on_registered_tools():
    server = _copy_of_registered_tools()
    before = _tool_names(server)

    hidden, excluded = runtime._apply_exposed_tools_mode(
        server, "none+search_public_chats,save_draft"
    )

    assert _tool_names(server) == {"search_public_chats", "save_draft"}
    assert set(hidden) == before - {"search_public_chats", "save_draft"}
    assert excluded == []


def _synthetic_mcp_with_file_tools():
    """A synthetic server exposing tools named like the real file-path tools."""
    server = _synthetic_mcp()

    @server.tool(annotations=ToolAnnotations(title="Send File", destructiveHint=True))
    def send_file():
        return "send_file"

    @server.tool(annotations=ToolAnnotations(title="Upload File", destructiveHint=True))
    def upload_file():
        return "upload_file"

    @server.tool(annotations=ToolAnnotations(title="Send Voice", destructiveHint=True))
    def send_voice():
        return "send_voice"

    return server


@pytest.fixture
def reset_extension_allowlists(monkeypatch):
    """Restore runtime.EXTENSION_ALLOWLISTS after a test rebuilds it."""
    monkeypatch.setattr(runtime, "EXTENSION_ALLOWLISTS", dict(runtime.EXTENSION_ALLOWLISTS))
    yield


def test_get_file_extension_overrides_defaults_to_empty(monkeypatch):
    monkeypatch.delenv("TELEGRAM_FILE_EXTENSIONS", raising=False)

    assert runtime._get_file_extension_overrides() == {}


def test_get_file_extension_overrides_parses_multiple_tools():
    overrides = runtime._get_file_extension_overrides(
        "send_file:.pdf,.png,.jpg;upload_file:.pdf,.png"
    )

    assert overrides == {
        "send_file": {".pdf", ".png", ".jpg"},
        "upload_file": {".pdf", ".png"},
    }


def test_get_file_extension_overrides_is_case_insensitive_and_tolerates_missing_dot():
    overrides = runtime._get_file_extension_overrides("Send_File:.PDF,PNG")

    assert overrides == {"send_file": {".pdf", ".png"}}


def test_get_file_extension_overrides_tolerates_blank_entries():
    overrides = runtime._get_file_extension_overrides(";send_file:.pdf;;upload_file:.png;")

    assert overrides == {"send_file": {".pdf"}, "upload_file": {".png"}}


def test_get_file_extension_overrides_rejects_malformed_entry_without_colon():
    with pytest.raises(SystemExit) as excinfo:
        runtime._get_file_extension_overrides("send_file.pdf")

    assert "TELEGRAM_FILE_EXTENSIONS" in str(excinfo.value)


def test_get_file_extension_overrides_rejects_empty_extension_list():
    with pytest.raises(SystemExit) as excinfo:
        runtime._get_file_extension_overrides("send_file:")

    assert "TELEGRAM_FILE_EXTENSIONS" in str(excinfo.value)
    assert "send_file" in str(excinfo.value)


def test_get_file_extension_overrides_rejects_malformed_extension_token():
    with pytest.raises(SystemExit) as excinfo:
        runtime._get_file_extension_overrides("send_file:.pdf,.p d f")

    assert "TELEGRAM_FILE_EXTENSIONS" in str(excinfo.value)


def test_apply_file_extension_overrides_unset_keeps_current_behaviour(
    monkeypatch, reset_extension_allowlists
):
    monkeypatch.delenv("TELEGRAM_FILE_EXTENSIONS", raising=False)
    server = _synthetic_mcp_with_file_tools()

    result = runtime._apply_file_extension_overrides(server)

    assert result == runtime._DEFAULT_EXTENSION_ALLOWLISTS
    assert runtime.EXTENSION_ALLOWLISTS == runtime._DEFAULT_EXTENSION_ALLOWLISTS
    assert runtime._ensure_extension_allowed("send_file", Path("any.exe")) is None


def test_apply_file_extension_overrides_merges_over_defaults(reset_extension_allowlists):
    server = _synthetic_mcp_with_file_tools()

    result = runtime._apply_file_extension_overrides(server, "send_file:.pdf,.png")

    assert result["send_file"] == {".pdf", ".png"}
    # Untouched defaults for other tools survive the merge.
    assert result["send_voice"] == {".ogg", ".opus"}
    assert runtime._ensure_extension_allowed("send_file", Path("doc.pdf")) is None
    assert runtime._ensure_extension_allowed("send_file", Path("evil.exe")) is not None


def test_apply_file_extension_overrides_replaces_named_default(reset_extension_allowlists):
    server = _synthetic_mcp_with_file_tools()

    result = runtime._apply_file_extension_overrides(server, "send_voice:.mp3")

    assert result["send_voice"] == {".mp3"}
    assert runtime._ensure_extension_allowed("send_voice", Path("clip.ogg")) is not None
    assert runtime._ensure_extension_allowed("send_voice", Path("clip.mp3")) is None


def test_apply_file_extension_overrides_is_case_insensitive_at_check_time(
    reset_extension_allowlists,
):
    server = _synthetic_mcp_with_file_tools()

    runtime._apply_file_extension_overrides(server, "send_file:.pdf")

    assert runtime._ensure_extension_allowed("send_file", Path("DOC.PDF")) is None


def test_apply_file_extension_overrides_rejects_unknown_tool(reset_extension_allowlists):
    server = _synthetic_mcp_with_file_tools()

    with pytest.raises(SystemExit) as excinfo:
        runtime._apply_file_extension_overrides(server, "not_a_real_tool:.pdf")

    assert "not_a_real_tool" in str(excinfo.value)
    assert "TELEGRAM_FILE_EXTENSIONS" in str(excinfo.value)


def test_apply_file_extension_overrides_rejects_malformed_extension(reset_extension_allowlists):
    server = _synthetic_mcp_with_file_tools()

    with pytest.raises(SystemExit) as excinfo:
        runtime._apply_file_extension_overrides(server, "send_file:")

    assert "TELEGRAM_FILE_EXTENSIONS" in str(excinfo.value)


def test_discover_accounts_supports_suffixed_and_default_sessions(monkeypatch):
    _clear_session_env(monkeypatch)
    monkeypatch.setenv("TELEGRAM_SESSION_STRING_WORK", "work-session")
    monkeypatch.setenv("TELEGRAM_SESSION_NAME_PERSONAL", "personal.session")
    monkeypatch.setenv("TELEGRAM_SESSION_STRING", "default-session")
    monkeypatch.setattr(runtime, "TelegramClient", _FakeTelegramClient)
    monkeypatch.setattr(runtime, "StringSession", lambda value: f"StringSession:{value}")

    accounts = runtime._discover_accounts()

    assert sorted(accounts) == ["default", "personal", "work"]
    assert accounts["work"].args[0] == "StringSession:work-session"
    assert accounts["personal"].args[0] == "personal.session"
    assert accounts["default"].args[0] == "StringSession:default-session"


def test_discover_accounts_exits_when_no_sessions_configured(monkeypatch):
    _clear_session_env(monkeypatch)

    with pytest.raises(SystemExit):
        runtime._discover_accounts()


def test_discover_accounts_folds_dash_labels_to_underscores(monkeypatch):
    """MY-WORK and MY_WORK env spellings must land on the same account label."""
    _clear_session_env(monkeypatch)
    monkeypatch.setenv("TELEGRAM_SESSION_STRING_MY-WORK", "work-session")
    monkeypatch.setattr(runtime, "TelegramClient", _FakeTelegramClient)
    monkeypatch.setattr(runtime, "StringSession", lambda value: f"StringSession:{value}")

    accounts = runtime._discover_accounts()

    assert list(accounts) == ["my_work"]
    assert accounts["my_work"].args[0] == "StringSession:work-session"


def _clear_proxy_env(monkeypatch):
    for key in list(runtime.os.environ):
        if key.startswith("TELEGRAM_PROXY_"):
            monkeypatch.delenv(key, raising=False)


def test_build_proxy_returns_none_when_unset(monkeypatch):
    _clear_proxy_env(monkeypatch)
    assert runtime._build_proxy_for_label("default") == (None, None)


def _stub_python_socks(monkeypatch):
    """Make ``import python_socks`` succeed without installing the package."""
    import sys
    import types

    stub = types.ModuleType("python_socks")
    monkeypatch.setitem(sys.modules, "python_socks", stub)


def test_build_proxy_socks5_with_credentials(monkeypatch):
    _clear_proxy_env(monkeypatch)
    _stub_python_socks(monkeypatch)
    monkeypatch.setenv("TELEGRAM_PROXY_TYPE", "socks5")
    monkeypatch.setenv("TELEGRAM_PROXY_HOST", "127.0.0.1")
    monkeypatch.setenv("TELEGRAM_PROXY_PORT", "1080")
    monkeypatch.setenv("TELEGRAM_PROXY_USERNAME", "alice")
    monkeypatch.setenv("TELEGRAM_PROXY_PASSWORD", "secret")
    monkeypatch.setenv("TELEGRAM_PROXY_RDNS", "false")

    proxy, connection = runtime._build_proxy_for_label("default")

    assert connection is None
    assert proxy == {
        "proxy_type": "socks5",
        "addr": "127.0.0.1",
        "port": 1080,
        "rdns": False,
        "username": "alice",
        "password": "secret",
    }


def test_build_proxy_per_label_overrides_default(monkeypatch):
    _clear_proxy_env(monkeypatch)
    _stub_python_socks(monkeypatch)
    monkeypatch.setenv("TELEGRAM_PROXY_TYPE", "socks5")
    monkeypatch.setenv("TELEGRAM_PROXY_HOST", "127.0.0.1")
    monkeypatch.setenv("TELEGRAM_PROXY_PORT", "1080")
    monkeypatch.setenv("TELEGRAM_PROXY_TYPE_WORK", "http")
    monkeypatch.setenv("TELEGRAM_PROXY_HOST_WORK", "proxy.work.example")
    monkeypatch.setenv("TELEGRAM_PROXY_PORT_WORK", "3128")

    proxy, connection = runtime._build_proxy_for_label("work")

    assert connection is None
    assert proxy["proxy_type"] == "http"
    assert proxy["addr"] == "proxy.work.example"
    assert proxy["port"] == 3128


def test_build_proxy_mtproxy_returns_connection_class(monkeypatch):
    _clear_proxy_env(monkeypatch)
    monkeypatch.setenv("TELEGRAM_PROXY_TYPE", "mtproxy")
    monkeypatch.setenv("TELEGRAM_PROXY_HOST", "mtproxy.example")
    monkeypatch.setenv("TELEGRAM_PROXY_PORT", "443")
    monkeypatch.setenv("TELEGRAM_PROXY_SECRET", "ee0123456789abcdef")

    proxy, connection = runtime._build_proxy_for_label("default")

    from telethon.network import ConnectionTcpMTProxyRandomizedIntermediate

    assert proxy == ("mtproxy.example", 443, "ee0123456789abcdef")
    assert connection is ConnectionTcpMTProxyRandomizedIntermediate


def test_build_proxy_rejects_unknown_type(monkeypatch):
    _clear_proxy_env(monkeypatch)
    monkeypatch.setenv("TELEGRAM_PROXY_TYPE", "carrier-pigeon")
    monkeypatch.setenv("TELEGRAM_PROXY_HOST", "127.0.0.1")
    monkeypatch.setenv("TELEGRAM_PROXY_PORT", "1080")

    with pytest.raises(runtime.ValidationError, match="Invalid TELEGRAM_PROXY_TYPE"):
        runtime._build_proxy_for_label("default")


def test_build_proxy_requires_host_and_port(monkeypatch):
    _clear_proxy_env(monkeypatch)
    monkeypatch.setenv("TELEGRAM_PROXY_TYPE", "socks5")

    with pytest.raises(runtime.ValidationError, match="HOST and TELEGRAM_PROXY_PORT"):
        runtime._build_proxy_for_label("default")


def test_build_proxy_rejects_non_integer_port(monkeypatch):
    _clear_proxy_env(monkeypatch)
    monkeypatch.setenv("TELEGRAM_PROXY_TYPE", "socks5")
    monkeypatch.setenv("TELEGRAM_PROXY_HOST", "127.0.0.1")
    monkeypatch.setenv("TELEGRAM_PROXY_PORT", "not-a-port")

    with pytest.raises(runtime.ValidationError, match="must be an integer"):
        runtime._build_proxy_for_label("default")


def test_build_proxy_mtproxy_requires_secret(monkeypatch):
    _clear_proxy_env(monkeypatch)
    monkeypatch.setenv("TELEGRAM_PROXY_TYPE", "mtproxy")
    monkeypatch.setenv("TELEGRAM_PROXY_HOST", "mtproxy.example")
    monkeypatch.setenv("TELEGRAM_PROXY_PORT", "443")

    with pytest.raises(runtime.ValidationError, match="SECRET"):
        runtime._build_proxy_for_label("default")


def test_build_proxy_socks_requires_python_socks(monkeypatch):
    _clear_proxy_env(monkeypatch)
    monkeypatch.setenv("TELEGRAM_PROXY_TYPE", "socks5")
    monkeypatch.setenv("TELEGRAM_PROXY_HOST", "127.0.0.1")
    monkeypatch.setenv("TELEGRAM_PROXY_PORT", "1080")

    import builtins

    real_import = builtins.__import__

    def fake_import(name, *args, **kwargs):
        if name == "python_socks":
            raise ImportError("simulated missing python-socks")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", fake_import)

    with pytest.raises(runtime.ValidationError, match="python-socks"):
        runtime._build_proxy_for_label("default")


def test_discover_accounts_passes_proxy_kwargs_to_client(monkeypatch):
    _clear_session_env(monkeypatch)
    _clear_proxy_env(monkeypatch)
    monkeypatch.setenv("TELEGRAM_SESSION_STRING", "default-session")
    monkeypatch.setenv("TELEGRAM_PROXY_TYPE", "mtproxy")
    monkeypatch.setenv("TELEGRAM_PROXY_HOST", "mtproxy.example")
    monkeypatch.setenv("TELEGRAM_PROXY_PORT", "443")
    monkeypatch.setenv("TELEGRAM_PROXY_SECRET", "ee0123456789abcdef")
    monkeypatch.setattr(runtime, "TelegramClient", _FakeTelegramClient)
    monkeypatch.setattr(runtime, "StringSession", lambda value: f"StringSession:{value}")

    accounts = runtime._discover_accounts()

    client = accounts["default"]
    assert client.kwargs["proxy"] == ("mtproxy.example", 443, "ee0123456789abcdef")
    from telethon.network import ConnectionTcpMTProxyRandomizedIntermediate

    assert client.kwargs["connection"] is ConnectionTcpMTProxyRandomizedIntermediate


def test_discover_accounts_passes_device_identity_kwargs_to_client(monkeypatch):
    _clear_session_env(monkeypatch)
    _clear_proxy_env(monkeypatch)
    for key in ("TELEGRAM_DEVICE_MODEL", "TELEGRAM_SYSTEM_VERSION", "TELEGRAM_APP_VERSION"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("TELEGRAM_SESSION_STRING", "default-session")
    monkeypatch.setenv("TELEGRAM_DEVICE_MODEL", "Telegram MCP")
    monkeypatch.setenv("TELEGRAM_APP_VERSION", "3.1")
    monkeypatch.setattr(runtime, "TelegramClient", _FakeTelegramClient)
    monkeypatch.setattr(runtime, "StringSession", lambda value: f"StringSession:{value}")

    accounts = runtime._discover_accounts()

    client = accounts["default"]
    assert client.kwargs["device_model"] == "Telegram MCP"
    assert client.kwargs["app_version"] == "3.1"
    assert "system_version" not in client.kwargs


def test_get_client_single_and_multi_account_paths(monkeypatch):
    only = object()
    monkeypatch.setattr(runtime, "clients", {"only": only})
    assert runtime.get_client() is only
    assert runtime.is_multi_mode() is False

    work = object()
    personal = object()
    monkeypatch.setattr(runtime, "clients", {"work": work, "personal": personal})
    assert runtime.is_multi_mode() is True
    assert runtime.get_client("WORK") is work
    with pytest.raises(ValueError, match="Account is required"):
        runtime.get_client()
    with pytest.raises(ValueError, match="Unknown account"):
        runtime.get_client("missing")


@pytest.mark.asyncio
async def test_with_account_routes_single_multi_and_readonly(monkeypatch):
    async def tool(account=None):
        return account or "single"

    monkeypatch.setattr(runtime, "clients", {"default": object()})
    assert await runtime.with_account(readonly=False)(tool)() == "single"

    monkeypatch.setattr(runtime, "clients", {"work": object(), "personal": object()})
    assert await runtime.with_account(readonly=False)(tool)() == (
        "Error: 'account' is required. Available accounts: work, personal"
    )
    assert await runtime.with_account(readonly=False)(tool)(account="work") == "work"
    assert (
        await runtime.with_account(readonly=True)(tool)() == "[work]\nwork\n\n[personal]\npersonal"
    )


@pytest.fixture(autouse=True)
def _reset_reconnect_state(monkeypatch):
    """Reconnect state is keyed by id(client), which CPython reuses across tests."""
    monkeypatch.setattr(runtime, "_last_conn_verified", {})
    monkeypatch.setattr(runtime, "_conn_locks", {})
    monkeypatch.setattr(runtime, "_last_reconnect_failure", {})


class _ConnectivityClient:
    def __init__(self, *, connected=True, authorized=True, ping_error=None):
        self.connected = connected
        self.authorized = authorized
        self.ping_error = ping_error
        self.calls = []

    def is_connected(self):
        self.calls.append("is_connected")
        return self.connected

    async def disconnect(self):
        self.calls.append("disconnect")

    async def connect(self):
        self.calls.append("connect")
        self.connected = True

    async def is_user_authorized(self):
        self.calls.append("is_user_authorized")
        return self.authorized

    async def start(self):
        self.calls.append("start")
        self.authorized = True

    async def catch_up(self):
        self.calls.append("catch_up")

    async def __call__(self, _request):
        self.calls.append("ping")
        if self.ping_error:
            raise self.ping_error
        return "ok"


@pytest.mark.asyncio
async def test_ensure_connected_reconnects_disconnected_client(monkeypatch):
    client = _ConnectivityClient(connected=False, authorized=True)
    monkeypatch.setattr(runtime, "_last_conn_verified", {})

    await runtime.ensure_connected(client)

    assert client.calls == [
        "is_connected",
        "disconnect",
        "connect",
        "is_user_authorized",
        "catch_up",
    ]
    assert runtime._last_conn_verified[id(client)] > 0


@pytest.mark.asyncio
async def test_force_reconnect_never_starts_interactive_login(monkeypatch):
    client = _ConnectivityClient(connected=False, authorized=False)
    monkeypatch.setattr(runtime, "_last_conn_verified", {})

    with pytest.raises(RuntimeError, match="not authorized after reconnect") as excinfo:
        await runtime._force_reconnect(client)

    assert "session_string_generator.py" in str(excinfo.value)
    assert "start" not in client.calls
    assert "catch_up" not in client.calls
    # The unauthorized connection is dropped so the next tool call reconnects
    # and reports the same error instead of reusing a half-open session.
    assert client.calls == ["disconnect", "connect", "is_user_authorized", "disconnect"]
    assert id(client) not in runtime._last_conn_verified


@pytest.mark.asyncio
async def test_ensure_connected_surfaces_revoked_session(monkeypatch):
    client = _ConnectivityClient(connected=False, authorized=False)
    monkeypatch.setattr(runtime, "_last_conn_verified", {})

    with pytest.raises(RuntimeError, match="not authorized after reconnect"):
        await runtime.ensure_connected(client)

    assert "start" not in client.calls


@pytest.mark.asyncio
async def test_ensure_connected_pings_and_reconnects_on_failed_ping(monkeypatch):
    client = _ConnectivityClient(connected=True, authorized=True, ping_error=ConnectionError())
    monkeypatch.setattr(runtime, "_last_conn_verified", {})

    await runtime.ensure_connected(client)

    assert "ping" in client.calls
    assert client.calls[-4:] == ["disconnect", "connect", "is_user_authorized", "catch_up"]


@pytest.mark.asyncio
async def test_ensure_connected_skips_recently_verified_client(monkeypatch):
    client = _ConnectivityClient(connected=True)
    monkeypatch.setattr(runtime, "_last_conn_verified", {id(client): runtime.time.time()})

    await runtime.ensure_connected(client)

    assert client.calls == ["is_connected"]


class _SlowConnectClient(_ConnectivityClient):
    async def connect(self):
        await asyncio.sleep(0)
        await super().connect()


@pytest.mark.asyncio
async def test_ensure_connected_reconnects_once_for_concurrent_callers(monkeypatch):
    client = _SlowConnectClient(connected=False)

    await asyncio.gather(*(runtime.ensure_connected(client) for _ in range(3)))

    assert client.calls.count("connect") == 1


class _FailingConnectClient(_ConnectivityClient):
    async def connect(self):
        self.calls.append("connect")
        raise ConnectionError("network down")


@pytest.mark.asyncio
async def test_ensure_connected_replays_failed_reconnect_to_waiters():
    """Callers queued behind a failed reconnect reuse its error instead of retrying (#298)."""
    client = _FailingConnectClient(connected=False)

    results = await asyncio.gather(
        *(runtime.ensure_connected(client) for _ in range(3)), return_exceptions=True
    )

    assert client.calls.count("connect") == 1
    assert client.calls.count("disconnect") == 1
    assert all(isinstance(result, ConnectionError) for result in results)


@pytest.mark.asyncio
async def test_ensure_connected_retries_reconnect_after_cached_failure_goes_stale():
    client = _ConnectivityClient(connected=False, authorized=True)
    stale = runtime.time.time() - 2 * runtime._RECONNECT_FAILURE_TTL
    runtime._last_reconnect_failure[id(client)] = (stale, RuntimeError("old attempt"))

    await runtime.ensure_connected(client)

    assert "connect" in client.calls
    assert id(client) not in runtime._last_reconnect_failure


class _HangingConnectClient(_ConnectivityClient):
    async def connect(self):
        self.calls.append("connect")
        await asyncio.sleep(3600)


class _DuplicatedKeyClient(_ConnectivityClient):
    async def connect(self):
        from telethon.errors import AuthKeyDuplicatedError

        self.calls.append("connect")
        raise AuthKeyDuplicatedError(request=None)


@pytest.mark.asyncio
async def test_force_reconnect_times_out_instead_of_hanging(monkeypatch):
    client = _HangingConnectClient(connected=False, authorized=True)
    monkeypatch.setattr(runtime, "_RECONNECT_TIMEOUT", 0.01)

    with pytest.raises(RuntimeError, match="timed out"):
        await runtime._force_reconnect(client)

    assert "catch_up" not in client.calls


@pytest.mark.asyncio
async def test_force_reconnect_reports_burned_session(monkeypatch):
    client = _DuplicatedKeyClient(connected=False, authorized=True)

    with pytest.raises(RuntimeError, match="no longer usable"):
        await runtime._force_reconnect(client)


class _ResolvingClient:
    def __init__(self, method_name, failures):
        self.method_name = method_name
        self.failures = list(failures)
        self.dialogs_loaded = 0
        self.calls = []

    async def get_dialogs(self):
        self.dialogs_loaded += 1

    async def get_entity(self, identifier):
        return await self._resolve(identifier)

    async def get_input_entity(self, identifier):
        return await self._resolve(identifier)

    async def _resolve(self, identifier):
        self.calls.append(identifier)
        if self.failures:
            raise self.failures.pop(0)
        return f"{self.method_name}:{identifier}"


@pytest.mark.asyncio
async def test_resolve_entity_warms_cache_after_value_error(monkeypatch):
    async def noop(_client):
        return None

    client = _ResolvingClient("entity", [ValueError("cold cache")])
    monkeypatch.setattr(runtime, "ensure_connected", noop)

    assert await runtime.resolve_entity("chat", client) == "entity:chat"
    assert client.dialogs_loaded == 1


@pytest.mark.asyncio
async def test_resolve_input_entity_retries_after_connection_error(monkeypatch):
    async def noop(_client):
        return None

    client = _ResolvingClient("input", [ConnectionError(), ValueError("cold cache")])
    monkeypatch.setattr(runtime, "ensure_connected", noop)

    assert await runtime.resolve_input_entity("chat", client) == "input:chat"
    assert client.dialogs_loaded == 1


@pytest.mark.asyncio
async def test_resolve_input_entity_falls_back_to_marked_id_after_reconnect(monkeypatch):
    async def noop(_client):
        return None

    client = _ResolvingClient(
        "input", [ConnectionError(), ValueError("cold cache"), ValueError("still cold")]
    )
    monkeypatch.setattr(runtime, "ensure_connected", noop)

    assert await runtime.resolve_input_entity(123, client) == "input:-1000000000123"
    assert client.dialogs_loaded == 1
    assert client.calls == [123, 123, 123, -1000000000123]


def test_marked_id_candidates_only_for_positive_integers():
    assert runtime._marked_id_candidates(123) == [-1000000000123, -123]
    assert runtime._marked_id_candidates(0) == []
    assert runtime._marked_id_candidates(-123) == []
    assert runtime._marked_id_candidates("123") == []


@pytest.mark.asyncio
async def test_resolve_entity_tries_marked_id_candidates_after_cache_miss(monkeypatch):
    async def noop(_client):
        return None

    client = _ResolvingClient("entity", [ValueError("not a user"), ValueError("still cold")])
    monkeypatch.setattr(runtime, "ensure_connected", noop)

    assert await runtime.resolve_entity(123, client) == "entity:-1000000000123"
    assert client.dialogs_loaded == 1
    assert client.calls == [123, 123, -1000000000123]


@pytest.mark.asyncio
async def test_missing_numeric_entity_does_not_reload_all_dialogs_on_every_call(monkeypatch):
    async def noop(_client):
        return None

    class MissingClient(_ResolvingClient):
        available = False

        async def _resolve(self, identifier):
            self.calls.append(identifier)
            if self.available:
                return f"entity:{identifier}"
            raise ValueError("unknown peer")

    client = MissingClient("entity", [])
    monkeypatch.setattr(runtime, "ensure_connected", noop)

    for _ in range(2):
        with pytest.raises(ValueError, match="Could not resolve"):
            await runtime.resolve_entity(10001, client)

    assert client.dialogs_loaded == 1
    with pytest.raises(ValueError, match="Could not resolve"):
        await runtime.resolve_entity(10002, client)
    assert client.dialogs_loaded == 1
    runtime._recent_dialog_warm[client] = 0
    with pytest.raises(ValueError, match="Could not resolve"):
        await runtime.resolve_entity(10002, client)
    assert client.dialogs_loaded == 2

    client.available = True
    assert await runtime.resolve_entity(10001, client) == "entity:10001"
    assert client.dialogs_loaded == 2

    client.available = False
    runtime._dialog_warm_attempts[client][10001] = (0, None)
    runtime._recent_dialog_warm[client] = 0
    with pytest.raises(ValueError, match="Could not resolve"):
        await runtime.resolve_entity(10001, client)
    assert client.dialogs_loaded == 3


@pytest.mark.asyncio
async def test_recent_startup_dialog_warm_skips_duplicate_scan(monkeypatch):
    async def noop(_client):
        return None

    class MissingClient(_ResolvingClient):
        async def _resolve(self, identifier):
            raise ValueError("unknown peer")

    client = MissingClient("entity", [])
    monkeypatch.setattr(runtime, "ensure_connected", noop)
    runtime.record_dialog_warm(client)

    with pytest.raises(ValueError, match="Could not resolve"):
        await runtime.resolve_entity(10001, client)
    assert client.dialogs_loaded == 0

    runtime._recent_dialog_warm[client] = 0
    with pytest.raises(ValueError, match="Could not resolve"):
        await runtime.resolve_entity(10001, client)
    assert client.dialogs_loaded == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel_first", [False, True])
async def test_concurrent_missing_numeric_entity_shares_dialog_warm(monkeypatch, cancel_first):
    async def noop(_client):
        return None

    started = asyncio.Event()
    release = asyncio.Event()

    class MissingClient(_ResolvingClient):
        async def get_dialogs(self):
            self.dialogs_loaded += 1
            started.set()
            await release.wait()

        async def _resolve(self, identifier):
            raise ValueError("unknown peer")

    client = MissingClient("entity", [])
    monkeypatch.setattr(runtime, "ensure_connected", noop)

    first = asyncio.create_task(runtime.resolve_entity(10001, client))
    await started.wait()
    second = asyncio.create_task(runtime.resolve_entity(10001, client))
    await asyncio.sleep(0)
    if cancel_first:
        first.cancel()
    release.set()
    results = await asyncio.gather(first, second, return_exceptions=True)
    assert isinstance(results[0], asyncio.CancelledError if cancel_first else ValueError)
    assert isinstance(results[1], ValueError)
    assert client.dialogs_loaded == 1


@pytest.mark.asyncio
async def test_resolve_input_entity_tries_marked_id_candidates_after_cache_miss(monkeypatch):
    async def noop(_client):
        return None

    client = _ResolvingClient("input", [ValueError("not a user"), ValueError("still cold")])
    monkeypatch.setattr(runtime, "ensure_connected", noop)

    assert await runtime.resolve_input_entity(123, client) == "input:-1000000000123"
    assert client.dialogs_loaded == 1
    assert client.calls == [123, 123, -1000000000123]


def test_json_serializer_handles_supported_and_unsupported_values():
    dt = datetime(2026, 1, 2, 3, 4, tzinfo=timezone.utc)
    assert runtime.json_serializer(dt) == "2026-01-02T03:04:00+00:00"
    assert runtime.json_serializer(b"hello\xff") == "hello�"
    with pytest.raises(TypeError):
        runtime.json_serializer(object())


def test_entity_type_filter_and_formatting_helpers():
    user = User(
        id=1,
        is_self=False,
        contact=False,
        mutual_contact=False,
        deleted=False,
        bot=False,
        bot_chat_history=False,
        bot_nochats=False,
        verified=False,
        restricted=False,
        min=False,
        bot_inline_geo=False,
        support=False,
        scam=False,
        apply_min_photo=False,
        fake=False,
        bot_attach_menu=False,
        premium=False,
        attach_menu_enabled=False,
        bot_can_edit=False,
        close_friend=False,
        stories_hidden=False,
        stories_unavailable=False,
        access_hash=1,
        first_name="John",
        last_name="Doe",
        username="jdoe",
        phone="123",
    )
    chat = Chat(
        id=2, title="Group\x00Name", photo=None, participants_count=3, date=None, version=1
    )
    channel = Channel(
        id=3,
        title="Channel",
        photo=None,
        date=None,
        creator=False,
        left=False,
        broadcast=True,
        verified=False,
        megagroup=False,
        restricted=False,
        signatures=False,
        min=False,
        scam=False,
        has_link=False,
        has_geo=False,
        slowmode_enabled=False,
        call_active=False,
        call_not_empty=False,
        fake=False,
        gigagroup=False,
        noforwards=False,
        join_to_send=False,
        join_request=False,
        forum=False,
        stories_hidden=False,
        stories_hidden_min=False,
        stories_unavailable=False,
        access_hash=1,
    )
    supergroup = Channel(
        id=4,
        title="Super",
        photo=None,
        date=None,
        creator=False,
        left=False,
        broadcast=False,
        verified=False,
        megagroup=True,
        restricted=False,
        signatures=False,
        min=False,
        scam=False,
        has_link=False,
        has_geo=False,
        slowmode_enabled=False,
        call_active=False,
        call_not_empty=False,
        fake=False,
        gigagroup=False,
        noforwards=False,
        join_to_send=False,
        join_request=False,
        forum=False,
        stories_hidden=False,
        stories_hidden_min=False,
        stories_unavailable=False,
        access_hash=1,
    )

    assert runtime.get_entity_type(user) == "User"
    assert runtime.get_entity_filter_type(user) == "user"
    assert runtime.get_entity_type(chat) == "Group (Basic)"
    assert runtime.get_entity_filter_type(chat) == "group"
    assert runtime.get_entity_type(channel) == "Channel"
    assert runtime.get_entity_filter_type(channel) == "channel"
    assert runtime.get_entity_type(supergroup) == "Supergroup"
    assert runtime.get_entity_filter_type(supergroup) == "group"
    assert runtime.get_entity_filter_type(object()) is None
    assert runtime.get_marked_id(user) == 1
    assert runtime.get_marked_id(chat) == -2
    assert runtime.get_marked_id(channel) == -1000000000003
    assert runtime.get_marked_id(supergroup) == -1000000000004

    assert runtime.format_entity(user) == {
        "id": 1,
        "name": "John Doe",
        "type": "user",
        "username": "jdoe",
        "phone": "123",
    }
    assert runtime.format_entity(chat) == {"id": -2, "name": "GroupName", "type": "group"}
    assert runtime.format_entity(channel) == {
        "id": -1000000000003,
        "name": "Channel",
        "type": "channel",
    }


def test_message_formatting_sender_and_engagement_helpers():
    message = SimpleNamespace(
        id=42,
        date=datetime(2026, 1, 1, tzinfo=timezone.utc),
        message="hello\x00world",
        from_id=PeerUser(user_id=99),
        media=SimpleNamespace(),
        sender=SimpleNamespace(first_name="Jane", last_name="Doe"),
        views=10,
        forwards=2,
        reactions=SimpleNamespace(results=[SimpleNamespace(count=3), SimpleNamespace(count=None)]),
    )

    formatted = runtime.format_message(message)
    assert formatted["from_id"] == 99
    assert formatted["has_media"] is True
    assert formatted["text"] == "helloworld"
    assert runtime.get_sender_name(message) == "Jane Doe"
    assert runtime.get_sender_name(SimpleNamespace(sender=None)) == "Unknown"
    assert (
        runtime.get_sender_name(SimpleNamespace(sender=SimpleNamespace(title="A\nGroup")))
        == "A Group"
    )
    assert runtime.get_engagement_info(message) == " | views:10, forwards:2, reactions:3"
    assert runtime.get_engagement_dict(message) == {"views": 10, "forwards": 2, "reactions": 3}
    assert runtime.get_engagement_info(SimpleNamespace()) == ""
    assert runtime.get_engagement_dict(SimpleNamespace()) is None


@pytest.mark.parametrize(
    ("message", "expected", "text"),
    [
        (
            SimpleNamespace(views=0, forwards=0),
            {"views": 0, "forwards": 0},
            " | views:0, forwards:0",
        ),
        (SimpleNamespace(reactions=SimpleNamespace()), {"reactions": 0}, " | reactions:0"),
        (SimpleNamespace(views=None, forwards=4), {"forwards": 4}, " | forwards:4"),
    ],
)
def test_engagement_formats_preserve_zero_and_missing_values(message, expected, text):
    assert runtime.get_engagement_dict(message) == expected
    assert runtime.get_engagement_info(message) == text


def _reactions(*counts):
    return MessageReactions(results=list(counts))


@pytest.mark.parametrize(
    ("reactions", "expected"),
    [
        (
            _reactions(
                ReactionCount(reaction=ReactionEmoji(emoticon="👍"), count=4),
                ReactionCount(reaction=ReactionEmoji(emoticon="🔥"), count=2, chosen_order=0),
            ),
            {"reactions": 6, "my_reaction": "🔥"},
        ),
        (
            _reactions(
                ReactionCount(
                    reaction=ReactionCustomEmoji(document_id=5368324170671202286),
                    count=1,
                    chosen_order=1,
                ),
                ReactionCount(reaction=ReactionEmoji(emoticon="❤"), count=3, chosen_order=0),
                ReactionCount(reaction=ReactionPaid(), count=5, chosen_order=2),
            ),
            {"reactions": 9, "my_reaction": "❤ custom:5368324170671202286 paid"},
        ),
        (
            _reactions(ReactionCount(reaction=ReactionEmoji(emoticon="👍"), count=4)),
            {"reactions": 4},
        ),
    ],
)
def test_engagement_dict_reports_own_reactions(reactions, expected):
    message = SimpleNamespace(reactions=reactions)
    assert runtime.get_engagement_dict(message) == expected
    if "my_reaction" in expected:
        assert f"my_reaction:{expected['my_reaction']}" in runtime.get_engagement_info(message)
    else:
        assert "my_reaction" not in runtime.get_engagement_info(message)


def test_log_and_format_error_returns_custom_and_generated_messages(caplog):
    custom = runtime.log_and_format_error(
        "validate_user",
        runtime.ValidationError("bad"),
        prefix="VALIDATION-001",
        user_message="bad input",
        user_id="abc",
    )
    assert custom == "bad input"

    generated = runtime.log_and_format_error("get_chat", RuntimeError("boom"))
    assert "code: CHAT-ERR-" in generated
    assert "mcp_errors.log" not in generated


def test_path_helper_edges(tmp_path, monkeypatch):
    root = tmp_path / "root"
    root.mkdir()
    file_root = root / "allowed.txt"
    file_root.write_text("ok", encoding="utf-8")

    assert runtime._dedupe_paths([root, root, file_root]) == [root, file_root]
    assert runtime._contains_forbidden_path_patterns("   ") == "Path must not be empty."
    assert "wildcard" in runtime._contains_forbidden_path_patterns("*.txt")
    assert runtime._contains_forbidden_path_patterns("safe/name.txt") is None
    with pytest.raises(ValueError, match="Unsupported root URI scheme"):
        runtime._coerce_root_uri_to_path("https://example.com/root")
    assert runtime._coerce_root_uri_to_path(root.as_uri()) == root.resolve()
    assert runtime._path_is_within_root(file_root.resolve(), file_root.resolve()) is True
    assert runtime._path_is_within_root(root.resolve(), file_root.resolve()) is False
    assert runtime._first_resolution_root([file_root.resolve()]) == root.resolve()
    assert runtime._ensure_extension_allowed("send_sticker", root / "bad.txt").startswith(
        "File extension is not allowed"
    )
    assert runtime._ensure_extension_allowed("send_file", root / "any.txt") is None

    too_big = root / "big.bin"
    too_big.write_bytes(b"12345")
    monkeypatch.setitem(runtime.MAX_FILE_BYTES, "tiny_tool", 4)
    assert runtime._ensure_size_within_limit("tiny_tool", too_big).startswith("File is too large")
    assert runtime._ensure_size_within_limit("unknown_tool", too_big) is None


@pytest.mark.asyncio
async def test_more_file_resolution_edges(tmp_path, monkeypatch):
    root = (tmp_path / "root").resolve()
    root.mkdir()
    nested = root / "nested"
    nested.mkdir()
    file_path = nested / "file.txt"
    file_path.write_text("ok", encoding="utf-8")
    monkeypatch.setattr(runtime, "SERVER_ALLOWED_ROOTS", [root])

    resolved, error = await runtime._resolve_readable_file_path(
        raw_path="missing.txt", ctx=None, tool_name="send_file"
    )
    assert resolved is None
    assert error == "File not found: missing.txt"

    resolved, error = await runtime._resolve_readable_file_path(
        raw_path="nested", ctx=None, tool_name="send_file"
    )
    assert resolved is None
    assert "Path is not a file" in error

    out_path, error = await runtime._resolve_writable_file_path(
        raw_path="nested/out.bin",
        default_filename="ignored.bin",
        ctx=None,
        tool_name="download_media",
    )
    assert error is None
    assert out_path == (root / "nested" / "out.bin").resolve()

    out_path, error = await runtime._resolve_writable_file_path(
        raw_path="../outside.bin",
        default_filename="ignored.bin",
        ctx=None,
        tool_name="download_media",
    )
    assert out_path is None
    assert error == "Path traversal is not allowed."

    out_path, error = await runtime._resolve_writable_file_path(
        raw_path=str(tmp_path / "outside.bin"),
        default_filename="ignored.bin",
        ctx=None,
        tool_name="download_media",
    )
    assert out_path is None
    assert error == "Path is outside allowed roots."


@pytest.mark.asyncio
async def test_resolve_writable_file_path_default_avoids_nested_downloads(tmp_path, monkeypatch):
    downloads_root = (tmp_path / "Downloads").resolve()
    downloads_root.mkdir()
    monkeypatch.setattr(runtime, "SERVER_ALLOWED_ROOTS", [downloads_root])
    monkeypatch.delenv("TELEGRAM_DOWNLOAD_SUBDIR", raising=False)

    out_path, error = await runtime._resolve_writable_file_path(
        raw_path=None,
        default_filename="photo.jpg",
        ctx=None,
        tool_name="download_media",
    )
    assert error is None
    assert out_path == downloads_root / "photo.jpg"


@pytest.mark.asyncio
async def test_resolve_writable_file_path_default_uses_downloads_subdir_on_other_roots(
    tmp_path, monkeypatch
):
    other_root = (tmp_path / "workspace").resolve()
    other_root.mkdir()
    monkeypatch.setattr(runtime, "SERVER_ALLOWED_ROOTS", [other_root])
    monkeypatch.delenv("TELEGRAM_DOWNLOAD_SUBDIR", raising=False)

    out_path, error = await runtime._resolve_writable_file_path(
        raw_path=None,
        default_filename="photo.jpg",
        ctx=None,
        tool_name="download_media",
    )
    assert error is None
    assert out_path == other_root / "downloads" / "photo.jpg"


@pytest.mark.asyncio
async def test_resolve_writable_file_path_custom_and_empty_download_subdir(tmp_path, monkeypatch):
    other_root = (tmp_path / "workspace").resolve()
    other_root.mkdir()
    monkeypatch.setattr(runtime, "SERVER_ALLOWED_ROOTS", [other_root])

    monkeypatch.setenv("TELEGRAM_DOWNLOAD_SUBDIR", "custom_inbox")
    out_path, error = await runtime._resolve_writable_file_path(
        raw_path=None,
        default_filename="doc.pdf",
        ctx=None,
        tool_name="download_media",
    )
    assert error is None
    assert out_path == other_root / "custom_inbox" / "doc.pdf"

    monkeypatch.setenv("TELEGRAM_DOWNLOAD_SUBDIR", "")
    out_path_empty, error = await runtime._resolve_writable_file_path(
        raw_path=None,
        default_filename="doc.pdf",
        ctx=None,
        tool_name="download_media",
    )
    assert error is None
    assert out_path_empty == other_root / "doc.pdf"


def test_roots_unsupported_detection():
    assert runtime._is_roots_unsupported_error(NotImplementedError()) is True
    assert runtime._is_roots_unsupported_error(AttributeError("missing list_roots")) is True
    assert runtime._is_roots_unsupported_error(AttributeError("other")) is False
    assert (
        runtime._is_roots_unsupported_error(
            McpError(ErrorData(code=-32000, message="not implemented"))
        )
        is True
    )
    assert runtime._is_roots_unsupported_error(RuntimeError("boom")) is False


def test_configure_allowed_roots_from_cli_updates_runtime_and_main_alias(tmp_path, monkeypatch):
    root = tmp_path / "root"
    root.mkdir()

    runtime._configure_allowed_roots_from_cli([str(root), str(root)])
    assert runtime.SERVER_ALLOWED_ROOTS == [root.resolve()]

    main._configure_allowed_roots_from_cli([str(root)])
    assert main.SERVER_ALLOWED_ROOTS == [root.resolve()]

    # Fork patch: missing roots are auto-created instead of SystemExit (fixes reboot crash)
    missing = tmp_path / "missing"
    runtime._configure_allowed_roots_from_cli([str(missing)])
    assert missing.exists()
    assert runtime.SERVER_ALLOWED_ROOTS == [missing.resolve()]


def test_main_compatibility_wrappers_are_exported():
    assert main.send_message is not None
    assert main.validate_id is runtime.validate_id
    assert main.log_file_path.endswith("mcp_errors.log")


class _FakeRootsSession:
    def __init__(self, roots):
        self._roots = roots

    async def list_roots(self):
        return SimpleNamespace(roots=list(self._roots))


def _ctx_with_roots(roots):
    return SimpleNamespace(session=_FakeRootsSession(roots))


def test_server_roots_fallback_enabled_parsing(monkeypatch):
    monkeypatch.delenv("TELEGRAM_ALLOW_SERVER_ROOTS_FALLBACK", raising=False)
    assert runtime._server_roots_fallback_enabled() is False
    assert runtime._server_roots_fallback_enabled("1") is True
    assert runtime._server_roots_fallback_enabled("true") is True
    assert runtime._server_roots_fallback_enabled("off") is False
    monkeypatch.setenv("TELEGRAM_ALLOW_SERVER_ROOTS_FALLBACK", "yes")
    assert runtime._server_roots_fallback_enabled() is True


@pytest.mark.asyncio
async def test_empty_client_roots_denies_by_default(tmp_path, monkeypatch):
    root = tmp_path / "root"
    root.mkdir()
    monkeypatch.setattr(runtime, "SERVER_ALLOWED_ROOTS", [root.resolve()])
    monkeypatch.delenv("TELEGRAM_ALLOW_SERVER_ROOTS_FALLBACK", raising=False)

    roots, status = await runtime._get_effective_allowed_roots_with_status(_ctx_with_roots([]))
    assert roots == []
    assert status == runtime.ROOTS_STATUS_CLIENT_DENY_ALL


@pytest.mark.asyncio
async def test_empty_client_roots_falls_back_to_server_when_enabled(tmp_path, monkeypatch):
    root = tmp_path / "root"
    root.mkdir()
    monkeypatch.setattr(runtime, "SERVER_ALLOWED_ROOTS", [root.resolve()])
    monkeypatch.setenv("TELEGRAM_ALLOW_SERVER_ROOTS_FALLBACK", "1")

    roots, status = await runtime._get_effective_allowed_roots_with_status(_ctx_with_roots([]))
    assert roots == [root.resolve()]
    assert status == runtime.ROOTS_STATUS_SERVER_FALLBACK

    # _ensure_allowed_roots must accept the fallback roots without an error.
    resolved, error = await runtime._ensure_allowed_roots(_ctx_with_roots([]), "download_media")
    assert error is None
    assert resolved == [root.resolve()]


@pytest.mark.asyncio
async def test_empty_client_roots_fallback_noop_without_server_roots(monkeypatch):
    monkeypatch.setattr(runtime, "SERVER_ALLOWED_ROOTS", [])
    monkeypatch.setenv("TELEGRAM_ALLOW_SERVER_ROOTS_FALLBACK", "1")

    roots, status = await runtime._get_effective_allowed_roots_with_status(_ctx_with_roots([]))
    assert roots == []
    assert status == runtime.ROOTS_STATUS_CLIENT_DENY_ALL


class _FailingRootsSession:
    def __init__(self, error: Exception):
        self._error = error

    async def list_roots(self):
        raise self._error


def _ctx_with_list_roots_error(error: Exception):
    return SimpleNamespace(session=_FailingRootsSession(error))


def test_coerce_paths_from_list_roots_validation_error_recovers_bare_paths(tmp_path):
    """Cursor-style bare absolute paths appear as pydantic url_parsing inputs."""
    from pydantic import ValidationError
    from mcp.types import ListRootsResult

    root_a = tmp_path / "a"
    root_b = tmp_path / "b"
    root_a.mkdir()
    root_b.mkdir()

    with pytest.raises(ValidationError) as exc_info:
        ListRootsResult.model_validate(
            {
                "roots": [
                    {"uri": str(root_a)},
                    {"uri": str(root_b)},
                    {"uri": "not-a-path"},
                ]
            }
        )

    recovered = runtime._coerce_paths_from_list_roots_validation_error(exc_info.value)
    assert root_a.resolve() in recovered
    assert root_b.resolve() in recovered


def test_coerce_paths_from_list_roots_validation_error_recovers_windows_paths():
    """A Windows drive letter is reported as url_scheme, not url_parsing.

    ``C:\\Users\\dev\\workspace`` gets far enough through pydantic's URL parsing
    for the drive letter to be taken as the scheme, so validation fails with
    ``url_scheme``. The path is hardcoded rather than derived from ``tmp_path``
    so this case is exercised on POSIX CI as well as on Windows.
    """
    from pydantic import ValidationError
    from mcp.types import ListRootsResult

    windows_root = r"C:\Users\dev\workspace"

    with pytest.raises(ValidationError) as exc_info:
        ListRootsResult.model_validate({"roots": [{"uri": windows_root}]})

    assert any(item.get("type") == "url_scheme" for item in exc_info.value.errors())

    recovered = runtime._coerce_paths_from_list_roots_validation_error(exc_info.value)
    assert recovered == [Path(windows_root).expanduser().resolve()]


@pytest.mark.asyncio
async def test_list_roots_validation_error_recovers_client_paths(tmp_path, monkeypatch):
    from pydantic import ValidationError
    from mcp.types import ListRootsResult

    root = tmp_path / "workspace"
    root.mkdir()
    monkeypatch.setattr(runtime, "SERVER_ALLOWED_ROOTS", [])
    monkeypatch.delenv("TELEGRAM_ALLOW_SERVER_ROOTS_FALLBACK", raising=False)

    with pytest.raises(ValidationError) as exc_info:
        ListRootsResult.model_validate({"roots": [{"uri": str(root)}]})

    roots, status = await runtime._get_effective_allowed_roots_with_status(
        _ctx_with_list_roots_error(exc_info.value)
    )
    assert status == runtime.ROOTS_STATUS_READY
    assert roots == [root.resolve()]

    resolved, error = await runtime._ensure_allowed_roots(
        _ctx_with_list_roots_error(exc_info.value), "download_media"
    )
    assert error is None
    assert resolved == [root.resolve()]


@pytest.mark.asyncio
async def test_list_roots_unexpected_error_falls_back_when_opt_in(tmp_path, monkeypatch):
    root = tmp_path / "root"
    root.mkdir()
    monkeypatch.setattr(runtime, "SERVER_ALLOWED_ROOTS", [root.resolve()])
    monkeypatch.setenv("TELEGRAM_ALLOW_SERVER_ROOTS_FALLBACK", "1")

    roots, status = await runtime._get_effective_allowed_roots_with_status(
        _ctx_with_list_roots_error(RuntimeError("boom"))
    )
    assert status == runtime.ROOTS_STATUS_SERVER_FALLBACK
    assert roots == [root.resolve()]


@pytest.mark.asyncio
async def test_list_roots_unexpected_error_denies_without_opt_in(tmp_path, monkeypatch):
    root = tmp_path / "root"
    root.mkdir()
    monkeypatch.setattr(runtime, "SERVER_ALLOWED_ROOTS", [root.resolve()])
    monkeypatch.delenv("TELEGRAM_ALLOW_SERVER_ROOTS_FALLBACK", raising=False)

    roots, status = await runtime._get_effective_allowed_roots_with_status(
        _ctx_with_list_roots_error(RuntimeError("boom"))
    )
    assert status == runtime.ROOTS_STATUS_ERROR
    assert roots == []


class _HangingRootsSession:
    """Client that accepts roots/list but never answers it."""

    async def list_roots(self):
        await asyncio.sleep(3600)


def _ctx_with_hanging_list_roots():
    return SimpleNamespace(session=_HangingRootsSession())


def test_roots_request_timeout_parsing(monkeypatch):
    monkeypatch.delenv("TELEGRAM_ROOTS_TIMEOUT_SECONDS", raising=False)
    assert runtime._roots_request_timeout() == runtime.ROOTS_REQUEST_TIMEOUT_DEFAULT
    assert runtime._roots_request_timeout("2.5") == 2.5
    assert runtime._roots_request_timeout("0") is None
    assert runtime._roots_request_timeout("-1") is None
    assert runtime._roots_request_timeout("nonsense") == runtime.ROOTS_REQUEST_TIMEOUT_DEFAULT


@pytest.mark.asyncio
async def test_list_roots_timeout_falls_back_when_opt_in(tmp_path, monkeypatch):
    root = tmp_path / "root"
    root.mkdir()
    monkeypatch.setattr(runtime, "SERVER_ALLOWED_ROOTS", [root.resolve()])
    monkeypatch.setenv("TELEGRAM_ALLOW_SERVER_ROOTS_FALLBACK", "1")
    monkeypatch.setenv("TELEGRAM_ROOTS_TIMEOUT_SECONDS", "0.05")

    roots, status = await runtime._get_effective_allowed_roots_with_status(
        _ctx_with_hanging_list_roots()
    )
    assert status == runtime.ROOTS_STATUS_SERVER_FALLBACK
    assert roots == [root.resolve()]


@pytest.mark.asyncio
async def test_list_roots_timeout_denies_without_opt_in(tmp_path, monkeypatch):
    root = tmp_path / "root"
    root.mkdir()
    monkeypatch.setattr(runtime, "SERVER_ALLOWED_ROOTS", [root.resolve()])
    monkeypatch.delenv("TELEGRAM_ALLOW_SERVER_ROOTS_FALLBACK", raising=False)
    monkeypatch.setenv("TELEGRAM_ROOTS_TIMEOUT_SECONDS", "0.05")

    roots, status = await runtime._get_effective_allowed_roots_with_status(
        _ctx_with_hanging_list_roots()
    )
    assert status == runtime.ROOTS_STATUS_TIMEOUT
    assert roots == []

    _roots, error = await runtime._ensure_allowed_roots(
        _ctx_with_hanging_list_roots(), "download_media"
    )
    assert error is not None
    assert "roots/list" in error
    assert "TELEGRAM_SERVER_ROOTS_ONLY" in error


class _RootsSessionThatMustNotBeCalled:
    """Client that would hang on roots/list; the server must not ask it."""

    def __init__(self):
        self.calls = 0

    async def list_roots(self):
        self.calls += 1
        await asyncio.sleep(3600)


def test_server_roots_only_enabled_parsing(monkeypatch):
    monkeypatch.delenv("TELEGRAM_SERVER_ROOTS_ONLY", raising=False)
    assert runtime._server_roots_only_enabled() is False
    assert runtime._server_roots_only_enabled("1") is True
    assert runtime._server_roots_only_enabled("true") is True
    assert runtime._server_roots_only_enabled("off") is False
    monkeypatch.setenv("TELEGRAM_SERVER_ROOTS_ONLY", "yes")
    assert runtime._server_roots_only_enabled() is True


@pytest.mark.asyncio
async def test_server_roots_only_skips_client_roots_request(tmp_path, monkeypatch):
    root = tmp_path / "root"
    root.mkdir()
    monkeypatch.setattr(runtime, "SERVER_ALLOWED_ROOTS", [root.resolve()])
    monkeypatch.setenv("TELEGRAM_SERVER_ROOTS_ONLY", "1")
    monkeypatch.delenv("TELEGRAM_ALLOW_SERVER_ROOTS_FALLBACK", raising=False)
    monkeypatch.delenv("TELEGRAM_ROOTS_TIMEOUT_SECONDS", raising=False)
    session = _RootsSessionThatMustNotBeCalled()
    ctx = SimpleNamespace(session=session)

    roots, status = await asyncio.wait_for(
        runtime._get_effective_allowed_roots_with_status(ctx), timeout=1
    )
    assert status == runtime.ROOTS_STATUS_SERVER_ONLY
    assert roots == [root.resolve()]

    resolved, error = await asyncio.wait_for(
        runtime._ensure_allowed_roots(ctx, "download_media"), timeout=1
    )
    assert error is None
    assert resolved == [root.resolve()]
    assert session.calls == 0


@pytest.mark.asyncio
async def test_server_roots_only_ignores_client_roots_when_server_roots_set(tmp_path, monkeypatch):
    server_root = tmp_path / "server"
    client_root = tmp_path / "client"
    server_root.mkdir()
    client_root.mkdir()
    monkeypatch.setattr(runtime, "SERVER_ALLOWED_ROOTS", [server_root.resolve()])
    monkeypatch.setenv("TELEGRAM_SERVER_ROOTS_ONLY", "1")

    roots, status = await runtime._get_effective_allowed_roots_with_status(
        _ctx_with_roots([SimpleNamespace(uri=client_root.as_uri())])
    )
    assert status == runtime.ROOTS_STATUS_SERVER_ONLY
    assert roots == [server_root.resolve()]


@pytest.mark.asyncio
async def test_server_roots_only_keeps_client_roots_without_server_roots(tmp_path, monkeypatch):
    client_root = tmp_path / "client"
    client_root.mkdir()
    monkeypatch.setattr(runtime, "SERVER_ALLOWED_ROOTS", [])
    monkeypatch.setenv("TELEGRAM_SERVER_ROOTS_ONLY", "1")

    roots, status = await runtime._get_effective_allowed_roots_with_status(
        _ctx_with_roots([SimpleNamespace(uri=client_root.as_uri())])
    )
    assert status == runtime.ROOTS_STATUS_READY
    assert roots == [client_root.resolve()]


@pytest.mark.asyncio
async def test_client_roots_narrow_server_roots_by_default(tmp_path, monkeypatch):
    server_root = tmp_path / "server"
    client_sub = server_root / "sub"
    outside_root = tmp_path / "outside"
    client_sub.mkdir(parents=True)
    outside_root.mkdir()
    monkeypatch.setattr(runtime, "SERVER_ALLOWED_ROOTS", [server_root.resolve()])
    monkeypatch.delenv("TELEGRAM_SERVER_ROOTS_ONLY", raising=False)

    roots, status = await runtime._get_effective_allowed_roots_with_status(
        _ctx_with_roots([SimpleNamespace(uri=client_sub.as_uri())])
    )
    assert status == runtime.ROOTS_STATUS_READY
    assert roots == [client_sub.resolve()]

    roots, status = await runtime._get_effective_allowed_roots_with_status(
        _ctx_with_roots([SimpleNamespace(uri=outside_root.as_uri())])
    )
    assert status == runtime.ROOTS_STATUS_CLIENT_OUTSIDE_SERVER_ROOTS
    assert roots == []


def test_get_file_extension_overrides_rejects_duplicate_tool_name():
    """A repeated tool name must abort, not silently last-win.

    ``send_file:.pdf;send_file:.exe`` used to keep only ``.exe``, so an
    operator who meant to allow both got a config that looked applied and
    was not.
    """
    with pytest.raises(SystemExit) as excinfo:
        runtime._get_file_extension_overrides("send_file:.pdf;send_file:.exe")

    message = str(excinfo.value)
    assert "send_file" in message
    assert "more than once" in message


@pytest.mark.asyncio
async def test_send_file_override_bites_on_the_real_resolution_path(tmp_path, monkeypatch):
    """The override must bite where send_file actually resolves its argument.

    ``send_file`` and ``upload_file`` go through
    ``_resolve_readable_file_path``, which is what calls
    ``_ensure_extension_allowed``. Asserting on the checker alone would not
    prove the feature does anything for the two tools it was added for, so
    this drives the real resolver with the allowlist the real applier built.
    """
    root = (tmp_path / "root").resolve()
    root.mkdir()
    blocked = root / "payload.exe"
    blocked.write_text("x", encoding="utf-8")
    allowed = root / "report.pdf"
    allowed.write_text("x", encoding="utf-8")

    monkeypatch.setattr(runtime, "SERVER_ALLOWED_ROOTS", [root])
    # Registers the current dict for restore, then let the real applier
    # overwrite the module global the way startup does.
    monkeypatch.setattr(runtime, "EXTENSION_ALLOWLISTS", dict(runtime.EXTENSION_ALLOWLISTS))
    runtime._apply_file_extension_overrides(value="send_file:.pdf")

    resolved, error = await runtime._resolve_readable_file_path(
        raw_path=str(blocked), ctx=None, tool_name="send_file"
    )
    assert resolved is None
    assert error is not None and "not allowed for send_file" in error

    resolved, error = await runtime._resolve_readable_file_path(
        raw_path=str(allowed), ctx=None, tool_name="send_file"
    )
    assert error is None
    assert resolved == allowed


def test_file_handler_encoding_is_utf8():
    """Ensure runtime file_handler specifies utf-8 encoding."""
    assert runtime.file_handler.encoding.lower() in ("utf-8", "utf8")


def test_file_handler_handles_non_ascii_and_emojis(tmp_path):
    """Ensure logging emojis and non-ASCII characters does not raise UnicodeEncodeError."""
    log_file = tmp_path / "test_unicode.log"
    handler = logging.FileHandler(str(log_file), mode="a", encoding="utf-8")
    test_logger = logging.getLogger("test_unicode_logger")
    test_logger.setLevel(logging.INFO)
    test_logger.addHandler(handler)
    try:
        msg = "Test log with non-ASCII and emojis: 🔥 🚀 café русский 简体中文"
        test_logger.info(msg)
        handler.flush()
        content = log_file.read_text(encoding="utf-8")
        assert msg in content
    finally:
        test_logger.removeHandler(handler)
        handler.close()


def test_runtime_logger_logs_unicode_without_error():
    """Ensure runtime.logger can log unicode characters without raising UnicodeEncodeError."""
    test_msg = "Runtime error test: 🔥 rocket 🚀"
    runtime.logger.error(test_msg)


def test_stderr_utf8_reconfigure():
    """Verify sys.stderr encoding handles non-ASCII characters gracefully."""
    test_text = "Testing stderr with unicode: 🔥 🚀 café\n"
    sys.stderr.write(test_text)
    sys.stderr.flush()


def test_resolve_session_path_special_cases():
    """Verify empty, absolute, and :memory: sessions return untouched."""
    assert runtime._resolve_session_path("") == ""
    assert runtime._resolve_session_path(None) is None
    assert runtime._resolve_session_path(":memory:") == ":memory:"
    abs_path = os.path.abspath("some/path/my_session.session")
    assert runtime._resolve_session_path(abs_path) == abs_path


def test_build_client_keeps_memory_session_in_memory(tmp_path, monkeypatch):
    """':memory:' must not turn into a ':memory:.session' file; Windows cannot create one."""
    monkeypatch.chdir(tmp_path)

    client = runtime._build_client(":memory:", "default")

    assert type(client.session) is MemorySession
    assert list(tmp_path.iterdir()) == []


def test_build_client_named_session_is_still_a_file(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)

    client = runtime._build_client("named", "default")
    try:
        assert type(client.session) is SQLiteSession
        assert client.session.filename.endswith("named.session")
    finally:
        client.session.close()


def test_resolve_session_path_resolves_existing_in_project_root(tmp_path, monkeypatch):
    """Verify relative session name resolves to project root when session file exists there."""
    fake_root = tmp_path / "project"
    fake_root.mkdir()
    session_file = fake_root / "my_custom.session"
    session_file.touch()

    monkeypatch.setattr(runtime, "PROJECT_ROOT", str(fake_root))

    # Even if current directory is somewhere else
    sub_dir = tmp_path / "other_dir"
    sub_dir.mkdir()
    monkeypatch.chdir(sub_dir)

    resolved = runtime._resolve_session_path("my_custom")
    assert resolved == str(fake_root / "my_custom")


def test_resolve_session_path_resolves_in_subdirectory(tmp_path, monkeypatch):
    """Verify relative session name resolves to project root when invoked from a subdirectory."""
    fake_root = tmp_path / "project"
    sub_dir = fake_root / "sub" / "deep"
    sub_dir.mkdir(parents=True)

    monkeypatch.setattr(runtime, "PROJECT_ROOT", str(fake_root))
    monkeypatch.chdir(sub_dir)

    # Even if the file does not exist yet, running from a subdirectory
    # resolves against project root
    resolved = runtime._resolve_session_path("new_account")
    assert resolved == str(fake_root / "new_account")


def test_discover_accounts_resolves_session_name_against_project_root(tmp_path, monkeypatch):
    """Verify _discover_accounts resolves TELEGRAM_SESSION_NAME against project root."""
    fake_root = tmp_path / "project"
    fake_root.mkdir()
    (fake_root / "app_session.session").touch()

    _clear_session_env(monkeypatch)
    monkeypatch.setenv("TELEGRAM_SESSION_NAME", "app_session")
    monkeypatch.setattr(runtime, "PROJECT_ROOT", str(fake_root))
    monkeypatch.setattr(runtime, "TelegramClient", _FakeTelegramClient)

    # Run from outside root
    other_dir = tmp_path / "outside"
    other_dir.mkdir()
    monkeypatch.chdir(other_dir)

    accounts = runtime._discover_accounts()
    assert "default" in accounts
    assert accounts["default"].args[0] == str(fake_root / "app_session")


@pytest.mark.asyncio
async def test_failed_dialog_scan_can_retry_immediately(monkeypatch):
    class Client(_ResolvingClient):
        async def get_dialogs(self):
            self.dialogs_loaded += 1
            if self.dialogs_loaded == 1:
                raise ConnectionError("temporary outage")

        async def _resolve(self, identifier):
            if self.dialogs_loaded < 2:
                raise ValueError("missing peer")
            return identifier

    async def connected(client):
        pass

    monkeypatch.setattr(runtime, "ensure_connected", connected)
    client = Client("entity", [])
    with pytest.raises(ValueError, match="Could not resolve"):
        await runtime.resolve_entity(10001, client)
    assert await runtime.resolve_entity(10001, client) == 10001
    assert client.dialogs_loaded == 2
