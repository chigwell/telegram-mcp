import hashlib
import os
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

from telegram_mcp import runner, runtime
from telegram_mcp.singleton import try_lock_exclusive

# --- _parse_session_pool -----------------------------------------------------


def test_parse_session_pool_splits_and_dedupes(monkeypatch):
    monkeypatch.setenv("TELEGRAM_SESSION_STRINGS", "s1, s2 ;s3\n s1  s2")
    assert runtime._parse_session_pool() == ["s1", "s2", "s3"]


def test_parse_session_pool_empty_when_unset(monkeypatch):
    monkeypatch.delenv("TELEGRAM_SESSION_STRINGS", raising=False)
    assert runtime._parse_session_pool() == []


# --- _acquire_session --------------------------------------------------------


@pytest.fixture
def isolated_lock_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    monkeypatch.delenv("TELEGRAM_LEGACY_TMPDIRS", raising=False)
    monkeypatch.setattr(runtime, "SESSION_LOCK_ROOT", tmp_path)
    monkeypatch.setattr(runtime, "_SESSION_LOCKS", [])
    yield tmp_path / "session-locks"
    for fh in runtime._SESSION_LOCKS:
        fh.close()


def _lock_slot(lock_dir, session):
    """Simulate another live client holding the slot for ``session``."""
    digest = hashlib.sha1(session.encode("utf-8")).hexdigest()[:16]
    path = lock_dir / f"session-{digest}.lock"
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fh = open(path, "a+")
    assert try_lock_exclusive(fh), "test could not take the lock it means to hold"
    return fh


def test_acquire_session_claims_first_free_slot(isolated_lock_dir):
    assert runtime._acquire_session(["AAA", "BBB", "CCC"]) == "AAA"


def test_acquire_session_skips_slot_locked_by_another_client(isolated_lock_dir):
    foreign = _lock_slot(isolated_lock_dir, "AAA")
    try:
        assert runtime._acquire_session(["AAA", "BBB", "CCC"]) == "BBB"
    finally:
        foreign.close()


def test_acquire_session_raises_when_pool_exhausted(isolated_lock_dir):
    held = [_lock_slot(isolated_lock_dir, s) for s in ("AAA", "BBB")]
    try:
        # Only two slots exist and both are taken -> refuse rather than hand out
        # a session another live client is already using.
        with pytest.raises(RuntimeError, match="already claimed"):
            runtime._acquire_session(["AAA", "BBB"])
    finally:
        for fh in held:
            fh.close()


def test_acquire_session_locks_are_visible_to_other_clients(isolated_lock_dir):
    """The claimed slot must actually be locked, on every platform.

    Windows previously had no advisory locking here and every client was handed
    pool[0], which is precisely the collision the pool exists to prevent.
    """
    assert runtime._acquire_session(["AAA", "BBB"]) == "AAA"
    digest = hashlib.sha1(b"AAA").hexdigest()[:16]
    path = isolated_lock_dir / f"session-{digest}.lock"
    with open(path, "a+") as rival:
        assert not try_lock_exclusive(rival)


def test_acquire_session_refuses_unusable_lock_dir(isolated_lock_dir):
    isolated_lock_dir.touch()
    with pytest.raises(FileExistsError):
        runtime._acquire_session(["AAA"])


