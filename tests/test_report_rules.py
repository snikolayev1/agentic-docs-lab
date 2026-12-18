"""The rules a report must meet before the agent's run accepts it, and the report's new fields."""

import copy
import json
from pathlib import Path

import pytest
from agent_bundle import citation, good_report, make_bundle, write
from pydantic import ValidationError

from bundle_tools import Bundle
from drift_schema import Citation, Finding, Report, citation_problem
from report_rules import check_report


@pytest.fixture
def bundle(tmp_path):
    return Bundle(make_bundle(tmp_path / "bundle"))


def comparison_of(bundle):
    return json.loads(bundle.text("comparison.json"))


def problems(bundle, report, comparison=None):
    accepted, found = check_report(report, bundle, comparison or comparison_of(bundle))
    assert (accepted is None) == bool(found)
    return found


def one_problem(bundle, report, fragment, comparison=None):
    found = problems(bundle, report, comparison)
    assert any(fragment in problem for problem in found), found


def with_finding(**changes):
    report = good_report()
    report["findings"][0].update(changes)
    return report


PR_QUOTE = citation("pr.md", 3, 3, "Reading items now requires the Clerk role.")
PRODUCT_QUOTE = citation("observe/after/run-planned.jsonl", 3, 3, '"status": 403')
DOCS_QUOTE = citation("after/docs/items.md", 5, 5, "**Access:** any reader.")


def awaiting(classification, **changes):
    report = good_report(classification=classification, question="Was this meant?",
                         classification_evidence=[PR_QUOTE, PRODUCT_QUOTE])
    report["findings"][0]["fix"] = None
    report.update(changes)
    return report


# --- The schema -------------------------------------------------------------------


def test_new_fields_have_safe_defaults_so_existing_keys_stay_valid():
    finding = Finding(claim="c", locations=[DOCS_QUOTE], evidence=[DOCS_QUOTE])
    assert finding.certainty == "confirmed" and finding.unverified is None
    report = Report(classification="no_change_detected", summary="s")
    assert report.classification_evidence == [] and report.not_examined == [] and report.undocumented == []


def test_certainty_has_two_values_only():
    with pytest.raises(ValidationError):
        Finding(claim="c", locations=[DOCS_QUOTE], evidence=[DOCS_QUOTE], certainty="likely")


# --- Accepted ---------------------------------------------------------------------


def test_a_report_that_meets_every_rule_is_accepted(bundle):
    accepted, found = check_report(good_report(), bundle, comparison_of(bundle))
    assert found == []
    assert accepted.classification == "intended_change"


def test_a_hypothesis_that_names_what_is_unverified_is_accepted(bundle):
    report = with_finding(certainty="hypothesis", unverified="Whether clerks were meant to keep access.", fix=None)
    assert problems(bundle, report) == []


def test_missing_documentation_is_stated_in_words_without_a_location(bundle):
    report = good_report(undocumented=["No page says which role may delete an item."])
    assert problems(bundle, report) == []


# --- Shape --------------------------------------------------------------------------


def test_a_report_that_does_not_match_the_schema_is_refused(bundle):
    report = good_report()
    del report["classification"]
    one_problem(bundle, report, "classification")
    one_problem(bundle, good_report(extra="x"), "extra")
    one_problem(bundle, with_finding(certainty="likely"), "certainty")


# --- Citations ------------------------------------------------------------------------


def test_every_citation_must_resolve(bundle):
    wrong_quote = with_finding(evidence=[citation("after/src/shop/app.py", 1, 1, "ALLOWED = ['Admin']")])
    one_problem(bundle, wrong_quote, "findings[0].evidence[0]: quote not found")
    outside = good_report(classification_evidence=[PR_QUOTE, citation("../secret.md", 1, 1, "x")])
    one_problem(bundle, outside, "classification_evidence[1]")
    missing = with_finding(locations=[citation("after/docs/none.md", 1, 1, "x")])
    one_problem(bundle, missing, "findings[0].locations[0]")


BINARY = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\xff\xfe\x80"


@pytest.fixture
def with_binary(tmp_path):
    root = make_bundle(tmp_path / "bundle")
    (root / "after" / "docs" / "diagram.png").write_bytes(BINARY)
    return Bundle(root)


def test_a_binary_file_can_be_in_the_bundle(with_binary):
    assert "after/docs/diagram.png" in with_binary.files


def test_a_citation_of_a_binary_file_is_refused_not_a_crash(with_binary):
    report = with_finding(evidence=[citation("after/docs/diagram.png", 1, 1, "PNG"), PRODUCT_QUOTE])
    accepted, found = check_report(report, with_binary, comparison_of(with_binary))
    assert accepted is None
    assert found == ["findings[0].evidence[0]: after/docs/diagram.png cannot be read as UTF-8 text"]


