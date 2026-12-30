"""A finished download has the permissions of the folder it is saved in.

tempfile.mkdtemp gives its directory an owner-only ACL on Windows. Files created in it
inherit that ACL and keep it when they are moved, so a server that runs as a service or
elevated left downloads that the desktop user could not open.
"""

import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from telegram_mcp.tools import media
from tests.test_download_jobs import _configure_media, _media_message, _start_media_download
from tests.test_media_download import _call_download

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="Windows ACLs")


@pytest.fixture
def shared_dir(tmp_path):
    """A folder every user may read: pytest's own tmp_path is owner-only as well."""
    everyone = "*S-1-1-0:(OI)(CI)R"
    subprocess.run(["icacls", str(tmp_path), "/grant", everyone], capture_output=True, check=True)
    return tmp_path


def _acl(path):
    out = subprocess.run(["icacls", str(path)], capture_output=True, check=True).stdout
    return out.replace(str(path).encode(), b"").split()


class _Client:
    def __init__(self, message):
        self.message = message

    async def get_messages(self, entity, *, ids):
        return self.message

    async def download_media(self, msg, *, file, progress_callback=None):
        path = Path(file).with_suffix(".mp4")
        path.write_bytes(b"data")
        return str(path)


@pytest.mark.asyncio
async def test_download_media_keeps_the_folder_permissions(shared_dir, monkeypatch):
    message = SimpleNamespace(id=7, media=object(), file=SimpleNamespace(size=4))
    await _call_download(monkeypatch, shared_dir / "video.mp4", _Client(message), message)

    plain = shared_dir / "plain.txt"
    plain.write_bytes(b"data")
    assert _acl(shared_dir / "video.mp4") == _acl(plain)


@pytest.mark.asyncio
async def test_background_download_keeps_the_folder_permissions(shared_dir, monkeypatch):
    client = _Client(_media_message())
    await _configure_media(monkeypatch, shared_dir, client)

    job = json.loads(await _start_media_download(chat_id=-123, message_id=7))
    await media._media_download_tasks[job["job_id"]]

    (saved,) = (shared_dir / "downloads").glob("*.mp4")
    plain = saved.with_name("plain.txt")
    plain.write_bytes(b"data")
    assert _acl(saved) == _acl(plain)
