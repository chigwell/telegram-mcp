"""Both signed media resolvers must refuse paths outside their base directory.

The download and upload URLs share one rule: the signature must cover the
relative path, and the resolved path must stay inside the base directory.
The two resolvers differ only in what they do with the target afterwards:
a download must name an existing file, an upload must name a new one.
"""

import time

import pytest

from telegram_mcp import media_links


def _signature(kind: str, rel_path: str, expires: int) -> str:
    return media_links._signature(kind, rel_path, expires)


@pytest.fixture
def root(tmp_path):
    base = (tmp_path / "files").resolve()
    base.mkdir()
    return base


def test_resolve_download_needs_an_existing_file(root):
    future = int(time.time()) + 60
    existing = root / "doc.pdf"
    existing.write_bytes(b"pdf")

    resolved = media_links.resolve_download(
        "doc.pdf", str(future), _signature("media", "doc.pdf", future), root
    )
    assert resolved == existing

    missing = media_links.resolve_download(
        "missing.pdf", str(future), _signature("media", "missing.pdf", future), root
    )
    assert missing is None

    (root / "folder").mkdir()
    directory = media_links.resolve_download(
        "folder", str(future), _signature("media", "folder", future), root
    )
    assert directory is None


def test_resolve_upload_accepts_only_a_new_file(root):
    future = int(time.time()) + 60
    uploads = root / media_links.UPLOAD_SUBDIR
    uploads.mkdir()

    resolved = media_links.resolve_upload(
        "slot/new.bin", str(future), _signature("upload", "slot/new.bin", future), root
    )
    assert resolved == uploads / "slot" / "new.bin"

    taken = uploads / "slot" / "taken.bin"
    taken.parent.mkdir(parents=True)
    taken.write_bytes(b"x")
    assert (
        media_links.resolve_upload(
            "slot/taken.bin",
            str(future),
            _signature("upload", "slot/taken.bin", future),
            root,
        )
        is None
    )


def test_signed_paths_cannot_escape_their_base_directory(root, tmp_path):
    outside = (tmp_path / "outside").resolve()
    outside.mkdir()
    (outside / "secret.txt").write_bytes(b"secret")
    future = int(time.time()) + 60

    (root / "link").symlink_to(outside, target_is_directory=True)
    assert (
        media_links.resolve_download(
            "link/secret.txt",
            str(future),
            _signature("media", "link/secret.txt", future),
            root,
        )
        is None
    )

    uploads = root / media_links.UPLOAD_SUBDIR
    uploads.mkdir()
    (uploads / "link").symlink_to(outside, target_is_directory=True)
    assert (
        media_links.resolve_upload(
            "link/new.txt", str(future), _signature("upload", "link/new.txt", future), root
        )
        is None
    )


def test_a_signature_for_one_kind_does_not_authorise_the_other(root):
    future = int(time.time()) + 60
    uploads = root / media_links.UPLOAD_SUBDIR
    uploads.mkdir()

    media_sig = _signature("media", "doc.pdf", future)
    assert media_links.resolve_upload("doc.pdf", str(future), media_sig, root) is None

    upload_sig = _signature("upload", "doc.pdf", future)
    assert media_links.resolve_download("doc.pdf", str(future), upload_sig, root) is None


def test_resolvers_need_a_root_and_a_valid_signature(root):
    future = int(time.time()) + 60
    assert media_links.resolve_download("doc.pdf", str(future), "bad", None) is None
    assert media_links.resolve_upload("doc.pdf", str(future), "bad", None) is None

    past = int(time.time()) - 1
    expired = _signature("media", "doc.pdf", past)
    assert media_links.resolve_download("doc.pdf", str(past), expired, root) is None