def test_citation_problem_explains_a_binary_file_and_still_resolves_text(with_binary):
    cited = Citation(path="after/docs/diagram.png", start_line=1, end_line=1, quote="PNG")
    assert citation_problem(cited, with_binary.root) == "after/docs/diagram.png cannot be read as UTF-8 text"
    text = Citation(path="after/docs/items.md", start_line=5, end_line=5, quote="**Access:** any reader.")
    assert citation_problem(text, with_binary.root) is None


def test_a_file_that_cannot_be_opened_is_a_problem_not_a_crash(with_binary, monkeypatch):
    def denied(self, *args, **kwargs):
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(Path, "read_text", denied)
    cited = Citation(path="after/docs/items.md", start_line=5, end_line=5, quote="**Access:** any reader.")
    assert citation_problem(cited, with_binary.root) == "after/docs/items.md cannot be read: Permission denied"


def test_valid_text_citations_still_pass_beside_a_binary_file(with_binary):
    accepted, found = check_report(good_report(), with_binary, comparison_of(with_binary))
    assert found == [] and accepted is not None


def test_a_location_must_quote_the_docs_after_the_change(bundle):
    for path, quote in [("before/docs/items.md", "**Access:** any reader."),
                        ("after/src/shop/app.py", "ALLOWED = ['Clerk']")]:
        report = with_finding(locations=[citation(path, 1, 5, quote)])
        one_problem(bundle, report, "a location must quote a line in after/docs")


def test_a_location_spans_at_most_ten_lines(tmp_path):
    root = make_bundle(tmp_path / "bundle")
    (root / "after" / "docs" / "long.md").write_text("".join(f"line {n}\n" for n in range(1, 30)), encoding="utf-8")
    long_bundle = Bundle(root)
    report = with_finding(locations=[citation("after/docs/long.md", 1, 11, "line 5")])
    one_problem(long_bundle, report, "at most 10 lines")
    report = with_finding(locations=[citation("after/docs/long.md", 1, 10, "line 5")])
    assert problems(long_bundle, report) == []


# --- Classification evidence -------------------------------------------------------------


def test_classification_evidence_is_never_empty(bundle):
    one_problem(bundle, good_report(classification_evidence=[]), "classification_evidence is empty")


def test_an_intended_change_quotes_the_pr(bundle):
    one_problem(bundle, good_report(classification_evidence=[PRODUCT_QUOTE]), "must quote pr.md")


def test_a_potential_regression_quotes_both_the_pr_and_product_evidence(bundle):
    assert problems(bundle, awaiting("potential_regression")) == []
    one_problem(bundle, awaiting("potential_regression", classification_evidence=[PRODUCT_QUOTE]), "must quote pr.md")
    one_problem(bundle, awaiting("potential_regression", classification_evidence=[PR_QUOTE]),
                "must also quote product evidence")
    one_problem(bundle, awaiting("potential_regression", classification_evidence=[PR_QUOTE, DOCS_QUOTE]),
                "must also quote product evidence")


@pytest.mark.parametrize("classification", ["potential_regression", "needs_clarification"])
def test_a_case_awaiting_a_human_has_a_question_and_no_fix(bundle, classification):
    assert problems(bundle, awaiting(classification)) == []
    one_problem(bundle, awaiting(classification, question=" "), "needs a question")
    report = awaiting(classification)
    report["findings"][0]["fix"] = "Say clerks only."
    one_problem(bundle, report, f"no fix may be proposed for {classification}")


# --- no_change_detected ---------------------------------------------------------------------


def clean(comparison):
    comparison["behavior"] = {**comparison["behavior"], "result": "no_differences_found", "groups": []}
    comparison["specification"]["before_vs_after"].update(result="no_differences_found", differences=[])
    return comparison


def no_change(**changes):
    report = good_report(classification="no_change_detected", findings=[],
                         classification_evidence=[citation("pr.md", 1, 1, "# Limit item reads")])
    report.update(changes)
    return report


# coverage.json as scripts/changed_coverage.py writes it: complete, and every changed line ran.
COMPLETE = {
    "type": "changed_line_coverage", "format": 1, "status": "complete", "reasons": [], "result": "all_reached",
    "source_dir": "src", "totals": {"changed": 1, "reached": 1, "unreached": 0},
    "files": [{"path": "after/src/shop/app.py", "version": "after", "changed": [1], "reached": [1], "unreached": []}],
    "not_measured": [], "limitations": ["A line that ran is not proof that its behavior was observed."],
}
MISSING = object()


