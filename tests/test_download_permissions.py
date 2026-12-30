"""A download is private until it is finished, then has the permissions of its folder.

tempfile.mkdtemp gives the staging directory an owner-only ACL on Windows and a move keeps
it, so a server that runs as a service or elevated left files the desktop user could not
open. The staging directory itself has to stay private: checks on the file run there.
"""

import json
import os
import stat
import subprocess
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_download_jobs import _configure_media, _media_message, _start_media_download
from test_media_download import _call_download

from telegram_mcp.tools import media

WINDOWS = sys.platform == "win32"
EVERYONE = ";;;WD)"


def _permissions(path):
    if not WINDOWS:
        return stat.S_IMODE(Path(path).stat().st_mode)
    import win32security as ws

    dacl = ws.DACL_SECURITY_INFORMATION
    descriptor = ws.GetFileSecurity(str(path), dacl)
    return ws.ConvertSecurityDescriptorToStringSecurityDescriptor(
        descriptor, ws.SDDL_REVISION_1, dacl
    )


def _is_private(permissions):
    return EVERYONE not in permissions if WINDOWS else permissions & 0o077 == 0


def _plain_file(folder):
    path = folder / "plain.txt"
    path.write_bytes(b"data")
    return path


@pytest.fixture
def shared_dir(tmp_path):
    """A folder every user may read and write."""
    if WINDOWS:
        everyone = "*S-1-1-0:(OI)(CI)M"
        subprocess.run(
            ["icacls", str(tmp_path), "/grant", everyone], capture_output=True, check=True
        )
    else:
        tmp_path.chmod(0o777)
    assert not _is_private(_permissions(tmp_path))
    return tmp_path


class _Client:
    def __init__(self, message):
        self.message = message
        self.staging = None

    async def get_messages(self, entity, *, ids):
        return self.message

    async def download_media(self, msg, *, file, progress_callback=None):
        path = Path(file).with_suffix(".mp4")
        path.write_bytes(b"data")
        self.staging = _permissions(path.parent)
        return str(path)


@pytest.mark.asyncio
async def test_download_media_is_private_until_published(shared_dir, monkeypatch):
    message = SimpleNamespace(id=7, media=object(), file=SimpleNamespace(size=4))
    client = _Client(message)
    await _call_download(monkeypatch, shared_dir / "video.mp4", client, message)

    assert _is_private(client.staging)
    assert _permissions(shared_dir / "video.mp4") == _permissions(_plain_file(shared_dir))


@pytest.mark.asyncio
async def test_background_download_is_private_until_published(shared_dir, monkeypatch):
    client = _Client(_media_message())
    await _configure_media(monkeypatch, shared_dir, client)

    job = json.loads(await _start_media_download(chat_id=-123, message_id=7))
    await media._media_download_tasks[job["job_id"]]

    (saved,) = (shared_dir / "downloads").glob("*.mp4")
    assert _is_private(client.staging)
    assert _permissions(saved) == _permissions(_plain_file(saved.parent))


def test_a_file_swapped_in_after_the_move_keeps_its_permissions(shared_dir, monkeypatch):
    """Another user of the folder replaces the download with a link to a private file."""
    secret = Path(tempfile.mkdtemp(dir=shared_dir)) / "secret.txt"
    secret.write_bytes(b"secret")
    secret.chmod(0o600)
    before = _permissions(secret)
    staged = shared_dir / "staged.bin"
    staged.write_bytes(b"data")
    final = shared_dir / "final.bin"
    move = os.replace

    def move_then_swap(source, target):
        move(source, target)
        os.unlink(target)
        os.link(secret, target)

    monkeypatch.setattr(media.os, "replace", move_then_swap)
    media._publish_download(staged, final)

    assert _is_private(before)
    assert _permissions(secret) == before
