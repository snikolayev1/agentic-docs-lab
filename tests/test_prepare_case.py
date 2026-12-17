"""A real case prepared from scratch, and the agent's view of it.

Slow: it builds case-002, runs the supervisor and the comparer, about a minute.
"""

import json
import re

import build_case
import pytest
from agent_bundle import diff_shown

import bundle_tools
import prepare_case
from bundle_tools import Bundle
from drift_schema import Citation, citation_problem


@pytest.fixture(scope="module")
def prepared(tmp_path_factory):
    destination = tmp_path_factory.mktemp("prepared") / "case-002"
    summary = prepare_case.prepare("case-002", destination)
    return destination, summary


def test_preparing_a_case_adds_the_investigation_and_the_comparison(prepared):
    root, summary = prepared
    assert (root / "comparison.json").is_file() and (root / "observe" / "investigation.json").is_file()
    assert summary["investigation"] == "complete"
    assert summary["behavior"] == "differences_found"


def test_the_prepared_bundle_holds_no_answer_key_or_scoring_material(prepared):
    root, _ = prepared
    bundle = Bundle(root)  # refuses such files
    names = {path.rsplit("/", 1)[-1] for path in bundle.files}
    assert not names & {"answer.json", "case.json", "SCORING.md"}


def test_the_briefing_matches_the_real_comparison(prepared):
    root, _ = prepared
    bundle = Bundle(root)
    comparison = json.loads(bundle.text("comparison.json"))
    text = bundle_tools.briefing(bundle)
    groups = comparison["behavior"]["groups"]
    assert f"{len(groups)} of {len(groups)} groups shown" in text
    lines = bundle.text("comparison.json").splitlines()
    for number, group in enumerate(groups, 1):
        match = re.search(rf"Group {number}: .*?comparison\.json lines (\d+)-(\d+)", text)
        cited = "\n".join(lines[int(match[1]) - 1:int(match[2])]).rstrip(",")
        assert json.loads(cited) == group
        seen = json.loads(bundle_tools.get_observation(bundle, group["requests"][0]["id"]))
        assert seen["before"]["record"]["status"] == group["before"]["status"]
        assert seen["after"]["record"]["status"] == group["after"]["status"]


def test_every_diff_line_number_in_the_real_briefing_resolves(prepared):
    root, _ = prepared
    shown = diff_shown(bundle_tools.briefing(Bundle(root)))
    physical = (root / "change.diff").read_bytes().decode("utf-8").split("\n")
    assert physical[-1] == ""
    assert shown == list(enumerate(physical[:-1], 1))
    for number, line in shown:
        if line.strip():
            cited = Citation(path="change.diff", start_line=number, end_line=number, quote=line.strip())
            assert citation_problem(cited, root) is None


def test_no_sentence_an_answer_key_author_wrote_reaches_the_model(prepared):
    root, _ = prepared
    bundle = Bundle(root)
    shown = bundle_tools.briefing(bundle)
    shown += "".join(bundle_tools.get_behavior_group(bundle, n) for n in range(1, 6))
    for key_path in build_case.CASES_DIR.glob("*/answer.json"):
        key = json.loads(key_path.read_text(encoding="utf-8"))
        authored = [key["summary"], key.get("question") or ""]
        for finding in key.get("required", []) + key.get("optional", []):
            authored += [finding["claim"], finding.get("fix") or ""]
        for passage in authored:
            for sentence in re.split(r"(?<=[.?!])\s+", passage):
                if len(sentence) > 25:
                    assert sentence not in shown, sentence
