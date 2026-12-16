"""Who may call what: authentication (401) and authorization (403)."""

import pytest

TOKENS = {
    "anonymous": None,
    "unknown": "not-a-real-token",
    "viewer": "lab-viewer-token",
    "reader": "lab-reader-token",
    "admin": "lab-admin-token",
}


def call(client, caller, method, path, **kwargs):
    token = TOKENS[caller]
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    return client.request(method, path, headers=headers, **kwargs)


# The access policy of the whole API, one row per endpoint.
#
#   method   path                    body                    anonymous unknown viewer reader admin
POLICY = [
    ("GET",   "/health",              None,                   (200,     200,    200,   200,   200)),
    ("GET",   "/v1/assets",           None,                   (401,     401,    200,   200,   200)),
    ("GET",   "/v1/assets/ast-001",   None,                   (401,     401,    200,   200,   200)),
    ("GET",   "/v1/findings",         None,                   (401,     401,    200,   200,   200)),
    ("GET",   "/v1/findings/fnd-001", None,                   (401,     401,    200,   200,   200)),
    ("PATCH", "/v1/findings/fnd-001", {"status": "resolved"}, (401,     401,    403,   403,   200)),
]

# Expand the table into one test case per cell, so a failure names the exact
# caller and endpoint.
CASES = [
    pytest.param(caller, method, path, body, expected, id=f"{caller}-{method}-{path}")
    for method, path, body, row in POLICY
    for caller, expected in zip(TOKENS, row, strict=True)
]


@pytest.mark.parametrize(("caller", "method", "path", "body", "expected"), CASES)
def test_access_policy(client, caller, method, path, body, expected):
    response = call(client, caller, method, path, json=body)
    assert response.status_code == expected


def test_401_tells_the_client_which_scheme_to_use(client):
    response = call(client, "anonymous", "GET", "/v1/findings")
    assert response.headers["WWW-Authenticate"] == "Bearer"


def test_403_names_the_required_role(client):
    response = call(client, "viewer", "PATCH", "/v1/findings/fnd-001", json={"status": "resolved"})
    assert response.json() == {"detail": "Requires role: SecurityAdmin"}


@pytest.mark.parametrize("caller", ["viewer", "reader"])
def test_authorization_is_checked_before_the_finding_is_looked_up(client, caller):
    # A caller who may not write gets the same answer for a real and a made-up ID.
    body = {"status": "resolved"}
    real = call(client, caller, "PATCH", "/v1/findings/fnd-001", json=body)
    made_up = call(client, caller, "PATCH", "/v1/findings/fnd-999", json=body)
    assert real.status_code == made_up.status_code == 403
    assert real.json() == made_up.json()


# Current behavior that you would not predict from reading our code: when a
# request says its body is JSON, FastAPI parses that body before it runs any
# dependency. An anonymous caller with broken JSON therefore gets a 422 and
# never reaches authenticate(). Without the header, nothing is parsed first.
@pytest.mark.parametrize(
    ("headers", "expected"),
    [
        ({"Content-Type": "application/json"}, 422),
        ({}, 401),
    ],
    ids=["declared-as-json", "no-content-type"],
)
def test_malformed_body_from_anonymous_caller(client, headers, expected):
    response = client.patch("/v1/findings/fnd-001", content="{not json", headers=headers)
    assert response.status_code == expected
