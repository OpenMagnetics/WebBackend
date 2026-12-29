"""End-to-end tests for share links (Phase 3), same style as the other
account suites: real DB, self-cleaning via account deletion.
"""
import json
import os
import pathlib
import uuid

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

os.environ.setdefault("OM_ENV", "development")

from app.backend.accounts.routers import (  # noqa: E402
    auth_router, designs_router, inventory_router, me_router, shares_router,
)

MAS_DATA_DIR = pathlib.Path(__file__).resolve().parents[2] / "MAS" / "data"


def make_app() -> FastAPI:
    app = FastAPI()
    for router in (auth_router, designs_router, inventory_router, me_router, shares_router):
        app.include_router(router)
    return app


def register(client, tag):
    email = f"pytest-share-{tag}-{uuid.uuid4().hex[:10]}@example.com"
    response = client.post("/auth/register", json={"email": email, "password": "pytest-password-1"})
    assert response.status_code == 200, response.text
    return email


@pytest.fixture()
def alice():
    client = TestClient(make_app())
    register(client, "alice")
    yield client
    client.request("DELETE", "/me", json={"password": "pytest-password-1"})


@pytest.fixture()
def bob():
    client = TestClient(make_app())
    register(client, "bob")
    yield client
    client.request("DELETE", "/me", json={"password": "pytest-password-1"})


@pytest.fixture()
def mas_document():
    from app.backend.accounts.mas_validation import validate_mas
    with open(pathlib.Path(__file__).resolve().parents[2] / "MAS" / "examples" / "00_debug.json") as f:
        document = json.load(f)
    document["magnetic"]["core"]["functionalDescription"].pop("magneticCircuit", None)
    assert not validate_mas(document)
    return document


def test_design_share_lifecycle(alice, mas_document):
    design = alice.post("/designs", json={"name": "Shared trafo", "mas": mas_document}).json()

    link = alice.post(f"/designs/{design['id']}/share", json={}).json()
    assert link["kind"] == "design" and link["design_name"] == "Shared trafo"
    token = link["token"]

    # anyone (no session) can open it
    anonymous = TestClient(make_app())
    shared = anonymous.get(f"/share/d/{token}")
    assert shared.status_code == 200, shared.text
    assert shared.json()["name"] == "Shared trafo"
    assert shared.json()["mas"] == mas_document
    assert "max-age" in shared.headers.get("cache-control", "")

    # visit counter moved
    listed = alice.get("/me/shares").json()["shares"]
    assert listed[0]["visit_count"] >= 1

    # revoke kills it
    assert alice.delete(f"/shares/{link['id']}").status_code == 200
    assert anonymous.get(f"/share/d/{token}").status_code == 404


def test_design_share_pinned_revision(alice, mas_document):
    design = alice.post("/designs", json={"name": "Pinned", "mas": mas_document}).json()
    changed = json.loads(json.dumps(mas_document))
    changed["magnetic"]["manufacturerInfo"] = changed["magnetic"].get("manufacturerInfo") or {}
    changed["magnetic"]["manufacturerInfo"]["reference"] = "pytest-v2"
    alice.put(f"/designs/{design['id']}", headers={"If-Match": "1"}, json={"mas": changed})

    pinned = alice.post(f"/designs/{design['id']}/share", json={"pinned_revision": 1}).json()
    latest = alice.post(f"/designs/{design['id']}/share", json={}).json()

    anonymous = TestClient(make_app())
    assert anonymous.get(f"/share/d/{pinned['token']}").json()["mas"] == mas_document
    assert anonymous.get(f"/share/d/{latest['token']}").json()["mas"] == changed

    # nonexistent revision refused
    assert alice.post(f"/designs/{design['id']}/share", json={"pinned_revision": 99}).status_code == 404


def test_inventory_share_and_mount(alice, bob):
    with open(MAS_DATA_DIR / "wires.ndjson") as f:
        wire = json.loads(f.readline())
    alice.post("/inventory", json={"part_type": "wire", "source": "private", "mas": wire})
    alice.post("/inventory", json={"part_type": "core", "source": "catalog", "catalog_ref": "Some Core"})

    token = alice.post("/inventory/share").json()["token"]

    # public view
    anonymous = TestClient(make_app())
    shared = anonymous.get(f"/share/i/{token}").json()
    assert len(shared["parts"]) == 2
    assert shared["owner"].startswith("pytest-share-alice")

    # anonymous cannot mount; the owner cannot mount their own
    assert anonymous.post(f"/share/i/{token}/mount").status_code == 401
    assert alice.post(f"/share/i/{token}/mount").status_code == 422

    # bob mounts: alice's parts appear in bob's engine context
    assert bob.post(f"/share/i/{token}/mount").status_code == 200
    context = bob.get("/inventory/context.json").json()
    assert [w["name"] for w in context["context"]["wires"]] == [wire["name"]]
    assert context["catalogRefs"]["cores"] == ["Some Core"]
    assert bob.get("/me/mounts").json()["mounts"][0]["token"] == token

    # unmount clears it
    assert bob.request("DELETE", f"/share/i/{token}/mount").status_code == 200
    context = bob.get("/inventory/context.json").json()
    assert context["context"] == {} and context["catalogRefs"] == {}

    # remount, then alice revokes -> bob's context is clean again
    bob.post(f"/share/i/{token}/mount")
    link_id = alice.get("/me/shares").json()["shares"][0]["id"]
    alice.delete(f"/shares/{link_id}")
    assert anonymous.get(f"/share/i/{token}").status_code == 404
    context = bob.get("/inventory/context.json").json()
    assert context["context"] == {} and context["catalogRefs"] == {}


