"""End-to-end tests for the accounts feature (auth, designs, settings, export,
deletion), in the style of test_telemetry.py: they run against the real
database configured by OM_DB_* and clean up after themselves (account deletion
cascades everything the tests created).

Run:  ./.venv/bin/pytest tests/test_accounts.py -q
"""
import json
import os
import pathlib
import uuid
import zipfile
import io

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

os.environ.setdefault("OM_ENV", "development")  # plain non-Secure cookie for TestClient

from app.backend.accounts.routers import auth_router, designs_router, me_router  # noqa: E402

MAS_EXAMPLE_DIR = pathlib.Path(__file__).resolve().parents[2] / "MAS" / "examples"


def make_app() -> FastAPI:
    app = FastAPI()
    app.include_router(auth_router)
    app.include_router(designs_router)
    app.include_router(me_router)
    return app


@pytest.fixture()
def client():
    return TestClient(make_app())


@pytest.fixture()
def mas_document():
    """A schema-valid MAS document, built from the 00_debug example. The stored
    example predates the removal of core 'magneticCircuit' from the schema
    (stale-examples issue reported to MAS via ABT), so strip that key; the
    result must validate — fail loudly if it drifts again."""
    from app.backend.accounts.mas_validation import validate_mas

    with open(MAS_EXAMPLE_DIR / "00_debug.json") as f:
        document = json.load(f)
    document["magnetic"]["core"]["functionalDescription"].pop("magneticCircuit", None)
    errors = validate_mas(document)
    if errors:
        raise RuntimeError(f"00_debug.json (minus magneticCircuit) no longer validates: {errors[:3]}")
    return document


@pytest.fixture()
def account(client):
    """A registered, logged-in account. Deleted (with cascades) on teardown."""
    email = f"pytest-{uuid.uuid4().hex[:12]}@example.com"
    password = "pytest-password-1"
    response = client.post("/auth/register", json={"email": email, "password": password})
    assert response.status_code == 200, response.text
    created = {"email": email, "password": password, "user": response.json()}
    yield created
    # a test may change the password (reset); delete with the current one
    client.post("/auth/login", json={"email": email, "password": created["password"]})
    client.request("DELETE", "/me", json={"password": created["password"]})


def test_register_login_logout_me(client):
    email = f"pytest-{uuid.uuid4().hex[:12]}@example.com"
    password = "pytest-password-1"

    # check_email before registration
    assert client.post("/auth/check_email", json={"email": email}).json() == {"exists": False}

    # register sets a session cookie and /auth/me works
    response = client.post("/auth/register", json={"email": email, "password": password})
    assert response.status_code == 200, response.text
    assert response.json()["email"] == email
    assert response.json()["display_name"] == email.split("@")[0]
    assert client.get("/auth/me").status_code == 200

    try:
        assert client.post("/auth/check_email", json={"email": email}).json() == {"exists": True}

        # duplicate register refused
        assert client.post("/auth/register", json={"email": email, "password": password}).status_code == 409

        # logout kills the session
        assert client.post("/auth/logout").status_code == 200
        assert client.get("/auth/me").status_code == 401

        # wrong password refused, right password logs in
        assert client.post("/auth/login", json={"email": email, "password": "wrong-password"}).status_code == 401
        assert client.post("/auth/login", json={"email": email, "password": password}).status_code == 200
        assert client.get("/auth/me").status_code == 200
    finally:
        client.request("DELETE", "/me", json={"password": password})


def test_register_rejects_weak_input(client):
    assert client.post("/auth/register", json={"email": "not-an-email", "password": "long-enough-1"}).status_code == 422
    assert client.post("/auth/register",
                       json={"email": f"pytest-{uuid.uuid4().hex[:8]}@example.com", "password": "short"}).status_code == 422


