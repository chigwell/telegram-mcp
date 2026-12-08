"""Per-session file lock guarding against concurrent Telegram connections.

MCP clients (Claude Desktop in particular) sometimes spawn more than one
instance of this server for the same configured session -- most commonly
when a connector is restarted and the old process hasn't exited yet before
the new one starts. Two processes calling ``TelegramClient.connect()`` /
``start()`` with the same auth key at the same time trips Telegram's abuse
protection (``AuthKeyDuplicatedError``), which can knock out *both*
connections rather than just the newcomer.

This module provides an OS-level advisory file lock (``flock`` on POSIX,
``msvcrt.locking`` on Windows) keyed by the session's actual identity (its
string value or file path), not just the account label, since two different
projects/labels could otherwise collide or one label could map to different
sessions across deployments. The lock is held for the lifetime of the
process and is released automatically by the OS if the process exits or is
killed, so there is no stale-lock file to clean up.

A second instance racing for the same session waits briefly (covers the
"restart replaces the old process" case) and, if the lock is still held once
the grace period elapses, raises :class:`SessionLockError` instead of ever
calling ``connect()`` -- so the live session is never disturbed.

The lock can only ever see processes on this host, and those only collide
at Telegram when they reach it from different IPs (dual-stack or
split-tunnel hosts). Where every instance shares one egress IP,
``acquire(shared=True)`` takes the lock in shared mode instead: shared
holders coexist with each other, but a shared holder and an exclusive
holder never overlap, so an operator who never opted in keeps the
exclusive guarantee. (On Windows, ``msvcrt`` byte-range locks have no
shared mode; it is emulated with one locked byte per shared holder.) The
exclusive holder leaves its PID in the lock file so a refused contender can
name it.
"""

from __future__ import annotations

import hashlib
import os
import tempfile
import time
from pathlib import Path
from typing import IO, Optional

if os.name == "nt":
    import msvcrt

    # msvcrt byte-range locks have no shared mode, so emulate one: an exclusive
    # holder locks byte 0 plus every shared slot, a shared holder locks one free
    # slot. Shared holders then coexist, and neither kind overlaps an exclusive
    # one. Locking past the end of the file is allowed.
    _SHARED_SLOTS = 64
    # Windows locks are mandatory, so the exclusive holder writes its PID past
    # the locked bytes, where a refused contender can still read it.
    _PID_OFFSET = 1 + _SHARED_SLOTS

    def _lock_range(fh: IO, start: int, length: int) -> bool:
        try:
            fh.seek(start)
            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, length)
        except OSError:
            return False
        fh.locked_range = (start, length)
        return True

    def _try_lock(fh: IO, shared: bool = False) -> bool:
        if not shared:
            return _lock_range(fh, 0, 1 + _SHARED_SLOTS)
        return any(_lock_range(fh, 1 + slot, 1) for slot in range(_SHARED_SLOTS))

    def _unlock(fh: IO) -> None:
        start, length = getattr(fh, "locked_range", (0, 1 + _SHARED_SLOTS))
        try:
            fh.seek(start)
            msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, length)
        except OSError:
            pass

else:
    import fcntl

    _PID_OFFSET = 0

    def _try_lock(fh: IO, shared: bool = False) -> bool:
        try:
            mode = fcntl.LOCK_SH if shared else fcntl.LOCK_EX
            fcntl.flock(fh.fileno(), mode | fcntl.LOCK_NB)
            return True
        except OSError:
            return False

    def _unlock(fh: IO) -> None:
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass


# Public names for the primitives above. The session pool in ``runtime`` needs
# the same "try to take an exclusive lock, don't block" behaviour on both
# platforms, and duplicating the msvcrt/fcntl split there is how one of the two
# copies ends up POSIX-only.
try_lock_exclusive = _try_lock
release_lock = _unlock


# Processes launched by different parents can have different temporary directories.
SESSION_LOCK_ROOT = Path.home() / ".local" / "state" / "telegram-mcp"
DEFAULT_LOCK_DIR = SESSION_LOCK_ROOT / "locks"
DEFAULT_GRACE_SECONDS = 20.0
DEFAULT_POLL_INTERVAL = 0.5


class SessionLockError(RuntimeError):
    """Raised when a session lock isn't acquired before its grace period elapses."""


def legacy_lock_dirs(name: str) -> list[Path]:
    """Include the temporary directories used by older clients during a rolling upgrade."""
    extra = os.environ.get("TELEGRAM_LEGACY_TMPDIRS", "")
    roots = [Path(tempfile.gettempdir()), *(Path(p) for p in extra.split(os.pathsep) if p)]
    dirs = []
    for root in roots:
        if not root.is_absolute() or not root.is_dir():
            raise ValueError(
                f"Legacy temporary directory must be an existing absolute path: {root}"
            )
        directory = root.resolve() / name
        if directory not in dirs:
            directory.mkdir(exist_ok=True)
            dirs.append(directory)
    return dirs


