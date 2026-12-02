"""Publish a GitHub Release whose tag contains matching package metadata."""

import json
import os
from pathlib import Path
import re
import subprocess
import tomllib

STABLE_TAG = re.compile(r"v(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)")


def version_key(tag: str) -> tuple[int, ...]:
    match = STABLE_TAG.fullmatch(tag)
    if not match:
        raise ValueError(f"Invalid stable release tag: {tag}")
    return tuple(int(part) for part in match.groups())


def next_tag(tag: str) -> str:
    major, minor, patch = version_key(tag)
    if patch >= 99:
        return f"v{major}.{minor + 1}.0"
    return f"v{major}.{minor}.{patch + 1}"


def git(*args: str) -> str:
    return subprocess.check_output(["git", *args], text=True).strip()


def is_ancestor(ancestor: str, commit: str) -> bool:
    result = subprocess.run(["git", "merge-base", "--is-ancestor", ancestor, commit])
    if result.returncode not in (0, 1):
        result.check_returncode()
    return result.returncode == 0


def update_versions(version: str) -> None:
    project_file = Path("pyproject.toml")
    project_text = project_file.read_text(encoding="utf-8")
    section = re.search(r"(?ms)^\[project\]\n(.*?)(?=^\[|\Z)", project_text)
    if section is None:
        raise ValueError("Missing [project] section in pyproject.toml.")
    project, count = re.subn(
        r'(?m)^version[ \t]*=[ \t]*"[^"\n]+"[ \t]*$',
        f'version = "{version}"',
        section[1],
    )
    updated = project_text[: section.start(1)] + project + project_text[section.end(1) :]
    if count != 1 or tomllib.loads(updated)["project"]["version"] != version:
        raise ValueError("Could not update the package version in pyproject.toml.")

    manifest_file = Path("manifest.json")
    manifest_text = manifest_file.read_text(encoding="utf-8")
    manifest, count = re.subn(
        r'(?m)^  "version": "[^"\n]+",$',
        f'  "version": "{version}",',
        manifest_text,
    )
    if count != 1 or json.loads(manifest)["version"] != version:
        raise ValueError("Could not update the bundle version in manifest.json.")
    project_file.write_text(updated, encoding="utf-8")
    manifest_file.write_text(manifest, encoding="utf-8")
    subprocess.run(["uv", "lock", "--quiet"], check=True)


def publish_release(tag: str, previous: str | None) -> None:
    existing = subprocess.run(
        ["gh", "release", "view", tag, "--json", "isDraft,isPrerelease"],
        capture_output=True,
        text=True,
    )
    if existing.returncode == 0:
        release = json.loads(existing.stdout)
        if release["isDraft"] or release["isPrerelease"]:
            raise RuntimeError(f"{tag} already exists as a draft or prerelease.")
        print(f"Reusing the published GitHub Release {tag}.")
        return
    command = [
        "gh",
        "release",
        "create",
        tag,
        "--verify-tag",
        "--title",
        tag,
        "--generate-notes",
        "--latest",
    ]
    if previous:
        command.extend(["--notes-start-tag", previous])
    subprocess.run(command, check=True)


def main() -> None:
    source = os.environ["GITHUB_SHA"]
    if git("rev-parse", "HEAD") != source:
        raise RuntimeError("Expected a checkout of the tested main commit.")
    if not is_ancestor(source, "origin/main"):
        raise RuntimeError("The tested commit must be reachable from main.")

    tags = sorted(
        (tag for tag in git("tag", "--list", "v*").splitlines() if STABLE_TAG.fullmatch(tag)),
        key=version_key,
    )
    if not tags:
        raise RuntimeError("A stable Git tag is required to seed release numbering.")
    latest = tags[-1]
    latest_commit = git("rev-parse", f"{latest}^{{commit}}")
    if is_ancestor(source, latest_commit):
        # A retry can resume after the tag push succeeded and the Release call failed.
        parents_and_subject = git("show", "-s", "--format=%P%n%s", latest_commit)
        if parents_and_subject != f"{source}\nchore(release): {latest}":
            print(f"The tested source is already covered by {latest}.")
            return
        tag = latest
        previous = tags[-2] if len(tags) > 1 else None
        release_commit = latest_commit
    else:
        tag = next_tag(latest)
        previous = latest
        update_versions(tag[1:])
        git("add", "--", "pyproject.toml", "uv.lock", "manifest.json")
        git("commit", "-m", f"chore(release): {tag}")
        release_commit = git("rev-parse", "HEAD")
        git("tag", "-a", tag, release_commit, "-m", tag)
        git("push", "origin", f"refs/tags/{tag}")

    published_project = tomllib.loads(git("show", f"{release_commit}:pyproject.toml"))
    if published_project["project"]["version"] != tag[1:]:
        raise RuntimeError(f"Package version at {release_commit} does not match {tag}.")
    publish_release(tag, previous)
    with Path(os.environ["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as output:
        output.write(f"tag={tag}\ncommit={release_commit}\n")


if __name__ == "__main__":
    main()
