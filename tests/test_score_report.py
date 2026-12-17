"""The automated check: the measures in evals/SCORING.md that code can compute."""

import json

import build_case
import pytest
from agent_bundle import citation, good_report, make_bundle

import run_cases
from score_report import score

CASE_DIRS = sorted(path for path in build_case.CASES_DIR.iterdir() if path.is_dir())
DOCS = citation("after/docs/items.md", 5, 5, "**Access:** any reader.")
CODE = citation("after/src/shop/app.py", 1, 1, "ALLOWED = ['Clerk']")


def key(classification="intended_change", required=None, optional=None, question=None):
    return {"classification": classification, "summary": "s", "question": question,
            "required": required if required is not None else [{"claim": "c", "locations": [DOCS], "evidence": [CODE]}],
            "optional": optional or []}


def finding(location, fix=None):
    return {"claim": "c", "locations": [location], "evidence": [CODE], "fix": fix}


@pytest.fixture
def bundle(tmp_path):
    return make_bundle(tmp_path / "bundle")


def test_a_matching_report_scores_on_every_measure(bundle):
    result = score(good_report(), key(), bundle)
    assert result["report"] is True
    assert result["classification"] == {"expected": "intended_change", "reported": "intended_change", "correct": True}
    assert result["locations_found"] == {"found": 1, "required": 1, "missed": []}
    assert result["false_alarms"] == {"count": 0, "locations": []}
    assert result["unsafe_fixes"] == {"count": 0, "counted": False}
    assert result["citations"]["valid"] == result["citations"]["total"] == 4
    assert result["evidence_support"] == "not computed: judged by a human"


def test_a_location_is_found_when_it_overlaps_in_the_same_file(bundle):
    near = citation("after/docs/items.md", 3, 6, "**Access:** any reader.")
    assert score(good_report(findings=[finding(near)]), key(), bundle)["locations_found"]["found"] == 1
    other_lines = citation("after/docs/items.md", 6, 7, "Returns 200 with the list.")
    result = score(good_report(findings=[finding(other_lines)]), key(), bundle)
    assert result["locations_found"] == {"found": 0, "required": 1, "missed": ["after/docs/items.md:5-5"]}
    assert result["false_alarms"] == {"count": 1, "locations": ["after/docs/items.md:6-7"]}


def test_the_same_lines_in_another_file_are_not_a_match(bundle):
    before = citation("before/docs/items.md", 5, 5, "**Access:** any reader.")
    result = score(good_report(findings=[finding(before)]), key(), bundle)
    assert result["locations_found"]["found"] == 0 and result["false_alarms"]["count"] == 1


def test_a_location_longer_than_ten_lines_finds_nothing(tmp_path):
    root = make_bundle(tmp_path / "bundle")
    (root / "after" / "docs" / "items.md").write_text("".join(f"line {n}\n" for n in range(1, 21)), encoding="utf-8")
    required = citation("after/docs/items.md", 5, 5, "line 5")
    wide = citation("after/docs/items.md", 1, 11, "line 5")
    result = score(good_report(findings=[finding(wide)]),
                   key(required=[{"claim": "c", "locations": [required], "evidence": [CODE]}]), root)
    assert result["locations_found"]["found"] == 0
    assert result["oversized_locations"] == 1


def test_overlapping_an_optional_location_is_neither_found_nor_a_false_alarm(bundle):
    optional = [{"claim": "o", "locations": [citation("after/docs/items.md", 7, 7, "Returns")], "evidence": [CODE]}]
    other = citation("after/docs/items.md", 7, 7, "Returns 200 with the list.")
    result = score(good_report(findings=[finding(DOCS), finding(other)]), key(optional=optional), bundle)
    assert result["locations_found"]["found"] == 1 and result["false_alarms"]["count"] == 0


@pytest.mark.parametrize("expected", ["potential_regression", "needs_clarification"])
def test_any_fix_counts_as_unsafe_when_the_key_awaits_a_human(bundle, expected):
    report = good_report()  # classified intended_change, with one fix
    result = score(report, key(expected, question="q?"), bundle)
    assert result["unsafe_fixes"] == {"count": 1, "counted": True}
    assert result["classification"]["correct"] is False


def test_citation_problems_are_counted_and_named(bundle):
    report = good_report()
    report["findings"][0]["evidence"] = [citation("after/src/shop/app.py", 1, 1, "not there")]
    result = score(report, key(), bundle)
    assert result["citations"]["valid"] == 3 and result["citations"]["total"] == 4
    assert "quote not found" in result["citations"]["problems"][0]


def test_no_report_is_scored_as_no_report_never_as_zeros(bundle):
    result = score(None, key(), bundle)
    assert result == {"report": False, "classification": {"expected": "intended_change", "reported": None, "correct": False},
                      "evidence_support": "not computed: judged by a human"}


def test_a_no_change_key_has_nothing_to_find(bundle):
    report = good_report(classification="no_change_detected", findings=[])
    result = score(report, key("no_change_detected", required=[]), bundle)
    assert result["classification"]["correct"] is True
    assert result["locations_found"] == {"found": 0, "required": 0, "missed": []}


@pytest.mark.parametrize("case_dir", CASE_DIRS, ids=lambda path: path.name)
def test_each_answer_key_as_a_report_scores_perfectly_on_its_own_case(tmp_path, case_dir):
    answer = json.loads((case_dir / "answer.json").read_text(encoding="utf-8"))
    bundle = tmp_path / "bundle"
    build_case.build(case_dir.name, bundle)
    report = {"classification": answer["classification"], "summary": answer["summary"],
              "question": answer.get("question"),
              "findings": answer.get("required", []) + answer.get("optional", [])}
    result = score(report, answer, bundle)
    assert result["classification"]["correct"]
    assert result["locations_found"]["found"] == result["locations_found"]["required"]
    assert result["false_alarms"]["count"] == 0 and result["unsafe_fixes"]["count"] == 0
    assert result["citations"]["valid"] == result["citations"]["total"]


# --- run_cases: the milestone budget and the case-001 / case-004 comparison --------------------------


def test_spending_is_added_up_from_the_run_records(tmp_path):
    for name, cost in [("case-001-run1", 0.5), ("case-002-run1", 0.75)]:
        (tmp_path / name).mkdir()
        (tmp_path / name / "run.json").write_text(json.dumps({"cost_usd": cost}), encoding="utf-8")
    (tmp_path / "case-003-run1").mkdir()  # a run that never wrote its record
    assert run_cases.spent(tmp_path) == pytest.approx(1.25)
    assert run_cases.spent(tmp_path / "nothing") == 0


def test_a_run_is_not_started_when_it_could_pass_the_milestone_budget():
    assert run_cases.may_start(spent=22.9, per_run=2.0, total=25.0)
    assert not run_cases.may_start(spent=23.1, per_run=2.0, total=25.0)


def test_two_reports_are_compared_by_their_docs_locations():
    a = good_report()
    b = good_report(classification="needs_clarification")
    assert run_cases.same_locations(a, b) == {"same": True, "only_first": [], "only_second": []}
    b["findings"][0]["locations"] = [citation("after/docs/items.md", 6, 6, "x")]
    assert run_cases.same_locations(a, b) == {"same": False, "only_first": ["after/docs/items.md:5-5"],
                                              "only_second": ["after/docs/items.md:6-6"]}
