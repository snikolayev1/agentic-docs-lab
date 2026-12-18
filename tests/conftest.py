"""Fixtures shared by all tests. pytest loads this file automatically."""

from pathlib import Path

import httpx2
import pytest
from fastapi.testclient import TestClient

import spending
from skerry import store
from skerry.main import app

PROJECT = Path(__file__).resolve().parents[1]


@pytest.fixture(autouse=True)
def nothing_real_is_spent(monkeypatch):
    """No test reaches the network, reads the project's .env, or touches the project's own spending ledger or lock.

    Tests of paid runs use folders of their own, and stand-ins for the API or a mock transport.
    """
    def no_network(*arguments, **options):
        raise AssertionError("a test tried to reach the network")

    real_folder, real_key = spending.spending_dir, spending._read_key

    def project_refused(root, what):
        if Path(root).resolve() == PROJECT:
            raise AssertionError(f"a test tried to use the project's own {what}")

    def guarded_folder(root):
        project_refused(root, "spending ledger")
        return real_folder(root)

    def guarded_key(root):
        project_refused(root, ".env")
        return real_key(root)

    monkeypatch.setattr(httpx2.HTTPTransport, "handle_request", no_network)
    monkeypatch.setattr(spending, "spending_dir", guarded_folder)
    monkeypatch.setattr(spending, "_read_key", guarded_key)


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