class LockBusyError(Exception):
    """A competing process owns one of the requested lock files."""


def acquire_lock_files(paths: list[Path], *, shared: bool = False) -> list[IO]:
    """Acquire every file or release the partial claim before returning control."""
    handles = []
    try:
        for path in paths:
            fh = open(path, "a+")
            handles.append(fh)
            if not _try_lock(fh, shared=shared):
                raise LockBusyError(path)
    except BaseException:
        for fh in handles:
            fh.close()  # The OS releases any locks already acquired.
        raise
    return handles


class SessionLock:
    """Exclusive, OS-released lock for one Telegram session, held for process lifetime."""

    def __init__(self, label: str, session_identity: str, *, lock_dir: Optional[Path] = None):
        digest = hashlib.sha256(session_identity.encode("utf-8")).hexdigest()[:16]
        directories = (
            [DEFAULT_LOCK_DIR, *legacy_lock_dirs("telegram-mcp-locks")]
            if lock_dir is None
            else [lock_dir]
        )
        directories[0].mkdir(mode=0o700, parents=True, exist_ok=True)
        # Keyed by the session alone: with the label in the name, renaming an
        # account (e.g. "default" -> "work") let an old and a new process both
        # connect the same session, each holding its own lock file.
        self._paths = [d / f"session-{digest}.lock" for d in directories]
        self.path = self._paths[0]
        self._handles = []

    def acquire(
        self,
        *,
        grace_seconds: float = DEFAULT_GRACE_SECONDS,
        poll_interval: float = DEFAULT_POLL_INTERVAL,
        shared: bool = False,
    ) -> None:
        """Block (up to ``grace_seconds``) until the lock is free, then take it.

        ``shared`` takes the lock in shared mode: any number of shared holders
        coexist, but a shared holder and an exclusive holder never overlap.
        Raises :class:`SessionLockError` if the lock is still held once the
        grace period elapses.
        """
        deadline = time.monotonic() + grace_seconds
        while True:
            try:
                self._handles = acquire_lock_files(self._paths, shared=shared)
            except LockBusyError as exc:
                busy_path = exc.args[0]
            else:
                self._record_holder(shared)
                return
            if time.monotonic() >= deadline:
                holder = self._read_holder_pid(busy_path)
                where = (
                    f"lock {busy_path} held by PID {holder}"
                    if holder
                    else f"lock held: {busy_path}"
                )
                raise SessionLockError(
                    "Another telegram-mcp process is already connected with this "
                    f"session ({where}). Refusing to connect a second time to "
                    "avoid Telegram's AuthKeyDuplicatedError. If that other "
                    "process already exited, this lock will clear on its own -- "
                    "retry."
                )
            # Sleep at most until the grace deadline so a refusal lands at the
            # grace boundary instead of one poll late. Clamp at zero: the clock
            # can cross the deadline between the check above and this read.
            time.sleep(min(poll_interval, max(0.0, deadline - time.monotonic())))

    def release(self) -> None:
        if self._handles:
            self._clear_holder()
        for fh in self._handles:
            _unlock(fh)
            fh.close()
        self._handles.clear()

    def holder_pid(self) -> Optional[int]:
        """PID left in the lock file by the current exclusive holder, if any.

        Best effort: a shared holder records nothing (there may be several).
        """
        return self._read_holder_pid(self.path)

    @staticmethod
    def _read_holder_pid(path: Path) -> Optional[int]:
        try:
            with open(path, "rb") as fh:
                fh.seek(_PID_OFFSET)
                text = fh.read(64).decode("ascii", "replace").strip()
        except OSError:
            return None
        parts = text.split()
        if parts and parts[0].isdigit() and int(parts[0]) > 0:
            return int(parts[0])
        return None

    def _record_holder(self, shared: bool) -> None:
        # Exclusive holders leave their PID for a refused contender to report;
        # shared holders wipe whatever a previous exclusive holder left behind.
        self._clear_holder()
        if not shared:
            try:
                self._handles[0].seek(0)
                self._handles[0].write(" " * _PID_OFFSET + str(os.getpid()))
                self._handles[0].flush()
            except OSError:
                pass

    def _clear_holder(self) -> None:
        try:
            self._handles[0].seek(0)
            self._handles[0].truncate(0)
            self._handles[0].flush()
        except OSError:
            pass


def session_identity(client: object) -> str:
    """Derive a stable identity string for a ``TelegramClient``'s session.

    File-based sessions key on the absolute file path; string sessions key on
    their serialized value (same auth key -> same identity, regardless of
    which process or working directory loaded it). Falls back to the
    client's object id for sessionless test doubles.
    """
    session = getattr(client, "session", None)
    if session is not None:
        filename = getattr(session, "filename", None)
        if filename:
            return f"file:{os.path.abspath(filename)}"
        save = getattr(session, "save", None)
        if callable(save):
            try:
                saved = save()
            except Exception:
                saved = None
            if saved:
                return f"string:{saved}"
    return f"anon:{id(client)}"
