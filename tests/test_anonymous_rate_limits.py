"""ABT #3490: the anonymous write endpoints POST /report_bug and POST /telemetry
are limited per client IP. Over the limit the answer is 429 (a status code,
which is what the web app decides on).

Nothing is written to the database here: /report_bug gets an empty body (422
until the limiter refuses it — the limiter runs before body validation), and
/telemetry runs with the DB switched off for the test.
"""
import os

os.environ.setdefault("OM_ENV", "development")

from fastapi.testclient import TestClient  # noqa: E402

import api  # noqa: E402


def test_report_bug_is_rate_limited_per_ip():
    client = TestClient(api.app)
    statuses = [client.post("/report_bug", json={}).status_code for _ in range(10)]
    assert 429 not in statuses, statuses
    over = client.post("/report_bug", json={})
    assert over.status_code == 429, over.text
    assert int(over.headers["Retry-After"]) > 0


def test_telemetry_is_rate_limited_per_ip(monkeypatch):
    monkeypatch.setattr(api, "use_db", False)
    client = TestClient(api.app)
    body = {"session_id": "pytest-rate-limit", "event_type": "pytest"}
    statuses = [client.post("/telemetry", json=body).status_code for _ in range(60)]
    assert statuses == [200] * 60, statuses
    over = client.post("/telemetry", json=body)
    assert over.status_code == 429, over.text
