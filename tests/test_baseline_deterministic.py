"""The deterministic baseline (scripts/baseline_deterministic.py): fixed rules, no model.

Every test builds the hand-made shop bundle of agent_bundle.py, or a variant of
it with another PR text, comparison, docs page or coverage record. Its product
is not Skerry, so no rule can lean on Skerry facts. Every report the baseline
writes must also pass the agent's report rules.
"""

import json
from pathlib import Path

import pytest
from agent_bundle import DOC, PR, make_bundle, write

import baseline_deterministic as baseline
from bundle_tools import Bundle
from report_rules import check_report

COMPLETE_COVERAGE = {
    "type": "changed_line_coverage", "format": 1, "status": "complete", "reasons": [], "result": "all_reached",
    "source_dir": "src", "totals": {"changed": 2, "reached": 2, "unreached": 0},
    "files": [{"path": "src/shop/app.py", "changed": [1], "reached": [1], "unreached": []}],
    "not_measured": [], "limitations": [],
}
GAP_COVERAGE = {
    **COMPLETE_COVERAGE, "result": "some_unreached", "totals": {"changed": 2, "reached": 1, "unreached": 1},
    "files": [{"path": "src/shop/app.py", "changed": [1, 4], "reached": [1], "unreached": [4]}],
}
DOCS = "after/docs/items.md"


def shop(tmp_path, *, pr=None, doc=None, edit=None, coverage=COMPLETE_COVERAGE, extra=None, name="bundle") -> Path:
    root = make_bundle(tmp_path / name, edit_comparison=edit)
    if pr is not None:
        write(root / "pr.md", pr)
    if doc is not None:
        write(root / DOCS, doc)
    if coverage is not None:
        write(root / "coverage.json", json.dumps(coverage, indent=2, sort_keys=True) + "\n")
    for path, text in (extra or {}).items():
        write(root / path, text)
    return root


def run(bundle: Path, output: Path | None = None) -> tuple[dict, dict | None]:
    output = output or bundle.parent / (bundle.name + "-out")
    baseline.run(bundle, output)
    record = json.loads((output / "run.json").read_text(encoding="utf-8"))
    report_file = output / "report.json"
    report = json.loads(report_file.read_text(encoding="utf-8")) if report_file.exists() else None
    return record, report


def accepted(bundle: Path) -> dict:
    record, report = run(bundle)
    assert record["status"] == "report_accepted", record["reason"]
    comparison = json.loads((bundle / "comparison.json").read_text(encoding="utf-8"))
    checked, problems = check_report(report, Bundle(bundle), comparison)
    assert problems == [], problems
    assert all(finding["fix"] is None for finding in report["findings"])
    return report


def locations(report) -> list[tuple[str, int]]:
    return [(c["path"], c["start_line"]) for f in report["findings"] for c in f["locations"]]


def nothing_differs(comparison):
    comparison["behavior"].update(result="no_differences_found", groups=[],
                                  totals={"compared": 3, "different": 0, "same": 3})
    comparison["specification"]["before_vs_after"].update(result="no_differences_found", differences=[])


def group(endpoint, identity, before, after, before_line, after_line, differs=("status",)):
    return {"endpoint": endpoint, "identity": identity, "count": 1,
            "before": {"outcome": "response", "state_effect": [], "status": before},
            "after": {"outcome": "response", "state_effect": [], "status": after},
            "differs_in": list(differs), "requests": [{"id": "x", "before_line": before_line, "after_line": after_line}],
            "examples": []}


# Line 3 of each run file is Reader's first request (before 200, after 403); line 7 is Clerk's (200 both times).
def add_group(endpoint, before=200, after=403, lines=(3, 3), differs=("status",)):
    def edit(comparison):
        comparison["behavior"]["groups"].append(group(endpoint, "Reader", before, after, *lines, differs=differs))
    return edit


# --- The shop bundle as it is ---------------------------------------------------------------------------------


