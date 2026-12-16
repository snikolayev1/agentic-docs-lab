"""Checks that every case builds, and that answer keys cite things that exist."""

import build_case
import pytest
from drift_schema import AnswerKey, Citation, citation_problem
from pydantic import ValidationError

CASE_DIRS = sorted(path for path in build_case.CASES_DIR.iterdir() if path.is_dir())
KEY_PATHS = [path / "answer.json" for path in CASE_DIRS if (path / "answer.json").exists()]


# case-001 is built and checked in detail by test_cases.py. This makes sure
# that a case added later has at least a patch that applies.
@pytest.mark.parametrize("case_id", [path.name for path in CASE_DIRS if path.name != "case-001"])
def test_case_builds(tmp_path, case_id):
    build_case.build(case_id, tmp_path / case_id)


@pytest.mark.parametrize("key_path", KEY_PATHS, ids=lambda path: path.parent.name)
def test_every_citation_in_the_key_resolves(tmp_path, key_path):
    key = AnswerKey.model_validate_json(key_path.read_text(encoding="utf-8"))
    bundle = tmp_path / "bundle"
    build_case.build(key_path.parent.name, bundle)

    problems = [
        problem
        for finding in key.required + key.optional
        for citation in finding.locations + finding.evidence
        if (problem := citation_problem(citation, bundle))
    ]
    assert problems == []


def finding(**overrides):
    citation = {"path": "a.md", "start_line": 1, "end_line": 1, "quote": "x"}
    return {"claim": "c", "locations": [citation], "evidence": [citation]} | overrides


@pytest.mark.parametrize(
    ("key", "message"),
    [
        (
            {"classification": "potential_regression", "summary": "s"},
            "needs a question",
        ),
        (
            {"classification": "potential_regression", "summary": "s", "question": "q?",
             "required": [finding(fix="rewrite it")]},
            "must not prescribe docs fixes",
        ),
        (
            {"classification": "no_drift", "summary": "s", "required": [finding()]},
            "cannot list findings",
        ),
        (
            {"classification": "intended_change", "summary": "s", "required": [finding(evidence=[])]},
            "at least 1 item",
        ),
    ],
    ids=["regression-without-question", "regression-with-fix", "no-drift-with-findings",
         "finding-without-evidence"],
)
def test_inconsistent_keys_are_rejected(key, message):
    with pytest.raises(ValidationError, match=message):
        AnswerKey.model_validate(key)


@pytest.mark.parametrize(
    ("path", "start", "end", "quote", "expected"),
    [
        ("page.md", 2, 2, "second", None),
        ("page.md", 1, 3, "second", None),
        ("page.md", 3, 3, "second", "quote not found"),
        ("page.md", 2, 9, "second", "has 3 lines"),
        ("missing.md", 1, 1, "second", "does not exist"),
        ("../secret.md", 1, 1, "second", "outside the bundle"),
    ],
    ids=["exact-line", "within-range", "wrong-line", "past-the-end", "missing-file", "escapes-bundle"],
)
def test_citation_problem(tmp_path, path, start, end, quote, expected):
    bundle = tmp_path / "bundle"
    bundle.mkdir()
    (bundle / "page.md").write_text("first\nsecond\nthird\n", encoding="utf-8")
    (tmp_path / "secret.md").write_text("second\n", encoding="utf-8")

    problem = citation_problem(
        Citation(path=path, start_line=start, end_line=end, quote=quote), bundle
    )

    if expected is None:
        assert problem is None
    else:
        assert expected in problem
