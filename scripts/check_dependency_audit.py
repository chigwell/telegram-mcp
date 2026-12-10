"""Compare two Trivy uv.lock scans made with the same advisory database."""

import json
import sys
import tomllib
from pathlib import Path


def findings(report_path, lock_path):
    report = json.loads(report_path.read_text(encoding="utf-8"))
    (result,) = (item for item in report["Results"] if item["Type"] == "uv")
    # Trivy can log a parser warning and still exit successfully. Verify that
    # all locked registry versions (including optional and dev packages) were read.
    lock = tomllib.loads(lock_path.read_text(encoding="utf-8"))
    locked = {(p["name"], p["version"]) for p in lock["package"] if "registry" in p["source"]}
    scanned = {(p["Name"], p["Version"]) for p in result["Packages"]}
    if missing := locked - scanned:
        raise ValueError(f"Trivy did not scan locked packages: {sorted(missing)}")
    advisories = {}
    for vuln in result.get("Vulnerabilities", []):
        key = (vuln["PkgName"], vuln["VulnerabilityID"], vuln["Severity"])
        advisories.setdefault(key, set()).add(vuln["InstalledVersion"])
    return advisories


def report_changes(base, current):
    print("### Dependency audit")
    if not current:
        print("No High or Critical advisories in the locked dependencies.")
    blocked = False
    for key, versions in sorted(current.items()):
        package, advisory, severity = key
        is_new = key not in base
        if is_new and severity == "CRITICAL":
            blocked = True
        status = "new" if is_new else "existing"
        print(f"- {severity} ({status}): {package} {', '.join(sorted(versions))} — {advisory}")
    return blocked


if __name__ == "__main__":
    base_report, base_lock, head_report, head_lock = map(Path, sys.argv[1:])
    old = findings(base_report, base_lock)
    new = old if head_report == base_report else findings(head_report, head_lock)
    sys.exit(report_changes(old, new))
