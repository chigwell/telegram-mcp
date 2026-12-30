import pytest
from mcp import types
from mcp.shared.exceptions import McpError
from mcp.types import ErrorData

import main
from telegram_mcp import runtime as _runtime


@pytest.fixture(autouse=True)
def _restore_runtime_allowed_roots(monkeypatch):
    monkeypatch.setattr(_runtime, "SERVER_ALLOWED_ROOTS", list(_runtime.SERVER_ALLOWED_ROOTS))


class _DummySession:
    def __init__(self, roots):
        self._roots = roots

    async def list_roots(self):
        return types.ListRootsResult(roots=self._roots)


class _DummyContext:
    def __init__(self, roots):
        self.session = _DummySession(roots)


class _FailingSession:
    def __init__(self, error):
        self._error = error

    async def list_roots(self):
        raise self._error


class _FailingContext:
    def __init__(self, error):
        self.session = _FailingSession(error)


class _MissingRootsSession:
    pass


class _MissingRootsContext:
    def __init__(self):
        self.session = _MissingRootsSession()


@pytest.mark.asyncio
async def test_readable_relative_path_resolves_inside_first_server_root(tmp_path, monkeypatch):
    root = (tmp_path / "root").resolve()
    root.mkdir(parents=True)
    target = root / "document.txt"
    target.write_text("ok", encoding="utf-8")

    monkeypatch.setattr(main, "SERVER_ALLOWED_ROOTS", [root])

    resolved, error = await main._resolve_readable_file_path(
        raw_path="document.txt",
        ctx=None,
        tool_name="send_file",
    )

    assert error is None
    assert resolved == target.resolve()


@pytest.mark.asyncio
async def test_readable_path_rejects_traversal(tmp_path, monkeypatch):
    root = (tmp_path / "root").resolve()
    root.mkdir(parents=True)
    monkeypatch.setattr(main, "SERVER_ALLOWED_ROOTS", [root])

    resolved, error = await main._resolve_readable_file_path(
        raw_path="../etc/passwd",
        ctx=None,
        tool_name="send_file",
    )

    assert resolved is None
    assert error == "Path traversal is not allowed."


@pytest.mark.asyncio
async def test_readable_path_rejects_outside_root(tmp_path, monkeypatch):
    root = (tmp_path / "root").resolve()
    outside_root = (tmp_path / "outside").resolve()
    root.mkdir(parents=True)
    outside_root.mkdir(parents=True)

    outside_file = outside_root / "outside.txt"
    outside_file.write_text("no", encoding="utf-8")

    monkeypatch.setattr(main, "SERVER_ALLOWED_ROOTS", [root])

    resolved, error = await main._resolve_readable_file_path(
        raw_path=str(outside_file),
        ctx=None,
        tool_name="send_file",
    )

    assert resolved is None
    assert error == "Path is outside allowed roots."


def _symlink(link, target, *, directory=False):
    try:
        link.symlink_to(target, target_is_directory=directory)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"symlinks are not available here: {exc}")


def _symlinked_layout(tmp_path):
    """An allowed root with symlinks pointing out of it, plus an outside dir."""
    root = (tmp_path / "root").resolve()
    outside = (tmp_path / "outside").resolve()
    root.mkdir()
    outside.mkdir()
    (outside / "secret.txt").write_text("secret")
    _symlink(root / "secret_link.txt", outside / "secret.txt")
    _symlink(root / "outside_dir", outside, directory=True)
    _symlink(root / "dangling.bin", outside / "created.bin")
    return root, outside


@pytest.mark.asyncio
@pytest.mark.parametrize("raw_path", ["secret_link.txt", "outside_dir/secret.txt"])
async def test_readable_path_rejects_symlink_escape(tmp_path, monkeypatch, raw_path):
    root, _outside = _symlinked_layout(tmp_path)
    monkeypatch.setattr(main, "SERVER_ALLOWED_ROOTS", [root])

    for path in (raw_path, str(root / raw_path)):
        resolved, error = await main._resolve_readable_file_path(
            raw_path=path, ctx=None, tool_name="send_file"
        )
        assert resolved is None
        assert error == "Path is outside allowed roots."


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "raw_path",
    ["dangling.bin", "outside_dir/new.bin", "outside_dir/nested/new.bin"],
)
async def test_writable_path_rejects_symlink_escape(tmp_path, monkeypatch, raw_path):
    root, outside = _symlinked_layout(tmp_path)
    monkeypatch.setattr(main, "SERVER_ALLOWED_ROOTS", [root])

    resolved, error = await main._resolve_writable_file_path(
        raw_path=raw_path,
        default_filename="ignored.bin",
        ctx=None,
        tool_name="download_media",
    )

    assert resolved is None
    assert error == "Path is outside allowed roots."
    # Rejection happens before any directory is created on the target side.
    assert sorted(p.name for p in outside.iterdir()) == ["secret.txt"]


