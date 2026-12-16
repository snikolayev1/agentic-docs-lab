from typing import Literal

from fastapi import FastAPI
from pydantic import BaseModel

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


class Health(BaseModel):
    # Literal puts the only allowed value into the schema, so the contract
    # says "always the string ok" and not just "some string".
    status: Literal["ok"]


@app.get("/health", response_model=Health, summary="Check that the service is running")
def get_health() -> Health:
    return Health(status="ok")