def covered(bundle, coverage=COMPLETE) -> Bundle:
    """The bundle again, with this coverage.json, or none for MISSING. Text is written as it is."""
    if coverage is not MISSING:
        write(bundle.root / "coverage.json", coverage if isinstance(coverage, str) else json.dumps(coverage, indent=2))
    return Bundle(bundle.root)


COVERAGE_STATES = {
    "missing": (MISSING, "coverage.json is missing"),
    "not json": ("{not json\n", "could not be read"),
    "not a coverage record": (json.dumps(["a list"]), "not a changed-line coverage record"),
    "incomplete": (COMPLETE | {"status": "incomplete", "reasons": ["observe/after/lines.json is missing"]},
                   "observe/after/lines.json is missing"),
    "a changed line did not run": (
        COMPLETE | {"result": "some_unreached", "totals": {"changed": 1, "reached": 0, "unreached": 1},
                    "files": [{**COMPLETE["files"][0], "reached": [], "unreached": [1]}]},
        "after/src/shop/app.py did not run"),
    "not known which lines ran": (
        COMPLETE | {"files": [{**COMPLETE["files"][0], "reached": None, "unreached": None}]},
        "not recorded which changed lines ran"),
}


def test_complete_coverage_with_every_changed_line_run_permits_no_change(bundle):
    assert problems(covered(bundle), no_change(), clean(comparison_of(bundle))) == []


@pytest.mark.parametrize("coverage, fragment", COVERAGE_STATES.values(), ids=COVERAGE_STATES.keys())
def test_no_change_is_refused_unless_coverage_shows_every_changed_line_ran(bundle, coverage, fragment):
    found = problems(covered(bundle, coverage), no_change(), clean(comparison_of(bundle)))
    assert len(found) == 1, found
    assert found[0].startswith("no_change_detected") and fragment in found[0]


@pytest.mark.parametrize("coverage, _", COVERAGE_STATES.values(), ids=COVERAGE_STATES.keys())
def test_coverage_does_not_restrict_the_other_classifications(bundle, coverage, _):
    reached = covered(bundle, coverage)
    assert problems(reached, good_report()) == []  # intended_change
    for classification in ("needs_clarification", "potential_regression"):
        assert problems(reached, awaiting(classification)) == []


def test_a_refused_no_change_is_reported_not_rewritten(bundle):
    report = no_change()
    before = copy.deepcopy(report)
    accepted, found = check_report(report, covered(bundle, MISSING), clean(comparison_of(bundle)))
    assert accepted is None and found
    assert report == before


def test_no_change_is_accepted_only_when_everything_was_compared_and_nothing_differed(bundle):
    bundle = covered(bundle)
    assert problems(bundle, no_change(), clean(comparison_of(bundle))) == []
    one_problem(bundle, no_change(), "behavior result is differences_found")
    spec_only = clean(comparison_of(bundle))
    spec_only["specification"]["before_vs_after"]["result"] = "differences_found"
    one_problem(bundle, no_change(), "specification result is differences_found", spec_only)
    not_compared = clean(comparison_of(bundle))
    not_compared["behavior"] = {"result": "not_compared", "reason": "incomplete"}
    one_problem(bundle, no_change(), "behavior result is not_compared", not_compared)
    committed = clean(comparison_of(bundle))
    committed["specification"]["committed"]["after"]["result"] = "differences_found"
    one_problem(bundle, no_change(), "committed document", committed)


def test_no_change_lists_no_findings_and_says_what_was_not_examined(bundle):
    bundle = covered(bundle)
    comparison = clean(comparison_of(bundle))
    one_problem(bundle, no_change(findings=good_report()["findings"]), "may not list findings", comparison)
    one_problem(bundle, no_change(not_examined=[]), "at least one not_examined", comparison)


# --- Findings -----------------------------------------------------------------------------------


def test_a_confirmed_finding_needs_evidence_from_the_product(bundle):
    one_problem(bundle, with_finding(evidence=[DOCS_QUOTE]), "needs evidence from outside the docs and the PR")
    one_problem(bundle, with_finding(evidence=[PR_QUOTE]), "needs evidence from outside the docs and the PR")
    assert problems(bundle, with_finding(evidence=[citation("change.diff", 6, 6, "+ALLOWED = ['Clerk']")])) == []


def test_a_hypothesis_says_what_is_unverified_and_proposes_no_fix(bundle):
    one_problem(bundle, with_finding(certainty="hypothesis", unverified=None, fix=None), "must say what is unverified")
    one_problem(bundle, with_finding(certainty="hypothesis", unverified=" ", fix=None), "must say what is unverified")
    one_problem(bundle, with_finding(certainty="hypothesis", unverified="u", fix="x"), "may not propose a fix")
