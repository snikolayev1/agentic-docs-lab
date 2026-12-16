from typing import Any

from fastapi import Depends, FastAPI, HTTPException

from skerry import store
from skerry.auth import Role, authenticate, require_roles
from skerry.models import (
    Asset,
    Error,
    Finding,
    FindingStatus,
    Health,
    Severity,
    StatusUpdate,
)

# FastAPI generates the OpenAPI document from this object, the route
# decorators below and the Pydantic models. There is no hand-written spec.
app = FastAPI(
    title="Skerry Findings API",
    version="0.1.0",
    description=(
        "A fictional cloud security API with synthetic data and simulated "
        "authentication. Built for local use only."
    ),
)

# Error responses are not inferred from the code. We declare them per route
# so that they appear in the OpenAPI document.
Responses = dict[int | str, dict[str, Any]]
UNAUTHORIZED: Responses = {401: {"model": Error, "description": "Missing or invalid bearer token"}}
FORBIDDEN: Responses = {403: {"model": Error, "description": "The caller's role is not allowed"}}
NOT_FOUND: Responses = {404: {"model": Error, "description": "No resource with this ID"}}


@app.get("/health", response_model=Health, summary="Check that the service is running")
def get_health() -> Health:
    return Health(status="ok")


@app.get(
    "/v1/assets",
    summary="List assets",
    dependencies=[Depends(authenticate)],
    responses=UNAUTHORIZED,
)
def list_assets() -> list[Asset]:
    return list(store.assets.values())


@app.get(
    "/v1/assets/{asset_id}",
    summary="Get an asset",
    dependencies=[Depends(authenticate)],
    responses=UNAUTHORIZED | NOT_FOUND,
)
def get_asset(asset_id: str) -> Asset:
    if asset_id not in store.assets:
        raise HTTPException(status_code=404, detail="Asset not found")
    return store.assets[asset_id]


@app.get(
    "/v1/findings",
    summary="List findings",
    dependencies=[Depends(authenticate)],
    responses=UNAUTHORIZED,
)
def list_findings(
    severity: Severity | None = None,
    status: FindingStatus | None = None,
    asset_id: str | None = None,
) -> list[Finding]:
    return store.list_findings(severity, status, asset_id)


@app.get(
    "/v1/findings/{finding_id}",
    summary="Get a finding",
    dependencies=[Depends(authenticate)],
    responses=UNAUTHORIZED | NOT_FOUND,
)
def get_finding(finding_id: str) -> Finding:
    if finding_id not in store.findings:
        raise HTTPException(status_code=404, detail="Finding not found")
    return store.findings[finding_id]


@app.patch(
    "/v1/findings/{finding_id}",
    summary="Update the remediation status of a finding",
    dependencies=[Depends(require_roles(Role.SECURITY_ADMIN))],
    responses=UNAUTHORIZED | FORBIDDEN | NOT_FOUND,
)
def update_finding(finding_id: str, update: StatusUpdate) -> Finding:
    if finding_id not in store.findings:
        raise HTTPException(status_code=404, detail="Finding not found")
    finding = store.findings[finding_id]
    finding.status = update.status
    return finding
