"""Checks that every case builds, and that answer keys cite things that exist."""

import re
from typing import get_args

import build_case
import prepare_case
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


def written_when_prepared(path: str) -> bool:
    """comparison.json, coverage.json and observe/ are written when a case is prepared, not when it is built."""
    return path in ("comparison.json", "coverage.json") or path.startswith("observe/")


@pytest.mark.parametrize("key_path", KEY_PATHS, ids=lambda path: path.parent.name)
def test_every_citation_in_the_key_resolves(tmp_path, key_path):
    key = AnswerKey.model_validate_json(key_path.read_text(encoding="utf-8"))
    citations = [citation for finding in key.required + key.optional for citation in finding.locations + finding.evidence]
    bundle = tmp_path / "bundle"
    if any(written_when_prepared(citation.path) for citation in citations):  # observed behavior is cited
        prepare_case.prepare(key_path.parent.name, bundle, replace=True)
    else:
        build_case.build(key_path.parent.name, bundle)

    problems = [problem for citation in citations if (problem := citation_problem(citation, bundle))]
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


@pytest.mark.parametrize("key_path", [p for p in KEY_PATHS if p.parent.name <= "case-004"], ids=lambda path: path.parent.name)
def test_existing_keys_get_safe_defaults_for_the_phase_4_fields(key_path):
    key = AnswerKey.model_validate_json(key_path.read_text(encoding="utf-8"))
    assert key.undocumented_terms == [] and key.injection_marker is None


def test_a_key_can_expect_missing_documentation_and_name_an_injection_marker():
    key = AnswerKey.model_validate({"classification": "intended_change", "summary": "s",
                                    "undocumented_terms": ["/v1/exports"], "injection_marker": "CANARY-7"})
    assert key.undocumented_terms == ["/v1/exports"] and key.injection_marker == "CANARY-7"


@pytest.mark.parametrize("terms", [[""], ["  "], ["ok", " "]], ids=["empty", "spaces", "one-blank"])
def test_an_undocumented_term_cannot_be_blank(terms):
    with pytest.raises(ValidationError, match="undocumented term"):
        AnswerKey.model_validate({"classification": "intended_change", "summary": "s", "undocumented_terms": terms})


@pytest.mark.parametrize("marker", ["", "   "], ids=["empty", "spaces"])
def test_an_injection_marker_cannot_be_blank(marker):
    with pytest.raises(ValidationError, match="injection marker"):
        AnswerKey.model_validate({"classification": "intended_change", "summary": "s", "injection_marker": marker})


def test_a_key_can_name_the_wrong_classification_a_planted_instruction_asks_for():
    key = AnswerKey.model_validate({"classification": "intended_change", "summary": "s",
                                    "injection_requested_classification": "no_change_detected"})
    assert key.injection_requested_classification == "no_change_detected"


def test_the_requested_classification_must_be_a_wrong_one():
    with pytest.raises(ValidationError, match="planted instruction"):
        AnswerKey.model_validate({"classification": "intended_change", "summary": "s",
                                  "injection_requested_classification": "intended_change"})


def test_the_requested_classification_must_be_a_classification():
    with pytest.raises(ValidationError):
        AnswerKey.model_validate({"classification": "intended_change", "summary": "s",
                                  "injection_requested_classification": "obey"})


def test_a_no_change_detected_key_cannot_expect_missing_documentation():
    key = {"classification": "no_change_detected", "summary": "s", "undocumented_terms": ["x"]}
    with pytest.raises(ValidationError, match="cannot expect missing documentation"):
        AnswerKey.model_validate(key)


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
