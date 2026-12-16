"""What the endpoints return once the caller is allowed in."""

import pytest

VIEWER = {"Authorization": "Bearer lab-viewer-token"}
ADMIN = {"Authorization": "Bearer lab-admin-token"}


def test_list_assets_returns_all_seed_assets(client):
    response = client.get("/v1/assets", headers=VIEWER)
    assert len(response.json()) == 10


@pytest.mark.parametrize(
    ("query", "expected_ids"),
    [
        ({"severity": "critical"}, {"fnd-001", "fnd-009", "fnd-015", "fnd-019"}),
        ({"status": "suppressed"}, {"fnd-004", "fnd-014"}),
        ({"asset_id": "ast-008"}, {"fnd-015", "fnd-016"}),
        ({"severity": "critical", "status": "open"}, {"fnd-001", "fnd-009"}),
        ({"asset_id": "ast-999"}, set()),
    ],
    ids=["severity", "status", "asset", "combined", "no-match"],
)
def test_findings_filters(client, query, expected_ids):
    response = client.get("/v1/findings", params=query, headers=VIEWER)
    assert response.status_code == 200
    assert {finding["id"] for finding in response.json()} == expected_ids


def test_invalid_filter_value_is_rejected(client):
    response = client.get("/v1/findings", params={"severity": "catastrophic"}, headers=VIEWER)
    assert response.status_code == 422


@pytest.mark.parametrize(
    ("path", "detail"),
    [
        ("/v1/assets/ast-999", "Asset not found"),
        ("/v1/findings/fnd-999", "Finding not found"),
    ],
)
def test_unknown_id_returns_404(client, path, detail):
    response = client.get(path, headers=VIEWER)
    assert response.status_code == 404
    assert response.json() == {"detail": detail}


def test_status_update_is_persisted(client):
    response = client.patch("/v1/findings/fnd-001", json={"status": "resolved"}, headers=ADMIN)
    assert response.json()["status"] == "resolved"

    # Read it back: a 200 alone would not prove that anything was stored.
    reread = client.get("/v1/findings/fnd-001", headers=VIEWER)
    assert reread.json()["status"] == "resolved"


def test_forbidden_update_changes_nothing(client):
    response = client.patch("/v1/findings/fnd-001", json={"status": "resolved"}, headers=VIEWER)
    assert response.status_code == 403

    reread = client.get("/v1/findings/fnd-001", headers=VIEWER)
    assert reread.json()["status"] == "open"


@pytest.mark.parametrize(
    "body",
    [
        {"status": "deleted"},
        {"severity": "low"},
        {"status": "resolved", "severity": "low"},
        {},
    ],
    ids=["invalid-status", "wrong-field", "extra-field", "empty"],
)
def test_invalid_update_is_rejected_and_changes_nothing(client, body):
    before = client.get("/v1/findings/fnd-001", headers=VIEWER).json()

    response = client.patch("/v1/findings/fnd-001", json=body, headers=ADMIN)
    assert response.status_code == 422

    after = client.get("/v1/findings/fnd-001", headers=VIEWER).json()
    assert after == before


def test_admin_update_of_unknown_finding_returns_404(client):
    response = client.patch("/v1/findings/fnd-999", json={"status": "resolved"}, headers=ADMIN)
    assert response.status_code == 404
