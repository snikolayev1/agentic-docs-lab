"""Fixtures shared by all tests. pytest loads this file automatically."""

import pytest
from fastapi.testclient import TestClient

from skerry import store
from skerry.main import app


@pytest.fixture(autouse=True)
def fresh_findings(monkeypatch):
    """Give every test its own copy of the findings.

    The store is a module-level dict, so without this a PATCH in one test
    would be visible to the next, and results would depend on test order.
    """
    copies = {id_: finding.model_copy() for id_, finding in store.findings.items()}
    monkeypatch.setattr(store, "findings", copies)


@pytest.fixture
def client():
    # Calls the app in-process. No server, no port.
    return TestClient(app)