@pytest.mark.asyncio
async def test_symlinks_that_stay_inside_root_resolve_to_their_target(tmp_path, monkeypatch):
    root = (tmp_path / "root").resolve()
    (root / "real").mkdir(parents=True)
    target = root / "real" / "file.txt"
    target.write_text("ok")
    _symlink(root / "linked", root / "real", directory=True)
    monkeypatch.setattr(main, "SERVER_ALLOWED_ROOTS", [root])

    readable, error = await main._resolve_readable_file_path(
        raw_path="linked/file.txt", ctx=None, tool_name="send_file"
    )
    assert error is None
    assert readable == target

    writable, error = await main._resolve_writable_file_path(
        raw_path="linked/new.bin",
        default_filename="ignored.bin",
        ctx=None,
        tool_name="download_media",
    )
    assert error is None
    assert writable == root / "real" / "new.bin"


@pytest.mark.asyncio
async def test_client_roots_narrow_server_allowlist(tmp_path, monkeypatch):
    server_root = (tmp_path / "server_root").resolve()
    client_root = (server_root / "client_sub").resolve()
    client_root.mkdir(parents=True)

    (server_root / "server.txt").write_text("server", encoding="utf-8")
    client_file = client_root / "client.txt"
    client_file.write_text("client", encoding="utf-8")

    monkeypatch.setattr(main, "SERVER_ALLOWED_ROOTS", [server_root])
    ctx = _DummyContext([types.Root(uri=client_root.as_uri())])

    roots = await main._get_effective_allowed_roots(ctx)
    assert roots == [client_root]

    resolved, error = await main._resolve_readable_file_path(
        raw_path="client.txt",
        ctx=ctx,
        tool_name="send_file",
    )
    assert error is None
    assert resolved == client_file.resolve()

    blocked, blocked_error = await main._resolve_readable_file_path(
        raw_path=str(server_root / "server.txt"),
        ctx=ctx,
        tool_name="send_file",
    )
    assert blocked is None
    assert blocked_error == "Path is outside allowed roots."


@pytest.mark.asyncio
async def test_empty_client_roots_disable_file_tools(tmp_path, monkeypatch):
    server_root = (tmp_path / "server_root").resolve()
    server_root.mkdir(parents=True)

    monkeypatch.setattr(main, "SERVER_ALLOWED_ROOTS", [server_root])
    ctx = _DummyContext([])

    roots = await main._get_effective_allowed_roots(ctx)
    assert roots == []

    resolved, error = await main._resolve_readable_file_path(
        raw_path="server.txt",
        ctx=ctx,
        tool_name="send_file",
    )
    assert resolved is None
    assert error is not None
    assert "empty MCP Roots list" in error
    assert "deny-all" in error


@pytest.mark.asyncio
async def test_mcp_method_not_found_falls_back_to_server_allowlist(tmp_path, monkeypatch):
    server_root = (tmp_path / "server_root").resolve()
    server_root.mkdir(parents=True)

    monkeypatch.setattr(main, "SERVER_ALLOWED_ROOTS", [server_root])
    ctx = _FailingContext(McpError(ErrorData(code=-32601, message="Method not found")))

    roots = await main._get_effective_allowed_roots(ctx)
    assert roots == [server_root]


@pytest.mark.asyncio
async def test_missing_list_roots_method_falls_back_to_server_allowlist(tmp_path, monkeypatch):
    server_root = (tmp_path / "server_root").resolve()
    server_root.mkdir(parents=True)

    monkeypatch.setattr(main, "SERVER_ALLOWED_ROOTS", [server_root])
    ctx = _MissingRootsContext()

    roots = await main._get_effective_allowed_roots(ctx)
    assert roots == [server_root]


@pytest.mark.asyncio
async def test_unexpected_roots_error_disables_file_path_tools(tmp_path, monkeypatch):
    server_root = (tmp_path / "server_root").resolve()
    server_root.mkdir(parents=True)
    monkeypatch.setattr(main, "SERVER_ALLOWED_ROOTS", [server_root])

    ctx = _FailingContext(RuntimeError("transport failure"))
    roots = await main._get_effective_allowed_roots(ctx)
    assert roots == []

    resolved, error = await main._resolve_readable_file_path(
        raw_path="anything.txt",
        ctx=ctx,
        tool_name="send_file",
    )
    assert resolved is None
    assert error is not None
    assert "disabled" in error


@pytest.mark.asyncio
async def test_writable_default_path_uses_downloads_subdir(tmp_path, monkeypatch):
    root = (tmp_path / "root").resolve()
    root.mkdir(parents=True)
    monkeypatch.setattr(main, "SERVER_ALLOWED_ROOTS", [root])

    resolved, error = await main._resolve_writable_file_path(
        raw_path=None,
        default_filename="example.bin",
        ctx=None,
        tool_name="download_media",
    )

    assert error is None
    assert resolved == (root / "downloads" / "example.bin").resolve()
    assert resolved.parent.exists()