@pytest.mark.parametrize(
    ("holder_version", "contender_version", "same_tmpdir"),
    [
        ("new", "new", False),
        ("old", "new", True),
        ("new", "old", True),
        ("old", "new", False),
        ("new", "old", False),
    ],
)
def test_processes_share_locks(tmp_path, holder_version, contender_version, same_tmpdir):
    home = tmp_path / "home"
    home.mkdir()
    env = {k: v for k, v in os.environ.items() if not k.startswith("TELEGRAM_")}
    env.update(
        HOME=str(home),
        USERPROFILE=str(home),
        PYTHONPATH=str(Path(runtime.__file__).resolve().parents[1]),
        PYTHON_DOTENV_DISABLED="1",
        TELEGRAM_API_ID="12345",
        TELEGRAM_API_HASH="dummy_hash",
    )

    old_tmp = tmp_path / "old-tmp"
    new_tmp = tmp_path / "new-tmp"
    old_tmp.mkdir()
    new_tmp.mkdir()

    def process_env(name, version):
        mixed = holder_version != contender_version
        use_old_tmp = same_tmpdir or (version == "old" if mixed else name == "first")
        directory = old_tmp if use_old_tmp else new_tmp
        child_env = dict(env, TMPDIR=str(directory), TELEGRAM_SESSION_NAME=str(tmp_path / name))
        if mixed and version == "new" and not same_tmpdir:
            child_env["TELEGRAM_LEGACY_TMPDIRS"] = str(old_tmp)
        return child_env

    # The old side uses only the released temp-file names and locking primitives.
    legacy = """
import hashlib
import tempfile
from pathlib import Path
from telegram_mcp.singleton import SessionLock, SessionLockError, try_lock_exclusive
root = Path(tempfile.gettempdir())
pool_dir = root / "telegram-mcp-session-locks"
pool_dir.mkdir(exist_ok=True)
for slot in ["AAA", "BBB"]:
    digest = hashlib.sha1(slot.encode(), usedforsecurity=False).hexdigest()[:16]
    fh = (pool_dir / f"session-{digest}.lock").open("a+")
    if try_lock_exclusive(fh):
        break
    fh.close()
else:
    raise AssertionError("pool exhausted")
lock = SessionLock("default", "shared-session", lock_dir=root / "telegram-mcp-locks")
"""
    current = """
from telegram_mcp.runtime import _acquire_session
from telegram_mcp.singleton import SessionLock, SessionLockError
slot = _acquire_session(["AAA", "BBB"])
lock = SessionLock("default", "shared-session")
"""
    scripts = {"old": legacy, "new": current}
    holder = scripts[holder_version] + """
assert slot == "AAA"
lock.acquire()
print("ready", flush=True)
input()
"""
    contender = scripts[contender_version] + """
assert slot == "BBB", slot
try:
    lock.acquire(grace_seconds=0)
except SessionLockError:
    pass
else:
    raise AssertionError("both processes acquired the singleton lock")
"""
    with subprocess.Popen(
        [sys.executable, "-c", holder],
        cwd=tmp_path,
        env=process_env("first", holder_version),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    ) as proc:
        try:
            assert proc.stdout.readline().strip() == "ready"
            subprocess.run(
                [sys.executable, "-c", contender],
                cwd=tmp_path,
                env=process_env("second", contender_version),
                check=True,
                timeout=30,
            )
        finally:
            proc.communicate("\n", timeout=10)


# --- _discover_accounts prefers the pool for the default account -------------


def test_discover_accounts_uses_pool_for_default(monkeypatch):
    monkeypatch.setenv("TELEGRAM_SESSION_STRINGS", "pooled-1 pooled-2")
    monkeypatch.delenv("TELEGRAM_SESSION_STRING", raising=False)
    monkeypatch.delenv("TELEGRAM_SESSION_NAME", raising=False)
    monkeypatch.setattr(runtime, "_acquire_session", lambda pool: pool[0])
    monkeypatch.setattr(runtime, "StringSession", lambda value=None: f"str::{value}")
    captured = {}

    def _fake_build_client(session, label):
        captured[label] = session
        return object()

    monkeypatch.setattr(runtime, "_build_client", _fake_build_client)

    accounts = runtime._discover_accounts()

    assert "default" in accounts
    assert captured["default"] == "str::pooled-1"


# --- runner retries a transient AuthKeyDuplicatedError -----------------------


class _FlakyClient:
    def __init__(self, fail_times):
        self.fail_times = fail_times
        self.connects = 0
        self.disconnects = 0

    async def connect(self):
        self.connects += 1
        if self.connects <= self.fail_times:
            from telethon.errors import AuthKeyDuplicatedError

            raise AuthKeyDuplicatedError(request=None)

    async def disconnect(self):
        self.disconnects += 1

    async def is_user_authorized(self):
        return True


@pytest.fixture
def no_sleep(monkeypatch):
    async def _noop(_delay):
        return None

    monkeypatch.setattr(runner.asyncio, "sleep", _noop)


@pytest.mark.asyncio
async def test_connect_recovers_after_transient_authkey_duplicated(no_sleep):
    client = _FlakyClient(fail_times=2)

    await runner._connect_authorized_client("default", client)

    assert client.connects == 3
    assert client.disconnects == 2


@pytest.mark.asyncio
async def test_connect_reraises_authkey_duplicated_after_max_attempts(no_sleep):
    from telethon.errors import AuthKeyDuplicatedError

    client = _FlakyClient(fail_times=99)

    with pytest.raises(AuthKeyDuplicatedError):
        await runner._connect_authorized_client("default", client)

    assert client.connects == 4
