#!/usr/bin/env python3
"""Fail on critical npm advisories and on high advisories not documented as unfixable.

`npm audit --audit-level=high` is the right instinct and the wrong gate: an
advisory can be widened (a fixed package becomes vulnerable again) or published
against a version that has no newer release, and then *every* run is red for a
reason no commit can fix. That happened on 17 Nov with `picomatch`, and a gate
that cannot pass is a gate people learn to ignore.

The gate rejects critical advisories unconditionally. A high advisory is rejected
unless it is listed in `UNFIXABLE` below with a reason and a version at which to
re-check it. An exception for a high advisory must never excuse a critical one.

Reject an npm error or an incomplete/invalid report. When the npm command has
exited nonzero, --audit-failed also requires at least one high/critical finding;
an empty or low-only report cannot explain that failure.

Usage: audit_gate.py <npm-audit-json> [--audit-failed]
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

#: Advisory source -> why it cannot be fixed from this repository, plus the
#: version at which to look again. Removing an entry is how you make the gate
#: strict again; it is deliberately not a wildcard.
UNFIXABLE: dict[str, str] = {
    "GHSA-fc5q-39xc-vjpf": (
        "picomatch ReDoS, widened to `picomatch *` after 4.0.7 — the latest "
        "release — was still flagged. Only reachable through @tailwindcss/cli's "
        "dev-time file watcher, never in the served bundle. Re-check when "
        "@parcel/watcher publishes a picomatch 5.x resolution or tailwind drops it."
    ),
}


def main(argv: list[str]) -> int:
    if len(argv) not in (2, 3) or (len(argv) == 3 and argv[2] != "--audit-failed"):
        print(__doc__, file=sys.stderr)
        return 2
    try:
        report = json.loads(Path(argv[1]).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        print(f"::error::could not read the audit report: {exc}")
        return 1

    if not isinstance(report, dict) or "error" in report:
        print("::error::npm audit returned an error or a non-object report")
        return 1
    vulns = report.get("vulnerabilities")
    metadata = report.get("metadata")
    if (report.get("auditReportVersion") != 2 or not isinstance(vulns, dict)
            or not isinstance(metadata, dict) or not isinstance(metadata.get("vulnerabilities"), dict)):
        print("::error::npm audit report has an incomplete or unsupported schema")
        return 1
    levels = ("info", "low", "moderate", "high", "critical")
    counts = dict.fromkeys(levels, 0)
    for name, vuln in vulns.items():
        if (not isinstance(vuln, dict)
                or vuln.get("severity") not in levels
                or not isinstance(vuln.get("via"), list)):
            print(f"::error::npm audit report has an invalid entry for {name!r}")
            return 1
        counts[vuln["severity"]] += 1
    totals = metadata["vulnerabilities"]
    expected = {**counts, "total": sum(counts.values())}
    if any(type(totals.get(k)) is not int or totals[k] != n for k, n in expected.items()):
        print("::error::npm audit severity counts are missing or inconsistent")
        return 1

    # `npm audit` reports one entry per affected package: the package that
    # carries the advisory (with a GHSA id in `url`) and every package that
    # depends on it, whose `via` is just the name of the one below. Resolving
    # those names to the advisory they inherit is what makes the exception list
    # about advisories rather than about package names.
    def advisory_ids(name: str, path: frozenset[str] = frozenset()) -> tuple[set[str], bool]:
        # Unknown references, cycles and invalid advisory URLs cannot justify an
        # exception. Use a per-path set so diamond-shaped graphs remain valid.
        if name in path or name not in vulns:
            return set(), True
        ids: set[str] = set()
        unresolved = not vulns[name]["via"]
        for via in vulns[name]["via"]:
            if isinstance(via, dict):
                url = via.get("url")
                if isinstance(url, str) and "/advisories/" in url and url.rsplit("/", 1)[-1]:
                    ids.add(url.rsplit("/", 1)[-1])
                else:
                    unresolved = True
            elif isinstance(via, str) and via:
                found, missing = advisory_ids(via, path | {name})
                ids.update(found)
                unresolved |= missing
            else:
                unresolved = True
        return ids, unresolved

    blocking: list[str] = []
    excepted: list[str] = []
    for name, vuln in sorted(vulns.items()):
        severity = vuln.get("severity")
        if severity not in ("high", "critical"):
            continue
        resolved_ids, unresolved = advisory_ids(name)
        ids = sorted(resolved_ids)
        seen = ", ".join(ids) or "no advisory id"
        if unresolved:
            seen += "; unresolved advisory reference"
        if severity == "high" and ids and not unresolved and all(i in UNFIXABLE for i in ids):
            excepted.append(f"  {name}: {seen}")
            for i in ids:
                print(f"::notice::excepted {i}: {UNFIXABLE[i]}")
        else:
            blocking.append(f"  {name} ({severity}): {seen}")

    if len(argv) == 3 and not blocking and not excepted:
        print("::error::npm audit failed but the report has no high or critical findings")
        return 1

    if excepted:
        print("excepted advisories (documented in scripts/audit_gate.py):")
        print("\n".join(excepted))
    if blocking:
        print("::error::critical or unexcepted high npm advisories:")
        print("\n".join(blocking))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