@pytest.mark.asyncio
async def test_extension_allowlist_is_enforced_for_sticker(tmp_path, monkeypatch):
    root = (tmp_path / "root").resolve()
    root.mkdir(parents=True)
    file_path = root / "sticker.txt"
    file_path.write_text("bad", encoding="utf-8")

    monkeypatch.setattr(main, "SERVER_ALLOWED_ROOTS", [root])

    resolved, error = await main._resolve_readable_file_path(
        raw_path=str(file_path),
        ctx=None,
        tool_name="send_sticker",
    )

    assert resolved is None
    assert error is not None
    assert "extension is not allowed" in error


@pytest.mark.asyncio
async def test_file_tools_disabled_without_any_roots(monkeypatch):
    monkeypatch.setattr(main, "SERVER_ALLOWED_ROOTS", [])

    resolved, error = await main._resolve_readable_file_path(
        raw_path="anything.txt",
        ctx=None,
        tool_name="send_file",
    )

    assert resolved is None
    assert error is not None
    assert "disabled" in error


@pytest.mark.asyncio
async def test_client_roots_cannot_widen_outside_server_roots(tmp_path, monkeypatch):
    server_root = (tmp_path / "server_root").resolve()
    outside_root = (tmp_path / "outside_root").resolve()
    server_root.mkdir(parents=True)
    outside_root.mkdir(parents=True)

    secret = outside_root / "secret.txt"
    secret.write_text("secret", encoding="utf-8")

    monkeypatch.setattr(main, "SERVER_ALLOWED_ROOTS", [server_root])
    ctx = _DummyContext([types.Root(uri=outside_root.as_uri())])

    roots = await main._get_effective_allowed_roots(ctx)
    assert roots == []

    resolved, error = await main._resolve_readable_file_path(
        raw_path=str(secret),
        ctx=ctx,
        tool_name="send_file",
    )
    assert resolved is None
    assert error is not None
    assert "server allowed roots" in error

    writable, write_error = await main._resolve_writable_file_path(
        raw_path=str(outside_root / "out.bin"),
        default_filename="out.bin",
        ctx=ctx,
        tool_name="download_media",
    )
    assert writable is None
    assert write_error is not None


@pytest.mark.asyncio
async def test_broader_client_root_is_clamped_to_server_roots(tmp_path, monkeypatch):
    server_root = (tmp_path / "server_root").resolve()
    outside_root = (tmp_path / "outside_root").resolve()
    server_root.mkdir(parents=True)
    outside_root.mkdir(parents=True)

    allowed_file = server_root / "allowed.txt"
    allowed_file.write_text("ok", encoding="utf-8")
    outside_file = outside_root / "secret.txt"
    outside_file.write_text("no", encoding="utf-8")

    monkeypatch.setattr(main, "SERVER_ALLOWED_ROOTS", [server_root])
    ctx = _DummyContext([types.Root(uri=tmp_path.resolve().as_uri())])

    roots = await main._get_effective_allowed_roots(ctx)
    assert roots == [server_root]

    resolved_ok, err_ok = await main._resolve_readable_file_path(
        raw_path=str(allowed_file),
        ctx=ctx,
        tool_name="send_file",
    )
    assert err_ok is None
    assert resolved_ok == allowed_file

    resolved_bad, err_bad = await main._resolve_readable_file_path(
        raw_path=str(outside_file),
        ctx=ctx,
        tool_name="send_file",
    )
    assert resolved_bad is None
    assert err_bad == "Path is outside allowed roots."

    writable_bad, write_err_bad = await main._resolve_writable_file_path(
        raw_path=str(outside_root / "escape.bin"),
        default_filename="escape.bin",
        ctx=ctx,
        tool_name="download_media",
    )
    assert writable_bad is None
    assert write_err_bad == "Path is outside allowed roots."


@pytest.mark.asyncio
async def test_client_root_can_narrow_server_roots(tmp_path, monkeypatch):
    server_root = (tmp_path / "server_root").resolve()
    sub_root = (server_root / "sub").resolve()
    sub_root.mkdir(parents=True)

    parent_file = server_root / "parent.txt"
    parent_file.write_text("parent", encoding="utf-8")
    sub_file = sub_root / "sub.txt"
    sub_file.write_text("sub", encoding="utf-8")

    monkeypatch.setattr(main, "SERVER_ALLOWED_ROOTS", [server_root])
    ctx = _DummyContext([types.Root(uri=sub_root.as_uri())])

    roots = await main._get_effective_allowed_roots(ctx)
    assert roots == [sub_root]

    resolved_sub, err_sub = await main._resolve_readable_file_path(
        raw_path="sub.txt",
        ctx=ctx,
        tool_name="send_file",
    )
    assert err_sub is None
    assert resolved_sub == sub_file

    resolved_parent, err_parent = await main._resolve_readable_file_path(
        raw_path=str(parent_file),
        ctx=ctx,
        tool_name="send_file",
    )
    assert resolved_parent is None
    assert err_parent == "Path is outside allowed roots."


