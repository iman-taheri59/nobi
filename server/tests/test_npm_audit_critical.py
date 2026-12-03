"""The npm audit gate must fail on critical advisories, not just high."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

GATE = Path(__file__).resolve().parents[2] / "scripts" / "audit_gate.py"
EXCEPTED_HIGH = "GHSA-fc5q-39xc-vjpf"


def _valid_report(vulnerabilities: dict) -> dict:
    levels = ("info", "low", "moderate", "high", "critical")
    counts = {level: sum(isinstance(v, dict) and v.get("severity") == level
                         for v in vulnerabilities.values()) for level in levels}
    return {"auditReportVersion": 2, "vulnerabilities": vulnerabilities,
            "metadata": {"vulnerabilities": {**counts, "total": sum(counts.values())}}}


def _run(tmp_path: Path, vulnerabilities: dict) -> subprocess.CompletedProcess:
    report = tmp_path / "audit.json"
    report.write_text(json.dumps(_valid_report(vulnerabilities)), encoding="utf-8")
    return subprocess.run([sys.executable, str(GATE), str(report)], capture_output=True, text=True,
                          encoding="utf-8", env={**os.environ, "PYTHONIOENCODING": "utf-8"})


def _advisory(identifier: str) -> dict:
    return {"url": "https://github.com/advisories/" + identifier}


def test_subprocess_output_is_utf8_with_non_utf8_parent(tmp_path, monkeypatch):
    # Both helpers must override a legacy parent encoding for the child. Their
    # parent explicitly decodes stdout as UTF-8; a child inheriting cp1252 emits
    # the exception notice's em dash as 0x97 and breaks decoding on Windows.
    monkeypatch.setenv("PYTHONIOENCODING", "cp1252")
    advisory = {"severity": "high", "via": [_advisory(EXCEPTED_HIGH)]}
    critical = {"severity": "critical", "via": ["picomatch"]}
    blocked = _run(tmp_path, {"picomatch": advisory, "consumer": critical})
    assert blocked.returncode == 1
    assert blocked.stdout is not None and "consumer (critical)" in blocked.stdout
    allowed = _run_report(tmp_path, _valid_report({"picomatch": advisory}))
    assert allowed.returncode == 0
    assert allowed.stdout is not None and EXCEPTED_HIGH in allowed.stdout


def test_direct_critical_blocks(tmp_path):
    result = _run(tmp_path, {"cross-spawn": {"severity": "critical", "via": [_advisory("GHSA-ghv9-86vm-4v8m")]}})
    assert result.returncode == 1
    assert "critical" in result.stdout and "GHSA-ghv9-86vm-4v8m" in result.stdout


def test_indirect_critical_blocks_even_for_high_exception(tmp_path):
    report = {"dependency": {"severity": "high", "via": [_advisory(EXCEPTED_HIGH)]},
              "consumer": {"severity": "critical", "via": ["dependency"]}}
    result = _run(tmp_path, report)
    assert result.returncode == 1
    assert "consumer (critical)" in result.stdout


def test_high_exception_still_allowed_but_unlisted_high_blocks(tmp_path):
    exception = {"picomatch": {"severity": "high", "via": [_advisory(EXCEPTED_HIGH)]}}
    assert _run(tmp_path, exception).returncode == 0
    exception["other"] = {"severity": "high", "via": [_advisory("GHSA-aaaa-bbbb-cccc")]}
    assert _run(tmp_path, exception).returncode == 1


def test_lower_severities_do_not_block(tmp_path):
    result = _run(tmp_path, {"x": {"severity": "moderate", "via": [_advisory("GHSA-aaaa-bbbb-cccc")]}})
    assert result.returncode == 0


def _run_report(tmp_path: Path, report: object, *, failed: bool = True) -> subprocess.CompletedProcess:
    path = tmp_path / "audit.json"
    path.write_text(json.dumps(report), encoding="utf-8")
    args = [sys.executable, str(GATE), str(path)]
    if failed:
        args.append("--audit-failed")
    return subprocess.run(args, capture_output=True, text=True, encoding="utf-8",
                          env={**os.environ, "PYTHONIOENCODING": "utf-8"})


def test_npm_error_is_never_a_clean_report(tmp_path):
    reports: list[object] = [{"error": {"code": "ENETUNREACH"}},
                             {"error": {"code": "ENETUNREACH"}, "vulnerabilities": {}},
                             {}, None, [], {"vulnerabilities": []}, {"vulnerabilities": None}]
    for report in reports:
        result = _run_report(tmp_path, report)
        assert result.returncode != 0, report


def test_empty_or_low_only_does_not_explain_npm_failure(tmp_path):
    for vulnerabilities in ({}, {"x": {"severity": "low", "via": []}}):
        report = _valid_report(vulnerabilities)
        assert _run_report(tmp_path, report).returncode == 1
        # In standalone use, a valid clean report is still clean.
        assert _run_report(tmp_path, report, failed=False).returncode == 0


def test_invalid_entries_fail_closed(tmp_path):
    entries: list[object] = [None, {}, {"severity": "unknown", "via": []},
                             {"severity": "high", "via": None}, {"severity": [], "via": []}]
    for entry in entries:
        assert _run_report(tmp_path, _valid_report({"bad": entry})).returncode != 0


def test_nonzero_npm_with_documented_high_remains_allowed(tmp_path):
    report = _valid_report({"picomatch": {"severity": "high", "via": [_advisory(EXCEPTED_HIGH)]}})
    result = _run_report(tmp_path, report)
    assert result.returncode == 0 and EXCEPTED_HIGH in result.stdout


def test_unknown_and_cyclic_via_cannot_hide_under_high_exception(tmp_path):
    for indirect in ("missing", "consumer", {"url": ""}, 42):
        report = _valid_report({
            "consumer": {"severity": "high", "via": [_advisory(EXCEPTED_HIGH), indirect]},
        })
        result = _run_report(tmp_path, report)
        assert result.returncode == 1 and "unresolved" in result.stdout


def test_diamond_dependencies_are_not_mistaken_for_cycles(tmp_path):
    report = _valid_report({
        "consumer": {"severity": "high", "via": ["left", "right"]},
        "left": {"severity": "high", "via": ["leaf"]},
        "right": {"severity": "high", "via": ["leaf"]},
        "leaf": {"severity": "high", "via": [_advisory(EXCEPTED_HIGH)]},
    })
    assert _run_report(tmp_path, report).returncode == 0


def test_invalid_json_and_missing_file_fail(tmp_path):
    path = tmp_path / "audit.json"
    path.write_text("{broken", encoding="utf-8")
    assert subprocess.run([sys.executable, str(GATE), str(path), "--audit-failed"], capture_output=True).returncode != 0
    path.unlink()
    assert subprocess.run([sys.executable, str(GATE), str(path), "--audit-failed"], capture_output=True).returncode != 0


def test_workflow_passes_failed_status_to_gate():
    workflow = (GATE.parents[1] / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    assert "python3 scripts/audit_gate.py /tmp/audit.json --audit-failed" in workflow


def test_incomplete_or_inconsistent_audit_v2_metadata_fails(tmp_path):
    valid = _valid_report({"p": {"severity": "high", "via": [_advisory(EXCEPTED_HIGH)]}})
    variants = [
        {"vulnerabilities": valid["vulnerabilities"]},
        {**valid, "auditReportVersion": 1},
        {**valid, "metadata": {}},
        {**valid, "metadata": {"vulnerabilities": {"high": 1}}},
        {**valid, "metadata": {"vulnerabilities": {**valid["metadata"]["vulnerabilities"], "critical": 1}}},
        {**valid, "metadata": {"vulnerabilities": {**valid["metadata"]["vulnerabilities"], "total": True}}},
    ]
    for report in variants:
        assert _run_report(tmp_path, report).returncode == 1