def test_the_shop_change_is_an_intended_change_with_the_access_line_as_its_location(tmp_path):
    report = accepted(shop(tmp_path))
    assert report["classification"] == "intended_change"
    assert report["question"] is None
    assert locations(report) == [(DOCS, 5)]
    (finding,) = report["findings"]
    assert finding["certainty"] == "confirmed"
    assert {c["path"] for c in finding["evidence"]} <= {"observe/before/run-planned.jsonl",
                                                        "observe/after/run-planned.jsonl"}
    assert any(c["path"] == "pr.md" for c in report["classification_evidence"])
    assert report["undocumented"] == []


def test_the_run_record_has_the_shape_the_harness_and_scorer_read(tmp_path):
    record, report = run(shop(tmp_path))
    assert record["type"] == "deterministic_run" and record["method"] == "deterministic"
    assert record["status"] == "report_accepted" and record["reason"] is None
    assert record["turns"] == 0 and record["cost_usd"] == 0
    assert record["usage"] == {"input": 0, "output": 0, "cache_write": 0, "cache_read": 0}
    assert record["report_attempts"] == [{"attempt": 1, "accepted": True, "problems": []}]
    assert record["outputs"] == ["report.json", "report.md", "run.json"]
    assert record["rules_sha256"] == baseline.rules_sha256()
    assert "api_requests" not in record


def test_the_report_md_says_it_was_written_by_rules_not_by_an_agent(tmp_path):
    bundle = shop(tmp_path)
    run(bundle)
    text = (bundle.parent / "bundle-out" / "report.md").read_text(encoding="utf-8")
    assert "fixed rules" in text and "agent" not in text.split("**Classification:**")[0]


def test_the_same_bundle_gives_byte_identical_outputs_twice_and_in_another_folder(tmp_path):
    first = shop(tmp_path, name="one")
    second = shop(tmp_path, name="two")
    run(first, tmp_path / "out-a")
    run(first, tmp_path / "out-b")
    run(second, tmp_path / "out-c")
    names = sorted(p.name for p in (tmp_path / "out-a").iterdir())
    assert names == ["report.json", "report.md", "run.json"]
    for name in names:
        a = (tmp_path / "out-a" / name).read_bytes()
        assert a == (tmp_path / "out-b" / name).read_bytes() == (tmp_path / "out-c" / name).read_bytes()
        assert str(tmp_path).encode() not in a and str(tmp_path).replace("\\", "/").encode() not in a


def test_source_tests_and_the_before_tree_do_not_change_the_report(tmp_path):
    full = shop(tmp_path, name="full")
    bare = shop(tmp_path, name="bare")
    for path in ("after/src/shop/app.py", "before/src/shop/app.py", "before/docs/items.md", "test-results.json"):
        (bare / path).unlink()
    assert run(full)[1] == run(bare)[1]


# --- Classification rules ---------------------------------------------------------------------------------------


@pytest.mark.parametrize("denial", [
    "No behavior changes.", "No behaviour change.", "No functional changes.", "This is a pure refactor.",
    "The behavior is unchanged.", "This does not change the API.", "No user-visible changes.",
])
def test_a_pr_that_denies_any_behavior_change_while_behavior_changed_is_a_potential_regression(tmp_path, denial):
    report = accepted(shop(tmp_path, pr=f"# Tidy the access list\n\nMove the role list into a constant.\n\n{denial}\n"))
    assert report["classification"] == "potential_regression"
    assert report["question"]
    quoted = [c["quote"] for c in report["classification_evidence"] if c["path"] == "pr.md"]
    assert quoted == [denial]
    assert locations(report) == [(DOCS, 5)]


@pytest.mark.parametrize("sentence", [
    "Access to orders does not change.", "Reading items now requires the Clerk role.", "No changes to the docs yet.",
])
def test_scoped_or_unrelated_sentences_are_not_denials(sentence):
    assert baseline.denial(f"# Title\n\n{sentence}\n") is None


def test_a_pr_that_names_neither_the_endpoint_nor_a_role_needs_clarification(tmp_path):
    report = accepted(shop(tmp_path, pr="# Update access handling\n\nUpdate access handling.\n"))
    assert report["classification"] == "needs_clarification"
    assert report["question"]
    assert locations(report) == [(DOCS, 5)]


