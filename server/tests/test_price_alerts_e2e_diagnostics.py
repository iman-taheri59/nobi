"""The E2E failure summary is useful without printing login secrets."""
from __future__ import annotations

import importlib
import json
from pathlib import Path

import pytest


@pytest.fixture
def e2e(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "scripts"))
    return importlib.import_module("price_alerts_e2e_test")


def test_login_diagnostics_counts_and_redacts(e2e):
    class Page:
        def evaluate(self, script, expected):
            assert "password_matches_fixture" in script
            assert expected == {"user": e2e.USERS["viewer"], "password": e2e.PASSWORD}
            return {"password_matches_fixture": True, "error_message_shown": True}

    session = e2e.Session(role="viewer", context=None, page=Page())
    session.requests.extend([
        {"method": "POST", "path": "/api/auth/login"},
        {"method": "GET", "path": "/api/auth/me"},
    ])
    session.login_responses.append(401)
    result = e2e.login_diagnostics(session)
    assert result["login_posts"] == 1
    assert result["login_response_statuses"] == [401]
    assert result["page"]["password_matches_fixture"] is True
    rendered = json.dumps(result)
    assert e2e.PASSWORD not in rendered
    assert e2e.USERS["viewer"] not in rendered


def test_login_diagnostics_handles_closed_page(e2e):
    class ClosedPage:
        def evaluate(self, *_args):
            raise RuntimeError("page is closed")

    session = e2e.Session(role="owner", context=None, page=ClosedPage())
    session.login_failed_requests = 1
    result = e2e.login_diagnostics(session)
    assert result["page"] == "unavailable"
    assert result["login_failed_requests"] == 1
    assert result["login_response_statuses"] == []
