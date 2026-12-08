"""An id in a URL that SQLite can't hold is a 422, never a 500.

SQLite integers are 64-bit; Python's ``sqlite3`` raises OverflowError when a
bigger int is bound to a query, and the API answered 500 for it (and sent the
error to Sentry). ``deps.RowId`` bounds ids at ``MAX_ID``; these tests catch a
route that takes a bare ``int``.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from logr.api import create_app
from logr.api.deps import MAX_ID
from logr.auth import AuthConfig
from logr.store import Store

H = {"X-Requested-With": "logr"}
BIG = "9" * 30  # past 2**63


@pytest.fixture
def client(tmp_path):
    Store(tmp_path / "ids.db").close()
    # local mode: the one user is also the admin, so admin routes are reachable
    return TestClient(create_app(tmp_path / "ids.db", auth=AuthConfig(mode="local")), raise_server_exceptions=False)


def test_every_integer_path_parameter_has_a_bound(client):
    """Reads the live OpenAPI schema, so a route added later is checked too."""
    unbounded = []
    for path, ops in client.app.openapi()["paths"].items():
        for method, op in ops.items():
            for p in op.get("parameters", []):
                if p["in"] == "path" and p["schema"].get("type") == "integer":
                    if p["schema"].get("maximum") != MAX_ID or p["schema"].get("minimum", 0) < 1:
                        unbounded.append(f"{method.upper()} {path} {{{p['name']}}}")
    assert not unbounded, f"integer ids in the URL need deps.RowId (ge=1, le=MAX_ID): {unbounded}"


# method, path with the id left as {id}, a body that is valid apart from the id
ROUTES = [
    ("DELETE", "/api/me/sessions/{id}", None),
    ("DELETE", "/api/admin/invites/{id}", None),
    ("GET", "/api/ingest/drafts/{id}", None),
    ("DELETE", "/api/ingest/drafts/{id}", None),
    ("POST", "/api/ingest/drafts/{id}/save", {"listing": {}}),
    ("DELETE", "/api/suggestions/{id}/credit", None),
    ("PUT", "/api/admin/suggestions/{id}", {}),
    ("POST", "/api/admin/suggestions/{id}/approve", None),
    ("POST", "/api/admin/suggestions/{id}/reject", {"reason": "x"}),
    ("PATCH", "/api/tracked/devpost:1/todos/{id}", {"done": True}),
    ("DELETE", "/api/tracked/devpost:1/todos/{id}", None),
    ("PUT", "/api/tracked/devpost:1/todos/{id}/assignee", {"user_id": None}),
    ("PATCH", "/api/tracked/devpost:1/notes/{id}", {"text": "x"}),
    ("DELETE", "/api/tracked/devpost:1/notes/{id}", None),
]
# DELETE /api/workspaces/{id}/invites/{id} isn't listed: workspaces are off in local mode (404 first);
# the schema test above covers its bound.


@pytest.mark.parametrize("method,path,body", ROUTES, ids=[f"{m} {p}" for m, p, _ in ROUTES])
@pytest.mark.parametrize("bad", [BIG, str(2**63), str(MAX_ID + 1), "0", "-1"])
def test_out_of_range_id_is_422(client, method, path, body, bad):
    r = client.request(method, path.format(id=bad), headers=H, json=body) if body is not None \
        else client.request(method, path.format(id=bad), headers=H)
    assert r.status_code == 422, (r.status_code, r.text[:200])


def test_largest_allowed_id_is_just_not_found(client):
    r = client.get(f"/api/ingest/drafts/{MAX_ID}", headers=H)
    assert r.status_code == 404