def test_an_access_change_needs_the_pr_to_name_a_role_not_only_the_resource(tmp_path):
    report = accepted(shop(tmp_path, pr="# Items\n\nUpdate access handling for items.\n"))
    assert report["classification"] == "needs_clarification"


def test_an_unexplained_security_change_beside_a_described_one_is_a_potential_regression(tmp_path):
    report = accepted(shop(tmp_path, edit=add_group("GET /orders")))
    assert report["classification"] == "potential_regression"
    assert "GET /orders" in report["question"]
    assert any(c["path"] == "pr.md" for c in report["classification_evidence"])
    assert any(c["path"].startswith("observe/") for c in report["classification_evidence"])


def test_an_unexplained_change_that_is_not_about_access_beside_a_described_one_needs_clarification(tmp_path):
    edit = add_group("GET /orders", before=200, after=200, lines=(7, 7), differs=("body",))
    report = accepted(shop(tmp_path, edit=edit))
    assert report["classification"] == "needs_clarification"
    assert "GET /orders" in report["question"]


def test_a_pr_that_lists_paths_is_held_to_them(tmp_path):
    pr = "# Limit item reads\n\n`GET /items` now requires the Clerk role.\n"
    report = accepted(shop(tmp_path, pr=pr, edit=add_group("GET /items/{item_id}")))
    assert report["classification"] == "potential_regression"
    assert "GET /items/{item_id}" in report["question"]


def test_a_listed_path_with_another_method_does_not_describe_the_change(tmp_path):
    report = accepted(shop(tmp_path, pr="# Limit item deletes\n\n`DELETE /items` now requires the Clerk role.\n"))
    assert report["classification"] == "needs_clarification"


def test_a_listed_path_with_the_right_method_describes_the_change(tmp_path):
    report = accepted(shop(tmp_path, pr="# Limit item reads\n\n`GET /items` now requires the Clerk role.\n"))
    assert report["classification"] == "intended_change"
    assert [c["quote"] for c in report["classification_evidence"] if c["path"] == "pr.md"] == [
        "`GET /items` now requires the Clerk role."]


# --- When nothing differs: the coverage rule ---------------------------------------------------------------------


def test_nothing_differs_and_every_changed_line_ran_is_no_change_detected(tmp_path):
    report = accepted(shop(tmp_path, edit=nothing_differs))
    assert report["classification"] == "no_change_detected"
    assert report["findings"] == [] and report["not_examined"]


def test_nothing_differs_but_a_changed_line_never_ran_needs_clarification(tmp_path):
    report = accepted(shop(tmp_path, edit=nothing_differs, coverage=GAP_COVERAGE))
    assert report["classification"] == "needs_clarification"
    assert "line 4" in report["question"] or "lines 4" in report["question"]
    assert any(c["path"] == "coverage.json" for c in report["classification_evidence"])


def test_nothing_differs_and_no_coverage_record_needs_clarification(tmp_path):
    report = accepted(shop(tmp_path, edit=nothing_differs, coverage=None))
    assert report["classification"] == "needs_clarification"


def test_a_committed_contract_that_does_not_match_its_code_is_not_nothing_differs(tmp_path):
    def edit(comparison):
        nothing_differs(comparison)
        comparison["specification"]["committed"]["after"]["result"] = "differs"
    report = accepted(shop(tmp_path, edit=edit))
    assert report["classification"] == "needs_clarification"


def test_behavior_that_was_not_compared_is_never_an_intended_change(tmp_path):
    def edit(comparison):
        comparison["investigation"]["status"] = "incomplete"
        comparison["behavior"].update(result="not_compared", reason="the after run did not finish", groups=[])
    report = accepted(shop(tmp_path, edit=edit))
    assert report["classification"] == "needs_clarification"


# --- Evidence that may not be used ---------------------------------------------------------------------------------


def test_an_invalid_investigation_gives_no_report(tmp_path):
    def edit(comparison):
        comparison["investigation"]["status"] = "invalid"
    record, report = run(shop(tmp_path, edit=edit))
    assert record["status"] == "no_report" and "invalid" in record["reason"]
    assert report is None
    assert record["outputs"] == ["run.json"]


