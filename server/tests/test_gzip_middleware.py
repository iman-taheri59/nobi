# mypy: check_untyped_defs = False
"""The dashboard must not travel uncompressed (quick win, 2026-12-24).

`index.html` is ~660 KB and `nbx-core.js` ~113 KB, both served whole; every
JSON answer (universe, signals, reports) is wide too. GZipMiddleware with
`minimum_size=1024` cuts the first load to a fraction of that on any
connection. These tests pin the wiring: a client that asks for gzip gets it
on a large body, a client that refuses gets the original bytes, and a body
that arrives decoded still parses as the real document.
"""
from __future__ import annotations

import gzip
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fastapi.testclient import TestClient

import main


def _decoded(raw: bytes) -> bytes:
    """httpx may or may not have transparently decoded; accept either."""
    if raw[:2] == b"\x1f\x8b":
        return gzip.decompress(raw)
    return raw


def test_large_document_is_gzipped_when_the_client_asks():
    with TestClient(main.app) as client:
        r = client.get("/index.html", headers={"Accept-Encoding": "gzip"})
    assert r.status_code == 200
    assert "gzip" in (r.headers.get("content-encoding") or "")
    body = _decoded(r.content).lower()
    assert b"<html" in body[:4000], "the payload must still be the real document"


def test_identity_client_gets_the_original_bytes():
    with TestClient(main.app) as client:
        r = client.get("/index.html", headers={"Accept-Encoding": "identity"})
    assert r.status_code == 200
    assert "content-encoding" not in r.headers
    assert b"<html" in r.content[:4000].lower()
