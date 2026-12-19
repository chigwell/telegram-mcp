import json
from pathlib import Path
import subprocess
import sys

import pytest

pytest.importorskip("tomllib", reason="The security workflow uses Python 3.13")

CHECK = Path(__file__).resolve().parents[1] / "scripts" / "check_dependency_audit.py"


def scan(directory, version, advisories, *, scanned=True):
    directory.mkdir()
    lock = directory / "uv.lock"
    lock.write_text(
        f'[[package]]\nname="lib"\nversion="{version}"\nsource={{registry="https://example.org"}}'
    )
    result = {
        "Type": "uv",
        "Packages": [{"Name": "lib", "Version": version}] if scanned else [],
        "Vulnerabilities": [
            {
                "PkgName": "lib",
                "InstalledVersion": version,
                "VulnerabilityID": advisory,
                "Severity": severity,
            }
            for advisory, severity in advisories
        ],
    }
    report = directory / "scan.json"
    report.write_text(json.dumps({"Results": [result]}))
    return report, lock


@pytest.mark.parametrize(
    ("before", "after", "blocked"),
    [
        ([], [("CVE-1", "CRITICAL")], True),
        ([], [("CVE-1", "HIGH")], False),
        ([("CVE-1", "CRITICAL")], [("CVE-1", "CRITICAL")], False),
        ([("CVE-1", "CRITICAL")], [("CVE-2", "CRITICAL")], True),
        ([("CVE-1", "CRITICAL")], [], False),
    ],
)
def test_dependency_gate(tmp_path, before, after, blocked):
    base = scan(tmp_path / "base", "1.0", before)
    current = scan(tmp_path / "current", "1.1", after)
    result = subprocess.run(
        [sys.executable, CHECK, *base, *current], capture_output=True, text=True
    )
    assert result.returncode == int(blocked), result.stderr
    assert all(advisory in result.stdout for advisory, _ in after)


def test_incomplete_scan_fails(tmp_path):
    current = scan(tmp_path / "current", "1.0", [], scanned=False)
    result = subprocess.run(
        [sys.executable, CHECK, *current, *current], capture_output=True, text=True
    )
    assert result.returncode != 0
    assert "did not scan locked packages" in result.stderr
