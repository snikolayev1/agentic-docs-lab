"""Request and response shapes. These also become the OpenAPI schemas."""

from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, ConfigDict


class Health(BaseModel):
    # Literal puts the only allowed value into the schema, so the contract
    # says "always the string ok" and not just "some string".
    status: Literal["ok"]


class Severity(StrEnum):
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    CRITICAL = "critical"


class FindingStatus(StrEnum):
    OPEN = "open"
    IN_PROGRESS = "in_progress"
    RESOLVED = "resolved"
    SUPPRESSED = "suppressed"


class Asset(BaseModel):
    id: str
    name: str
    type: str
    region: str


class Finding(BaseModel):
    id: str
    asset_id: str
    title: str
    severity: Severity
    status: FindingStatus


class StatusUpdate(BaseModel):
    # Reject unknown fields, so a client that tries to change "severity" gets
    # a 422 and not a 200 that silently ignored the field.
    model_config = ConfigDict(extra="forbid")

    status: FindingStatus


class Error(BaseModel):
    detail: str
