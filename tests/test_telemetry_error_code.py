"""ABT #3504: a failure event carries a fixed error_code (what failed), never only free text.

POST /telemetry accepts the codes in api.TELEMETRY_ERROR_CODES and refuses any other with 422, so a typo or a new
kind of failure cannot land as an unqueryable string. error_message (the engine's text, for people) is capped.
Runs with the DB switched off: nothing is written.
"""
import os

os.environ.setdefault("OM_ENV", "development")

from fastapi.testclient import TestClient  # noqa: E402

import api  # noqa: E402
from app.backend.accounts import ratelimit  # noqa: E402


def _client(monkeypatch):
    monkeypatch.setattr(api, "use_db", False)
    ratelimit.reset()
    return TestClient(api.app)


def test_known_error_codes_are_accepted(monkeypatch):
    client = _client(monkeypatch)
    for code in sorted(api.TELEMETRY_ERROR_CODES):
        body = {"session_id": "pytest-3504", "event_type": "failure", "source": "pytest", "error_code": code,
                "error_message": "x" * 5000, "result_count": 0}
        response = client.post("/telemetry", json=body)
        assert response.status_code == 200, (code, response.text)


def test_unknown_error_code_is_refused(monkeypatch):
    client = _client(monkeypatch)
    body = {"session_id": "pytest-3504", "event_type": "failure", "source": "pytest", "error_code": "Adviser failed"}
    response = client.post("/telemetry", json=body)
    assert response.status_code == 422, response.text
    assert "error_code" in response.text


def test_event_without_error_code_is_unchanged(monkeypatch):
    client = _client(monkeypatch)
    response = client.post("/telemetry", json={"session_id": "pytest-3504", "event_type": "design_export"})
    assert response.status_code == 200, response.text


def test_background_insert_passes_error_code():
    recorded = {}

    class FakeTable:
        def record(self, **kwargs):
            recorded.update(kwargs)

    original = api.TelemetryTable
    api.TelemetryTable = FakeTable
    try:
        api.insert_telemetry_background({"session_id": "s", "event_type": "failure", "error_code": "ADVISER_FAILED",
                                         "error_message": "y" * api.TELEMETRY_ERROR_MESSAGE_MAX}, "development")
    finally:
        api.TelemetryTable = original
    assert recorded["error_code"] == "ADVISER_FAILED"