def test_designs_crud_revisions_and_conflict(client, account, mas_document):
    # anonymous is rejected
    anonymous = TestClient(make_app())
    assert anonymous.get("/designs").status_code == 401

    # create — valid document is stored with schema_valid true and no errors
    response = client.post("/designs", json={"name": "Test transformer", "mas": mas_document})
    assert response.status_code == 200, response.text
    design = response.json()
    assert design["version"] == 1 and design["revisions"] == 1
    assert design["schema_valid"] is True and design["schema_errors"] == []

    # list
    listing = client.get("/designs").json()["designs"]
    assert len(listing) == 1 and listing[0]["name"] == "Test transformer"

    # get returns the document byte-identical
    fetched = client.get(f"/designs/{design['id']}").json()
    assert fetched["mas"] == mas_document
    assert fetched["mas_version"]

    # identical save is a no-op (with correct If-Match)
    response = client.put(f"/designs/{design['id']}",
                          headers={"If-Match": "1"}, json={"mas": mas_document})
    assert response.status_code == 200 and response.json()["unchanged"] is True
    assert response.json()["version"] == 1

    # a real change bumps version + revision
    changed = json.loads(json.dumps(mas_document))
    changed["magnetic"]["manufacturerInfo"] = (changed["magnetic"].get("manufacturerInfo") or {})
    changed["magnetic"]["manufacturerInfo"]["reference"] = "pytest-changed-reference"
    response = client.put(f"/designs/{design['id']}",
                          headers={"If-Match": "1"}, json={"mas": changed})
    assert response.status_code == 200, response.text
    assert response.json()["version"] == 2 and response.json()["unchanged"] is False

    # stale If-Match conflicts with the current version in the payload
    response = client.put(f"/designs/{design['id']}",
                          headers={"If-Match": "1"}, json={"mas": mas_document})
    assert response.status_code == 409
    assert response.json()["detail"]["current_version"] == 2

    # missing If-Match when saving is refused
    assert client.put(f"/designs/{design['id']}", json={"mas": mas_document}).status_code == 428

    # revisions listed newest-first, both fetchable
    revisions = client.get(f"/designs/{design['id']}/revisions").json()["revisions"]
    assert [r["revision"] for r in revisions] == [2, 1]
    assert client.get(f"/designs/{design['id']}/revisions/1").json()["mas"] == mas_document
    assert client.get(f"/designs/{design['id']}/revisions/2").json()["mas"] == changed

    # rename without mas needs no If-Match
    response = client.put(f"/designs/{design['id']}", json={"name": "Renamed transformer"})
    assert response.status_code == 200 and response.json()["name"] == "Renamed transformer"

    # delete hides it
    assert client.delete(f"/designs/{design['id']}").status_code == 200
    assert client.get(f"/designs/{design['id']}").status_code == 404
    assert client.get("/designs").json()["designs"] == []


def test_design_flags_invalid_mas(client, account):
    # Invalid documents are stored (quarantined) but explicitly flagged, with
    # the exact validation errors surfaced in the response and the listing.
    response = client.post("/designs", json={"name": "Broken", "mas": {"not": "a mas document"}})
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["schema_valid"] is False
    assert body["schema_errors"]

    listing = client.get("/designs").json()["designs"]
    assert listing[0]["schema_valid"] is False
    fetched = client.get(f"/designs/{body['id']}").json()
    assert fetched["schema_valid"] is False and fetched["mas"] == {"not": "a mas document"}


def test_settings_roundtrip(client, account):
    assert client.get("/me/settings").json()["settings"] is None
    payload = {"adviserSettings": {"useOnlyCoresInStock": True}, "theme": "dark"}
    response = client.put("/me/settings", json={"settings": payload})
    assert response.status_code == 200 and response.json()["settings"] == payload
    # Whole-document writes are read back as a version-2 document: the legacy
    # blob becomes the single "settings" section (see test_settings_legacy_...).
    stored = client.get("/me/settings").json()["settings"]
    assert stored["version"] == 2
    assert stored["sections"]["settings"]["values"] == payload


