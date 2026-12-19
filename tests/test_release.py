"""Exercise release races against a local bare Git remote."""

import os
from pathlib import Path
import subprocess
from unittest.mock import Mock

import pytest

ADVANCE_MAIN = ["--git-dir=../remote.git", "update-ref", "refs/heads/main", "refs/heads/queued"]


def git(*args):
    return subprocess.check_output(["git", *args], text=True).strip()


def install_hook(path, command):
    hook = Path(path)
    hook.write_text(f"#!/bin/sh\n{command}\n")
    hook.chmod(0o755)


@pytest.fixture
def checkout(tmp_path, monkeypatch):
    pytest.importorskip("tomllib", reason="The release workflow uses Python 3.11")
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "scripts"))
    import release

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "outputs"))
    git("init", "--bare", "-b", "main", "remote.git")
    git("init", "-b", "main", "runner")
    monkeypatch.chdir(tmp_path / "runner")
    git("config", "user.name", "Release Test")
    git("config", "user.email", "release@example.com")
    git("remote", "add", "origin", "../remote.git")
    for name in ("manifest.json", "uv.lock", "pyproject.toml"):
        Path(name).touch()
    git("add", ".")
    git("commit", "-m", "Initial release")
    git("tag", "v1.0.0")
    git("commit", "--allow-empty", "-m", "First merged PR")
    git("push", "--tags", "origin", "main")
    source = git("rev-parse", "HEAD")
    monkeypatch.setenv("GITHUB_SHA", source)

    # Store the later merges on the remote so the tests can advance main at a specific time.
    for message in ("Second merged PR", "Third merged PR"):
        git("commit", "--allow-empty", "-m", message)
    git("push", "origin", "HEAD:refs/heads/queued")
    git("switch", "--detach", source)
    monkeypatch.setattr(
        release,
        "update_versions",
        lambda version: Path("pyproject.toml").write_text(f'[project]\nversion = "{version}"\n'),
    )
    monkeypatch.setattr(release, "publish_release", Mock())
    return release


@pytest.mark.parametrize("timing", ["before-release", "pre-commit", "pre-push"])
def test_stale_release_skips(checkout, timing, tmp_path):
    if timing == "before-release":
        git(*ADVANCE_MAIN)
        assert git("rev-parse", "origin/main") == os.environ["GITHUB_SHA"]
    else:
        install_hook(f".git/hooks/{timing}", "git " + " ".join(ADVANCE_MAIN))

    checkout.main()

    assert git("--git-dir=../remote.git", "rev-parse", "main") == git("rev-parse", "origin/queued")
    assert git("--git-dir=../remote.git", "tag") == "v1.0.0"
    assert not (tmp_path / "outputs").exists()
    checkout.publish_release.assert_not_called()


@pytest.mark.parametrize("advance_during_push", [False, True])
def test_rejected_push_fails(checkout, advance_during_push):
    if advance_during_push:
        install_hook(".git/hooks/pre-push", "git " + " ".join(ADVANCE_MAIN))
    install_hook("../remote.git/hooks/pre-receive", "exit 1")
    with pytest.raises(subprocess.CalledProcessError, match="push"):
        checkout.main()
    checkout.publish_release.assert_not_called()


def test_release_can_resume_after_push(checkout, tmp_path):
    checkout.main()
    commit = git("--git-dir=../remote.git", "rev-parse", "v1.0.1^{commit}")
    assert git("--git-dir=../remote.git", "rev-parse", "main") == commit

    git("switch", "--detach", os.environ["GITHUB_SHA"])
    checkout.publish_release.reset_mock()
    (tmp_path / "outputs").unlink()
    checkout.main()

    checkout.publish_release.assert_called_once_with("v1.0.1", "v1.0.0")
    assert (tmp_path / "outputs").read_text() == f"tag=v1.0.1\ncommit={commit}\n"
