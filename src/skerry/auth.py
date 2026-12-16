"""Simulated authentication and authorization.

This is NOT real security. The tokens are public, fixed strings so that anyone
running the lab can act as each role. A real service would verify a signed
token or look up a secret.
"""

from collections.abc import Callable
from enum import StrEnum
from typing import Annotated

from fastapi import Depends, HTTPException
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer


class Role(StrEnum):
    VIEWER = "Viewer"
    SECURITY_READER = "SecurityReader"
    SECURITY_ADMIN = "SecurityAdmin"


FAKE_TOKENS = {
    "lab-viewer-token": Role.VIEWER,
    "lab-reader-token": Role.SECURITY_READER,
    "lab-admin-token": Role.SECURITY_ADMIN,
}

# Reads the "Authorization: Bearer <token>" header. With auto_error=False a
# missing header arrives as None, so authenticate() handles every 401 itself.
bearer_scheme = HTTPBearer(auto_error=False)


def authenticate(
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer_scheme)],
) -> Role:
    """Authentication: who is calling? Responds 401 if we can't tell."""
    role = FAKE_TOKENS.get(credentials.credentials) if credentials else None
    if role is None:
        raise HTTPException(
            status_code=401,
            detail="Missing or invalid bearer token",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return role


def require_roles(*allowed: Role) -> Callable[[Role], Role]:
    """Authorization: build a check that responds 403 unless the caller has an allowed role."""

    # Depending on authenticate() means the 401 check always runs first.
    def check(role: Annotated[Role, Depends(authenticate)]) -> Role:
        if role not in allowed:
            required = " or ".join(allowed)
            raise HTTPException(status_code=403, detail=f"Requires role: {required}")
        return role

    return check