def test_settings_sections_merge_per_section(client, account):
    # A version-2 document grows one section at a time; an older edit to a
    # section is refused with the stored copy, a different section is untouched.
    r = client.patch("/me/settings/sections/settings",
                     json={"values": {"adviserSettings": {"maximumTemperature": 99}}, "updatedAt": "2026-09-05T10:00:00.000Z"})
    assert r.status_code == 200, r.text
    r = client.patch("/me/settings/sections/models",
                     json={"values": {"selectedModels": {"coreLosses": "IGSE"}}, "updatedAt": "2026-09-05T10:05:00.000Z"})
    assert r.status_code == 200, r.text
    doc = client.get("/me/settings").json()["settings"]
    assert doc["version"] == 2 and set(doc["sections"]) == {"settings", "models"}
    assert doc["sections"]["settings"]["values"]["adviserSettings"]["maximumTemperature"] == 99

    stale = client.patch("/me/settings/sections/settings",
                         json={"values": {"adviserSettings": {"maximumTemperature": 50}}, "updatedAt": "2026-09-05T09:00:00.000Z"})
    assert stale.status_code == 409
    assert stale.json()["detail"]["section"]["values"]["adviserSettings"]["maximumTemperature"] == 99

    newer = client.patch("/me/settings/sections/settings",
                         json={"values": {"adviserSettings": {"maximumTemperature": 120}}, "updatedAt": "2026-09-05T11:00:00.000Z"})
    assert newer.status_code == 200
    doc = client.get("/me/settings").json()["settings"]
    assert doc["sections"]["settings"]["values"]["adviserSettings"]["maximumTemperature"] == 120
    assert doc["sections"]["models"]["values"]["selectedModels"]["coreLosses"] == "IGSE"

    assert client.patch("/me/settings/sections/bad name", json={"values": {}, "updatedAt": "x"}).status_code == 422


def test_settings_legacy_document_is_read_as_one_section(client, account):
    # A pre-sections document (the whole settings store) is served as a single
    # "settings" section stamped with the row's updated_at, and a section
    # patch upgrades the document in place.
    legacy = {"adviserSettings": {"useOnlyCoresInStock": True}, "loadingGif": "/images/loading.gif"}
    assert client.put("/me/settings", json={"settings": legacy}).status_code == 200
    doc = client.get("/me/settings").json()["settings"]
    assert doc["version"] == 2 and list(doc["sections"]) == ["settings"]
    assert doc["sections"]["settings"]["values"] == legacy
    assert doc["sections"]["settings"]["updatedAt"]

    r = client.patch("/me/settings/sections/magneticBuilder",
                     json={"values": {"enableGraphs": True}, "updatedAt": "2099-01-01T00:00:00.000Z"})
    assert r.status_code == 200
    doc = client.get("/me/settings").json()["settings"]
    assert set(doc["sections"]) == {"settings", "magneticBuilder"}
    assert doc["sections"]["settings"]["values"] == legacy


def test_change_password_invalidates_other_sessions(client, account):
    other = TestClient(make_app())
    assert other.post("/auth/login",
                      json={"email": account["email"], "password": account["password"]}).status_code == 200
    assert other.get("/auth/me").status_code == 200

    response = client.post("/auth/change_password", json={
        "current_password": account["password"],
        "new_password": "pytest-password-2",
    })
    assert response.status_code == 200
    account["password"] = "pytest-password-2"

    assert other.get("/auth/me").status_code == 401       # other session killed
    assert client.get("/auth/me").status_code == 200      # this one survives


def test_export_zip(client, account, mas_document):
    client.post("/designs", json={"name": "Export me", "mas": mas_document})
    response = client.get("/me/export")
    assert response.status_code == 200
    archive = zipfile.ZipFile(io.BytesIO(response.content))
    names = archive.namelist()
    assert "profile.json" in names
    assert any(n.startswith("designs/Export me-") for n in names)


