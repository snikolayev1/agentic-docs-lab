"""Checks on the committed OpenAPI document."""

import difflib
import json

import pytest
from export_openapi import SPEC_PATH, render
from openapi_spec_validator import validate


def test_committed_spec_is_valid_openapi():
    validate(json.loads(SPEC_PATH.read_text(encoding="utf-8")))


def test_committed_spec_matches_the_app():
    committed = SPEC_PATH.read_text(encoding="utf-8")
    current = render()
    if committed == current:
        return

    diff = "".join(
        difflib.unified_diff(
            committed.splitlines(keepends=True),
            current.splitlines(keepends=True),
            fromfile="openapi/openapi.json (the file)",
            tofile="generated from the code",
        )
    )
    pytest.fail(
        "openapi/openapi.json is out of date. To update it, run:\n"
        "  .\\.venv\\Scripts\\python.exe scripts\\export_openapi.py\n\n" + diff,
        pytrace=False,
    )
