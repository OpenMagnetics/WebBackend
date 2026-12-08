"""The private common-mode choke catalogue is served to signed-in users only.

These tests need no database: `get_db` is replaced by an in-memory stand-in
that answers the two lookups `current_user` makes (session row by token hash,
user row by id), so the real cookie -> session -> user path is exercised.
The catalogue itself is a synthetic NDJSON written to a temporary directory;
the real (private) catalogue never enters the repository.
"""
import datetime
import json
import os
import uuid

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

os.environ.setdefault("OM_ENV", "development")

from app.backend.accounts import security  # noqa: E402
from app.backend.accounts.db import get_db  # noqa: E402
from app.backend.accounts.models import AuthSession, User  # noqa: E402
from app.backend.accounts.routers import catalog_router  # noqa: E402
from app.backend.accounts.routers.catalog import CMC_CATALOG_PATH_VARIABLE, CatalogNotConfigured  # noqa: E402

TOKEN = "pytest-catalog-session-token"
ROWS = [
    {"magnetic": {"manufacturerInfo": {"name": "Pytest", "reference": "CMC-A"}}},
    {"magnetic": {"manufacturerInfo": {"name": "Pytest", "reference": "CMC-B"}}},
]


class InMemoryDb:
    def __init__(self):
        now = datetime.datetime.now(datetime.timezone.utc)
        user_id = uuid.uuid4()
        self.rows = {
            (AuthSession, security._hash_token(TOKEN)): AuthSession(
                token_hash=security._hash_token(TOKEN), user_id=user_id,
                expires_at=now + datetime.timedelta(days=1), last_seen_at=now),
            (User, user_id): User(id=user_id, email="pytest@example.com", display_name="pytest",
                                  password_hash="x", disabled_at=None, deleted_at=None),
        }

    def get(self, model, key):
        return self.rows.get((model, key))

    def commit(self):
        pass


def make_client(**kwargs) -> TestClient:
    app = FastAPI()
    app.include_router(catalog_router)
    db = InMemoryDb()
    app.dependency_overrides[get_db] = lambda: db
    return TestClient(app, **kwargs)


@pytest.fixture()
def catalog_file(tmp_path, monkeypatch):
    path = tmp_path / "cmcs.ndjson"
    path.write_text("".join(json.dumps(row) + "\n" for row in ROWS))
    monkeypatch.setenv(CMC_CATALOG_PATH_VARIABLE, str(path))
    return path


def signed_in_client(**kwargs) -> TestClient:
    client = make_client(**kwargs)
    client.cookies.set(security.cookie_name(), TOKEN)
    return client


def test_signed_in_user_gets_every_row(catalog_file):
    response = signed_in_client().get("/catalog/cmcs")
    assert response.status_code == 200, response.text
    assert response.headers["content-type"].startswith("application/x-ndjson")
    assert "private" in response.headers["cache-control"]
    rows = [json.loads(line) for line in response.text.splitlines() if line]
    assert rows == ROWS


def test_anonymous_request_is_401(catalog_file):
    response = make_client().get("/catalog/cmcs")
    assert response.status_code == 401
    assert "CMC-A" not in response.text


def test_unknown_session_is_401(catalog_file):
    client = make_client()
    client.cookies.set(security.cookie_name(), "not-a-session")
    response = client.get("/catalog/cmcs")
    assert response.status_code == 401


def test_missing_file_is_a_loud_error(tmp_path, monkeypatch):
    monkeypatch.setenv(CMC_CATALOG_PATH_VARIABLE, str(tmp_path / "absent.ndjson"))
    with pytest.raises(CatalogNotConfigured, match="not a file"):
        signed_in_client().get("/catalog/cmcs")
    response = signed_in_client(raise_server_exceptions=False).get("/catalog/cmcs")
    assert response.status_code == 500


def test_unset_variable_is_a_loud_error(monkeypatch):
    monkeypatch.delenv(CMC_CATALOG_PATH_VARIABLE, raising=False)
    with pytest.raises(CatalogNotConfigured, match="unset"):
        signed_in_client().get("/catalog/cmcs")