def test_export_with_very_long_design_name(client, account, mas_document):
    """ABT #3493: a design name longer than a zip entry name can hold (65535
    bytes; here 80000 UTF-8 bytes) made GET /me/export answer 500. The export
    must succeed, every file name must fit one file-system path component
    (255 bytes), and the full name must still be in the export."""
    long_name = "\u00fc" * 40000
    created = client.post("/designs", json={"name": long_name, "mas": mas_document})
    assert created.status_code == 200, created.text
    design_id = created.json()["id"]

    response = client.get("/me/export")
    assert response.status_code == 200, response.text
    archive = zipfile.ZipFile(io.BytesIO(response.content))
    for name in archive.namelist():
        assert len(name.rsplit("/", 1)[-1].encode("utf-8")) <= 255, name[:80]
    index = json.loads(archive.read("designs.json"))["designs"]
    entry = next(e for e in index if e["id"] == design_id)
    assert entry["name"] == long_name
    assert json.loads(archive.read(entry["file"])) == mas_document


def test_delete_account_cascades(client, mas_document):
    email = f"pytest-{uuid.uuid4().hex[:12]}@example.com"
    password = "pytest-password-1"
    assert client.post("/auth/register", json={"email": email, "password": password}).status_code == 200
    client.post("/designs", json={"name": "Doomed", "mas": mas_document})

    assert client.request("DELETE", "/me", json={"password": "wrong-password"}).status_code == 401
    assert client.request("DELETE", "/me", json={"password": password}).status_code == 200
    assert client.get("/auth/me").status_code == 401
    assert client.post("/auth/check_email", json={"email": email}).json() == {"exists": False}


def test_password_reset_without_smtp_is_503(client):
    if any(os.getenv(v) for v in ("OM_SMTP_HOST",)):
        pytest.skip("SMTP is configured in this environment")
    response = client.post("/auth/request_password_reset", json={"email": "whoever@example.com"})
    assert response.status_code == 503


def test_password_reset_signs_out_every_session(client, account):
    """A reset proves only control of the mailbox: every existing session
    (including one an attacker stole) must die with it (ABT #3488)."""
    from app.backend.accounts.db import get_session_factory
    from app.backend.accounts.models import User
    from app.backend.accounts.routers.auth import RESET_TOKEN_LIFETIME, _issue_email_token

    stolen = TestClient(make_app())
    assert stolen.post("/auth/login", json={"email": account["email"], "password": account["password"]}).status_code == 200
    assert client.get("/auth/me").status_code == 200
    assert stolen.get("/auth/me").status_code == 200

    db = get_session_factory()()
    try:
        user = db.query(User).filter(User.email == account["email"]).one()
        token = _issue_email_token(db, user, "reset", RESET_TOKEN_LIFETIME)
    finally:
        db.close()

    new_password = "pytest-password-2"
    anonymous = TestClient(make_app())
    response = anonymous.post("/auth/reset_password", json={"token": token, "new_password": new_password})
    assert response.status_code == 200, response.text
    account["password"] = new_password  # the fixture's teardown deletes with this

    assert client.get("/auth/me").status_code == 401
    assert stolen.get("/auth/me").status_code == 401
    assert client.post("/auth/login", json={"email": account["email"], "password": new_password}).status_code == 200


def test_design_name_over_500_characters_is_refused(client, account, mas_document):
    """ABT #3493 follow-up: create and rename refuse a name over 500
    characters with 422 and the fixed code 'design_name_too_long'; 500 is
    accepted, and sending the stored name back on a save is not a rename."""
    too_long = "n" * 501
    created = client.post("/designs", json={"name": too_long, "mas": mas_document})
    assert created.status_code == 422, created.text
    assert created.json()["detail"]["code"] == "design_name_too_long"
    assert created.json()["detail"]["max_length"] == 500

    design = client.post("/designs", json={"name": "n" * 500, "mas": mas_document})
    assert design.status_code == 200, design.text
    design = design.json()

    renamed = client.put(f"/designs/{design['id']}", json={"name": too_long})
    assert renamed.status_code == 422, renamed.text
    assert renamed.json()["detail"]["code"] == "design_name_too_long"
    assert client.get(f"/designs/{design['id']}").json()["name"] == "n" * 500

    assert client.put(f"/designs/{design['id']}", json={"name": "n" * 500}).status_code == 200