def test_org_design_share_follows_the_edit_rule(mas_document):
    """ABT #3494: POST /designs/{id}/share answered 404 for every org-owned
    design. It now follows the rule that decides who may edit an org design
    (designs._get_own_design, write=True): any org role but viewer may share
    it, a viewer gets 403, a non-member 404."""
    from app.backend.accounts.routers import orgs_router

    def org_app():
        app = make_app()
        app.include_router(orgs_router)
        return app

    clients = {}
    for role in ("owner", "member", "viewer", "outsider"):
        clients[role] = TestClient(org_app())
        email = f"pytest-share-org-{role}-{uuid.uuid4().hex[:10]}@example.com"
        response = clients[role].post("/auth/register", json={"email": email, "password": "pytest-password-1"})
        assert response.status_code == 200, response.text
        clients[role].email = email
    owner = clients["owner"]
    org_id = owner.post("/orgs", json={"name": "Share Org", "slug": f"share-{uuid.uuid4().hex[:8]}"}).json()["id"]
    try:
        for role in ("member", "viewer"):
            invitation = owner.post(f"/orgs/{org_id}/invitations",
                                    json={"email": clients[role].email, "role": role}).json()
            assert clients[role].post(f"/orgs/invitations/{invitation['id']}/accept").status_code == 200

        design = owner.post(f"/designs?org={org_id}", json={"name": "Org trafo", "mas": mas_document}).json()

        link = clients["member"].post(f"/designs/{design['id']}/share", json={})
        assert link.status_code == 200, link.text
        assert link.json()["design_name"] == "Org trafo"
        shared = TestClient(make_app()).get(f"/share/d/{link.json()['token']}")
        assert shared.status_code == 200, shared.text
        assert shared.json()["mas"] == mas_document

        assert clients["viewer"].post(f"/designs/{design['id']}/share", json={}).status_code == 403
        assert clients["outsider"].post(f"/designs/{design['id']}/share", json={}).status_code == 404
    finally:
        owner.delete(f"/orgs/{org_id}")
        for client in clients.values():
            client.request("DELETE", "/me", json={"password": "pytest-password-1"})


def test_org_share_links_revoked_by_admins_and_on_leaving(mas_document):
    """The owner and admins of an org may revoke any share link on an org
    design (viewers 403, outsiders 404, a link on a personal design stays
    out of their reach). A person's links on the org's designs are revoked
    when they leave the org or are removed from it; their links on personal
    designs stay live."""
    from app.backend.accounts.routers import orgs_router

    def org_app():
        app = make_app()
        app.include_router(orgs_router)
        return app

    roles = ("owner", "admin", "member", "leaver", "viewer", "outsider")
    clients = {}
    for role in roles:
        clients[role] = TestClient(org_app())
        email = f"pytest-revoke-{role}-{uuid.uuid4().hex[:10]}@example.com"
        response = clients[role].post("/auth/register", json={"email": email, "password": "pytest-password-1"})
        assert response.status_code == 200, response.text
        clients[role].email = email
    owner = clients["owner"]
    anonymous = TestClient(make_app())
    org_id = owner.post("/orgs", json={"name": "Revoke Org", "slug": f"revoke-{uuid.uuid4().hex[:8]}"}).json()["id"]
    try:
        for role, org_role in (("admin", "admin"), ("member", "member"), ("leaver", "member"), ("viewer", "viewer")):
            invitation = owner.post(f"/orgs/{org_id}/invitations",
                                    json={"email": clients[role].email, "role": org_role}).json()
            assert clients[role].post(f"/orgs/invitations/{invitation['id']}/accept").status_code == 200

        org_design = owner.post(f"/designs?org={org_id}", json={"name": "Org trafo", "mas": mas_document}).json()
        member = clients["member"]
        personal = member.post("/designs", json={"name": "Mine", "mas": mas_document}).json()

        def share(client, design):
            response = client.post(f"/designs/{design['id']}/share", json={})
            assert response.status_code == 200, response.text
            return response.json()

        def is_live(link):
            return anonymous.get(f"/share/d/{link['token']}").status_code == 200

        first = share(member, org_design)
        second = share(member, org_design)
        personal_link = share(member, personal)
        leaver_link = share(clients["leaver"], org_design)

        # who may revoke a member's link on an org design
        assert clients["viewer"].delete(f"/shares/{first['id']}").status_code == 403
        assert clients["outsider"].delete(f"/shares/{first['id']}").status_code == 404
        assert clients["admin"].delete(f"/shares/{personal_link['id']}").status_code == 404
        assert clients["admin"].delete(f"/shares/{first['id']}").status_code == 200
        assert not is_live(first)
        assert owner.delete(f"/shares/{second['id']}").status_code == 200
        assert not is_live(second)

        # removed by an admin: their org-design links go, personal ones stay
        third = share(member, org_design)
        members = owner.get(f"/orgs/{org_id}/members").json()["members"]
        member_id = next(m["id"] for m in members if m["email"] == member.email)
        assert clients["admin"].delete(f"/orgs/{org_id}/members/{member_id}").status_code == 200
        assert not is_live(third)
        assert is_live(personal_link)

        # leaving on one's own does the same
        leaver_id = next(m["id"] for m in members if m["email"] == clients["leaver"].email)
        assert clients["leaver"].delete(f"/orgs/{org_id}/members/{leaver_id}").status_code == 200
        assert not is_live(leaver_link)
    finally:
        owner.delete(f"/orgs/{org_id}")
        for client in clients.values():
            client.request("DELETE", "/me", json={"password": "pytest-password-1"})