@pytest.mark.asyncio
async def test_recovered_bare_client_roots_cannot_widen_server_roots(tmp_path, monkeypatch):
    from pydantic import ValidationError

    server_root = (tmp_path / "server_root").resolve()
    outside_root = (tmp_path / "outside_root").resolve()
    server_root.mkdir(parents=True)
    outside_root.mkdir(parents=True)

    monkeypatch.setattr(main, "SERVER_ALLOWED_ROOTS", [server_root])

    with pytest.raises(ValidationError) as exc_info:
        types.ListRootsResult.model_validate({"roots": [{"uri": str(outside_root)}]})

    ctx = _FailingContext(exc_info.value)
    roots = await main._get_effective_allowed_roots(ctx)
    assert roots == []

    resolved, error = await main._resolve_readable_file_path(
        raw_path=str(outside_root / "secret.txt"),
        ctx=ctx,
        tool_name="send_file",
    )
    assert resolved is None
    assert error is not None
    assert "server allowed roots" in error


@pytest.mark.asyncio
async def test_client_roots_still_work_when_no_server_roots_configured(tmp_path, monkeypatch):
    client_root = (tmp_path / "client_root").resolve()
    client_root.mkdir(parents=True)
    client_file = client_root / "client.txt"
    client_file.write_text("client", encoding="utf-8")

    monkeypatch.setattr(main, "SERVER_ALLOWED_ROOTS", [])
    ctx = _DummyContext([types.Root(uri=client_root.as_uri())])

    roots = await main._get_effective_allowed_roots(ctx)
    assert roots == [client_root]

    resolved, error = await main._resolve_readable_file_path(
        raw_path="client.txt",
        ctx=ctx,
        tool_name="send_file",
    )
    assert error is None
    assert resolved == client_file


@pytest.mark.asyncio
async def test_mixed_client_roots_drop_outside_entries(tmp_path, monkeypatch):
    server_root = (tmp_path / "server_root").resolve()
    allowed_sub = (server_root / "allowed").resolve()
    outside_root = (tmp_path / "outside_root").resolve()
    allowed_sub.mkdir(parents=True)
    outside_root.mkdir(parents=True)

    monkeypatch.setattr(main, "SERVER_ALLOWED_ROOTS", [server_root])
    ctx = _DummyContext(
        [
            types.Root(uri=outside_root.as_uri()),
            types.Root(uri=allowed_sub.as_uri()),
        ]
    )

    roots = await main._get_effective_allowed_roots(ctx)
    assert roots == [allowed_sub]


@pytest.mark.asyncio
async def test_symlink_client_root_escaping_server_root_is_rejected(tmp_path, monkeypatch):
    server_root = (tmp_path / "server_root").resolve()
    outside_root = (tmp_path / "outside_root").resolve()
    server_root.mkdir(parents=True)
    outside_root.mkdir(parents=True)
    escape_link = server_root / "escape"
    _symlink(escape_link, outside_root, directory=True)

    monkeypatch.setattr(main, "SERVER_ALLOWED_ROOTS", [server_root])
    ctx = _DummyContext([types.Root(uri=escape_link.as_uri())])

    roots = await main._get_effective_allowed_roots(ctx)
    assert roots == []


@pytest.mark.asyncio
async def test_file_resolvers_recheck_server_roots_defense_in_depth(tmp_path, monkeypatch):
    from telegram_mcp import runtime

    server_root = (tmp_path / "server_root").resolve()
    outside_root = (tmp_path / "outside_root").resolve()
    server_root.mkdir(parents=True)
    outside_root.mkdir(parents=True)
    outside_file = outside_root / "secret.txt"
    outside_file.write_text("secret", encoding="utf-8")

    monkeypatch.setattr(main, "SERVER_ALLOWED_ROOTS", [server_root])

    async def _wide_roots(_ctx, _tool_name):
        return [outside_root], None

    monkeypatch.setattr(runtime, "_ensure_allowed_roots", _wide_roots)

    readable, read_err = await main._resolve_readable_file_path(
        raw_path=str(outside_file),
        ctx=None,
        tool_name="send_file",
    )
    assert readable is None
    assert read_err == "Path is outside allowed roots."

    writable, write_err = await main._resolve_writable_file_path(
        raw_path=str(outside_root / "escape.bin"),
        default_filename="escape.bin",
        ctx=None,
        tool_name="download_media",
    )
    assert writable is None
    assert write_err == "Path is outside allowed roots."
