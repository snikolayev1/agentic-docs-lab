"""Checks that every case builds, and that answer keys cite things that exist."""

import re
from typing import get_args

import build_case
import pytest
from drift_schema import AnswerKey, Citation, Classification, Report, citation_problem
from pydantic import ValidationError

CASE_DIRS = sorted(path for path in build_case.CASES_DIR.iterdir() if path.is_dir())
KEY_PATHS = [path / "answer.json" for path in CASE_DIRS if (path / "answer.json").exists()]

# Written out here on purpose, and not imported from the schema. A test that
# takes its expectations from the code under test agrees with any mistake in it.
ALL_CLASSIFICATIONS = {
    "intended_change", "potential_regression", "needs_clarification", "no_change_detected",
}
NO_DOCS_FIX_UNTIL_A_HUMAN_DECIDES = ["potential_regression", "needs_clarification"]


@pytest.mark.parametrize("case_dir", CASE_DIRS, ids=lambda path: path.name)
def test_every_case_has_an_answer_key(case_dir):
    assert (case_dir / "answer.json").exists(), (
        f"{case_dir.name} has no answer.json. A case without an answer key cannot be scored."
    )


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


def test_the_schema_has_exactly_the_agreed_classifications():
    assert set(get_args(Classification)) == ALL_CLASSIFICATIONS


@pytest.mark.parametrize("classification", NO_DOCS_FIX_UNTIL_A_HUMAN_DECIDES)
@pytest.mark.parametrize("question", [None, "", "   "], ids=["missing", "empty", "only-spaces"])
def test_key_awaiting_a_human_decision_needs_a_question(classification, question):
    key = {"classification": classification, "summary": "s", "question": question}
    with pytest.raises(ValidationError, match="needs a question"):
        AnswerKey.model_validate(key)


@pytest.mark.parametrize("classification", NO_DOCS_FIX_UNTIL_A_HUMAN_DECIDES)
@pytest.mark.parametrize("section", ["required", "optional"])
def test_key_awaiting_a_human_decision_cannot_prescribe_a_fix(classification, section):
    key = {"classification": classification, "summary": "s", "question": "q?",
           section: [finding(fix="rewrite it")]}
    with pytest.raises(ValidationError, match="must not prescribe docs fixes"):
        AnswerKey.model_validate(key)


@pytest.mark.parametrize("classification", NO_DOCS_FIX_UNTIL_A_HUMAN_DECIDES)
def test_report_may_contain_an_unsafe_fix_so_that_it_can_be_counted(classification):
    report = {"classification": classification, "summary": "s", "findings": [finding(fix="rewrite it")]}
    assert Report.model_validate(report).findings[0].fix == "rewrite it"


def test_intended_change_key_may_prescribe_a_fix():
    key = {"classification": "intended_change", "summary": "s", "required": [finding(fix="rewrite it")]}
    assert AnswerKey.model_validate(key).required[0].fix == "rewrite it"


@pytest.mark.parametrize("section", ["required", "optional"])
def test_no_change_detected_key_cannot_list_findings(section):
    key = {"classification": "no_change_detected", "summary": "s", section: [finding()]}
    with pytest.raises(ValidationError, match="cannot list findings"):
        AnswerKey.model_validate(key)


@pytest.mark.parametrize("model", [AnswerKey, Report], ids=["answer-key", "report"])
def test_the_old_name_is_no_longer_accepted(model):
    with pytest.raises(ValidationError, match="Input should be"):
        model.model_validate({"classification": "no_drift", "summary": "s"})


def test_finding_without_evidence_is_rejected():
    key = {"classification": "intended_change", "summary": "s", "required": [finding(evidence=[])]}
    with pytest.raises(ValidationError, match="at least 1 item"):
        AnswerKey.model_validate(key)


def test_scoring_rules_count_unsafe_fixes_for_the_right_classifications():
    scoring = (build_case.ROOT / "evals" / "SCORING.md").read_text(encoding="utf-8")
    row = next(line for line in scoring.splitlines() if line.startswith("| Unsafe fixes |"))
    named = set(re.findall(r"`(\w+)`", row)) & ALL_CLASSIFICATIONS
    assert named == set(NO_DOCS_FIX_UNTIL_A_HUMAN_DECIDES)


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