def test_org_inventory_share(alice):
    """ABT #3869: sharing an org's inventory published the user's personal
    parts. The link now shows the org's approved parts, and only the owner and
    admins may make it (Alf, 2026-12-29)."""
    from app.backend.accounts.routers import orgs_router

    def org_app():
        app = make_app()
        app.include_router(orgs_router)
        return app

    clients = {}
    for role in ("owner", "admin", "librarian", "member", "viewer", "outsider"):
        clients[role] = TestClient(org_app())
        email = f"pytest-orginv-{role}-{uuid.uuid4().hex[:10]}@example.com"
        response = clients[role].post("/auth/register", json={"email": email, "password": "pytest-password-1"})
        assert response.status_code == 200, response.text
        clients[role].email = email
    owner, admin, outsider = clients["owner"], clients["admin"], clients["outsider"]
    anonymous = TestClient(make_app())
    org_id = owner.post("/orgs", json={"name": "Parts Org", "slug": f"parts-{uuid.uuid4().hex[:8]}"}).json()["id"]
    try:
        for role in ("admin", "librarian", "member", "viewer"):
            invitation = owner.post(f"/orgs/{org_id}/invitations",
                                    json={"email": clients[role].email, "role": role}).json()
            assert clients[role].post(f"/orgs/invitations/{invitation['id']}/accept").status_code == 200

        def add(client, name, query=""):
            response = client.post(f"/inventory{query}",
                                   json={"part_type": "core", "source": "catalog", "catalog_ref": name})
            assert response.status_code == 200, response.text

        def catalog_cores(client):
            return client.get("/inventory/context.json").json()["catalogRefs"].get("cores", [])

        add(admin, "Private Core")
        add(owner, "Org Core", f"?org={org_id}")
        add(clients["member"], "Proposed Core", f"?org={org_id}")   # not approved yet

        for role, status in (("librarian", 403), ("member", 403), ("viewer", 403), ("outsider", 404)):
            assert clients[role].post(f"/inventory/share?org={org_id}").status_code == status, role

        link = admin.post(f"/inventory/share?org={org_id}")
        assert link.status_code == 200, link.text
        assert link.json()["organization"] == "Parts Org"
        token = link.json()["token"]
        shared = anonymous.get(f"/share/i/{token}").json()
        assert shared["owner"] == "Parts Org"
        assert [part["name"] for part in shared["parts"]] == ["Org Core"]

        # the personal inventory still shares as before
        personal = anonymous.get(f"/share/i/{admin.post('/inventory/share').json()['token']}").json()
        assert [part["name"] for part in personal["parts"]] == ["Private Core"]

        # mounting: an outsider designs with the org's parts, a member already does
        assert clients["member"].post(f"/share/i/{token}/mount").status_code == 422
        assert outsider.post(f"/share/i/{token}/mount").status_code == 200
        assert catalog_cores(outsider) == ["Org Core"]
        assert outsider.get("/me/mounts").json()["mounts"][0]["owner"] == "Parts Org"

        # revoking: the org's owner and admins, nobody else
        assert outsider.delete(f"/shares/{link.json()['id']}").status_code == 404
        assert clients["librarian"].delete(f"/shares/{link.json()['id']}").status_code == 403
        assert owner.delete(f"/shares/{link.json()['id']}").status_code == 200
        assert anonymous.get(f"/share/i/{token}").status_code == 404
        assert catalog_cores(outsider) == []

        # an admin who leaves takes the link along
        second = admin.post(f"/inventory/share?org={org_id}").json()["token"]
        membership = next(m["id"] for m in owner.get(f"/orgs/{org_id}/members").json()["members"]
                          if m["email"] == admin.email)
        assert admin.delete(f"/orgs/{org_id}/members/{membership}").status_code == 200
        assert anonymous.get(f"/share/i/{second}").status_code == 404
    finally:
        owner.delete(f"/orgs/{org_id}")
        for client in clients.values():
            client.request("DELETE", "/me", json={"password": "pytest-password-1"})