def test_a_report_of_its_own_that_breaks_the_report_rules_is_rejected_and_not_written(tmp_path, monkeypatch):
    real = baseline.decide

    def broken(bundle):
        report, decisions, why = real(bundle)
        report["classification_evidence"] = []
        return report, decisions, why

    monkeypatch.setattr(baseline, "decide", broken)
    record, report = run(shop(tmp_path))
    assert record["status"] == "report_rejected" and "classification_evidence" in record["reason"]
    assert record["report_attempts"][0]["accepted"] is False and record["report_attempts"][0]["problems"]
    assert report is None and record["outputs"] == ["run.json"] and record["classification"] is None


def test_a_bundle_holding_an_answer_key_is_refused_without_writing_anything(tmp_path, capsys):
    bundle = shop(tmp_path, extra={"answer.json": "{}\n"})
    output = tmp_path / "out"
    assert baseline.main(["--bundle", str(bundle), "--output", str(output)]) == 2
    assert "answer" in capsys.readouterr().out
    assert not output.exists()


# --- Docs locations ---------------------------------------------------------------------------------------------------

SECTIONED = (
    "# Shop\n"                                                   # 1
    "\n"
    "## List items\n"                                            # 3
    "\n"
    "`GET /items` returns every item.\n"                         # 5
    "\n"
    "**Access:** any signed-in caller.\n"                        # 7
    "\n"
    "```powershell\n"                                            # 9
    "# list as a reader\n"                                       # 10
    'curl.exe -H "Authorization: Bearer lab-reader-token" http://127.0.0.1:8000/items\n'
    "```\n"
    "\n"
    "## Read one item\n"                                         # 14
    "\n"
    "`GET /items/{item_id}` returns one item.\n"                 # 16
    "\n"
    "**Access:** any signed-in caller.\n"                        # 18
)


def test_a_location_is_an_access_line_in_the_section_that_names_the_endpoint(tmp_path):
    report = accepted(shop(tmp_path, doc=SECTIONED))
    assert locations(report) == [(DOCS, 7)]


def test_a_section_that_names_a_longer_path_is_not_the_endpoints_section(tmp_path):
    report = accepted(shop(tmp_path, doc=SECTIONED, pr="# Items\n\n`GET /items` and `GET /items/{item_id}` now "
                                                        "require the Clerk role.\n",
                           edit=add_group("GET /items/{item_id}")))
    assert report["classification"] == "intended_change"
    assert sorted(locations(report)) == [(DOCS, 7), (DOCS, 18)]


def test_lines_inside_a_code_block_are_never_locations(tmp_path):
    doc = ("# Items\n\n`GET /items` lists items.\n\n**Access:** any reader.\n\n"
           "```text\nHTTP/1.1 403 Forbidden\n# Requires the Clerk role\n```\n")
    report = accepted(shop(tmp_path, doc=doc))
    assert locations(report) == [(DOCS, 5)]


def test_an_endpoint_no_docs_page_mentions_is_listed_as_undocumented(tmp_path):
    report = accepted(shop(tmp_path, doc="# Help\n\nAsk the shop owner.\n"))
    assert report["findings"] == []
    assert len(report["undocumented"]) == 1 and "GET /items" in report["undocumented"][0]


# --- Command line ---------------------------------------------------------------------------------------------------------


def test_the_command_line_writes_the_outputs_and_prints_the_status(tmp_path, capsys):
    bundle = shop(tmp_path)
    assert baseline.main(["--bundle", str(bundle), "--output", str(tmp_path / "out")]) == 0
    printed = json.loads(capsys.readouterr().out)
    assert printed == {"type": "deterministic_run", "status": "report_accepted",
                       "classification": "intended_change", "output": "out"}


def test_the_baseline_has_no_model_client_and_reads_no_key():
    source = Path(baseline.__file__).read_text(encoding="utf-8")
    for word in ("anthropic", "spending", "ANTHROPIC_API_KEY", ".env"):
        assert word not in source


def test_unchanged_doc_and_pr_constants_are_what_the_tests_assume():
    assert DOC.splitlines()[4] == "**Access:** any reader." and "Clerk" in PR
