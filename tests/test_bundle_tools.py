"""The agent's view of a case bundle: what it can reach, the four read-only tools and the briefing."""

import json
import os
import re

import pytest
from agent_bundle import NOT_EXAMINED, diff_shown, make_bundle, write

import bundle_tools
from bundle_tools import Bundle, BundleError, ToolError
from drift_schema import Citation, citation_problem


@pytest.fixture
def bundle(tmp_path):
    return Bundle(make_bundle(tmp_path / "bundle"))


def edited(tmp_path, edit):
    return Bundle(make_bundle(tmp_path / "bundle", edit_comparison=edit))


# --- What the agent can reach ---------------------------------------------------


def test_the_bundle_lists_its_regular_files_relative_and_sorted(bundle):
    assert "after/docs/items.md" in bundle.files
    assert "comparison.json" in bundle.files
    assert bundle.files == sorted(bundle.files)
    assert all("\\" not in path and not path.startswith("/") for path in bundle.files)


@pytest.mark.parametrize("name", ["answer.json", "case.json", "SCORING.md", "evals/notes.md", "after/evals/x.json"])
def test_a_bundle_holding_answer_keys_or_scoring_material_is_refused(tmp_path, name):
    root = make_bundle(tmp_path / "bundle")
    write(root / name, "{}")
    with pytest.raises(BundleError, match="answer keys or scoring"):
        Bundle(root)


def test_a_missing_bundle_is_refused(tmp_path):
    with pytest.raises(BundleError, match="does not exist"):
        Bundle(tmp_path / "nowhere")


def test_a_link_inside_the_bundle_is_not_reachable(tmp_path):
    root = make_bundle(tmp_path / "bundle")
    secret = tmp_path / "outside.txt"
    secret.write_text("outside the bundle\n", encoding="utf-8")
    try:
        os.symlink(secret, root / "link.txt")
    except OSError:
        pytest.skip("this machine does not allow creating links")
    reached = Bundle(root)
    assert "link.txt" not in reached.files
    with pytest.raises(ToolError, match="not a file in the bundle"):
        bundle_tools.read_file(reached, "link.txt")


def test_a_file_the_system_reports_as_a_link_is_left_out(tmp_path, monkeypatch):
    # Covers the rule on machines where creating a real link needs privileges.
    root = make_bundle(tmp_path / "bundle")
    real = type(root).is_symlink
    monkeypatch.setattr(type(root), "is_symlink", lambda self: self.name == "items.md" or real(self))
    reached = Bundle(root)
    assert "after/docs/items.md" not in reached.files
    assert "before/docs/items.md" not in reached.files


def test_text_refuses_a_name_that_is_not_in_the_file_list(tmp_path):
    # A second layer under the tools: internal callers cannot read outside the bundle either.
    root = make_bundle(tmp_path / "bundle")
    (tmp_path / "secret.md").write_text("secret\n", encoding="utf-8")
    reached = Bundle(root)
    with pytest.raises(ToolError, match="not a file in the bundle"):
        reached.text("../secret.md")


def test_a_refused_path_tells_the_model_how_paths_are_written(bundle):
    with pytest.raises(ToolError, match="Paths are relative to the bundle"):
        bundle_tools.read_file(bundle, "docs/items.md")


def test_a_junction_to_a_folder_outside_the_bundle_is_not_followed(tmp_path):
    winapi = pytest.importorskip("_winapi")
    root = make_bundle(tmp_path / "bundle")
    outside = tmp_path / "outside"
    write(outside / "secret.md", "outside the bundle\n")
    winapi.CreateJunction(str(outside), str(root / "after" / "docs" / "linked"))
    reached = Bundle(root)
    assert not any("linked" in path for path in reached.files)
    assert "0 matches" in bundle_tools.search_files(reached, "outside the bundle")
    with pytest.raises(ToolError):
        bundle_tools.read_file(reached, "after/docs/linked/secret.md")


@pytest.mark.parametrize("given", ["after/docs/items.md", "./after/docs/items.md", "after\\docs\\items.md"])
def test_ordinary_spellings_of_a_bundle_path_are_accepted(bundle, given):
    assert "**Access:** any reader." in bundle_tools.read_file(bundle, given)


def test_paths_outside_the_bundle_are_refused(tmp_path):
    root = make_bundle(tmp_path / "bundle")
    (tmp_path / "secret.md").write_text("secret\n", encoding="utf-8")
    reached = Bundle(root)
    for given in ["../secret.md", str(tmp_path / "secret.md"), "after/docs/../../../secret.md",
                  "/etc/passwd", "C:/Windows/win.ini", ""]:
        with pytest.raises(ToolError):
            bundle_tools.read_file(reached, given)
    with pytest.raises(ToolError):
        bundle_tools.search_files(reached, "secret", "..")


def test_no_error_message_reveals_where_the_bundle_is(tmp_path):
    root = make_bundle(tmp_path / "bundle")
    reached = Bundle(root)
    messages = []
    for call in [lambda: bundle_tools.read_file(reached, "../x"),
                 lambda: bundle_tools.read_file(reached, "after/docs/none.md"),
                 lambda: bundle_tools.search_files(reached, "x", "nowhere"),
                 lambda: bundle_tools.get_observation(reached, "no such request")]:
        with pytest.raises(ToolError) as error:
            call()
        messages.append(str(error.value))
    assert not any(str(tmp_path) in message or "Users" in message for message in messages)


# --- read_file ------------------------------------------------------------------


def test_read_file_numbers_lines_and_says_which_lines_it_shows(bundle):
    text = bundle_tools.read_file(bundle, "after/docs/items.md")
    assert "after/docs/items.md, lines 1-7 of 7" in text
    assert re.search(r"^\s*5\| \*\*Access:\*\* any reader\.$", text, re.M)


def test_read_file_shows_a_range(bundle):
    text = bundle_tools.read_file(bundle, "after/docs/items.md", 3, 5)
    assert "lines 3-5 of 7" in text
    assert "List every item." in text and "# Items" not in text


def test_read_file_caps_lines_and_says_how_to_continue(tmp_path):
    root = make_bundle(tmp_path / "bundle")
    write(root / "after" / "docs" / "long.md", "".join(f"line {n}\n" for n in range(1, 501)))
    text = bundle_tools.read_file(Bundle(root), "after/docs/long.md", 1, 500)
    assert "lines 1-200 of 500" in text
    assert "line 200" in text and "line 201" not in text
    assert "start_line=201" in text


def test_read_file_caps_characters(tmp_path):
    root = make_bundle(tmp_path / "bundle")
    write(root / "after" / "docs" / "wide.md", "".join("x" * 100 + f" {n}\n" for n in range(1, 201)))
    text = bundle_tools.read_file(Bundle(root), "after/docs/wide.md")
    assert len(text) <= 17_000
    assert "start_line=" in text


def test_read_file_still_opens_the_planned_runs_and_the_lines_files_in_observe(tmp_path):
    # The Phase 3 runs read observe/after/run-planned.jsonl to quote a line exactly, and cited it.
    root = make_bundle(tmp_path / "bundle")
    write(root / "observe" / "after" / "lines.json", '{"type": "lines"}\n')
    write(root / "observe" / "plan-summary.txt", "3 requests planned\n")
    bundle = Bundle(root)
    for name in ("observe/after/run-planned.jsonl", "observe/before/run-planned.jsonl",
                 "observe/after/lines.json", "observe/plan-summary.txt"):
        assert bundle_tools.read_file(bundle, name).startswith(f"{name}, lines 1-")


@pytest.mark.parametrize("name", [
    "observe/investigation.json", "observe/plan.json", "observe/dataset.json", "observe/after/describe.json",
    "observe/after/run-reversed.jsonl", "observe/before/run-shuffled.jsonl",
])
def test_read_file_refuses_the_rest_of_observe_and_says_what_to_use(tmp_path, name):
    root = make_bundle(tmp_path / "bundle")
    write(root / name, '{"stored": "process output or raw data"}\n')
    bundle = Bundle(root)
    for spelling in (name, "./" + name, name.replace("/", "\\")):
        with pytest.raises(ToolError) as refused:
            bundle_tools.read_file(bundle, spelling)
        assert "get_observation" in str(refused.value) and "run-planned.jsonl" in str(refused.value)


def test_the_briefing_says_which_observe_files_read_file_opens(bundle):
    files = bundle_tools.briefing(bundle).split("## Files in the bundle\n", 1)[1]
    assert "run-planned.jsonl" in files and "lines.json" in files


def test_read_file_refuses_a_start_past_the_end_and_a_binary_file(tmp_path):
    root = make_bundle(tmp_path / "bundle")
    (root / "after" / "blob.bin").write_bytes(b"\xff\xfe\x00\x01")
    reached = Bundle(root)
    with pytest.raises(ToolError, match="has 7 lines"):
        bundle_tools.read_file(reached, "after/docs/items.md", 9)
    with pytest.raises(ToolError, match="not a text file"):
        bundle_tools.read_file(reached, "after/blob.bin")


# --- search_files ---------------------------------------------------------------


def test_search_finds_literal_text_in_every_version(bundle):
    text = bundle_tools.search_files(bundle, "any reader")
    assert "after/docs/items.md:5: **Access:** any reader." in text
    assert "before/docs/items.md:5: **Access:** any reader." in text


def test_search_ignores_case_and_treats_the_query_as_text_not_a_pattern(bundle):
    assert "after/docs/items.md:5:" in bundle_tools.search_files(bundle, "ANY READER")
    assert "0 matches" in bundle_tools.search_files(bundle, "any.reader")


def test_search_can_be_limited_to_a_folder_or_file(bundle):
    text = bundle_tools.search_files(bundle, "any reader", "after/docs")
    assert "after/docs/items.md:5:" in text and "before/" not in text
    assert "after/docs/items.md:5:" in bundle_tools.search_files(bundle, "any reader", "after/docs/items.md")


def test_search_leaves_out_the_raw_observations(bundle):
    text = bundle_tools.search_files(bundle, "Requires role")
    assert "observe/" not in text


def test_search_caps_matches_and_gives_the_total(tmp_path):
    root = make_bundle(tmp_path / "bundle")
    write(root / "after" / "docs" / "many.md", "needle\n" * 100)
    text = bundle_tools.search_files(Bundle(root), "needle")
    assert "40 of 100 matches" in text
    assert len(re.findall(r"^after/docs/many\.md:\d+:", text, re.M)) == 40


def test_search_refuses_an_empty_query_and_an_unknown_path(bundle):
    with pytest.raises(ToolError, match="empty"):
        bundle_tools.search_files(bundle, "  ")
    with pytest.raises(ToolError, match="not a file or folder in the bundle"):
        bundle_tools.search_files(bundle, "x", "after/nothing")


# --- get_behavior_group -----------------------------------------------------------


def test_a_group_lists_its_requests_with_their_lines(bundle):
    group = json.loads(bundle_tools.get_behavior_group(bundle, 1))
    assert group["group"] == 1 and group["of"] == 1
    assert (group["endpoint"], group["identity"], group["count"]) == ("GET /items", "Reader", 2)
    assert group["before"]["status"] == 200 and group["after"]["status"] == 403
    assert group["run_files"] == {"before": "observe/before/run-planned.jsonl",
                                  "after": "observe/after/run-planned.jsonl"}
    assert group["requests"][0] == {"id": "GET /items as Reader", "before_line": 3, "after_line": 3}
    assert len(group["examples"]) == 2
    assert group["next_offset"] is None
    start, end = group["comparison_lines"]
    assert start < end


def test_a_group_number_that_does_not_exist_is_refused(bundle):
    with pytest.raises(ToolError, match="1 group"):
        bundle_tools.get_behavior_group(bundle, 2)
    with pytest.raises(ToolError):
        bundle_tools.get_behavior_group(bundle, 0)


def test_a_long_group_is_paged(tmp_path):
    def many(data):
        group = data["behavior"]["groups"][0]
        group["requests"] = [{"id": f"r{n}", "before_line": n, "after_line": n} for n in range(45)]
        group["count"] = 45
    reached = edited(tmp_path, many)
    first = json.loads(bundle_tools.get_behavior_group(reached, 1))
    assert len(first["requests"]) == 20 and first["next_offset"] == 20
    last = json.loads(bundle_tools.get_behavior_group(reached, 1, 40))
    assert [r["id"] for r in last["requests"]] == ["r40", "r41", "r42", "r43", "r44"]
    assert last["next_offset"] is None


def test_long_bodies_in_examples_are_cut_and_say_where_the_rest_is(tmp_path):
    def big(data):
        data["behavior"]["groups"][0]["examples"][0]["before"]["body"] = ["y" * 5000]
    group = json.loads(bundle_tools.get_behavior_group(edited(tmp_path, big), 1))
    body = group["examples"][0]["before"]["body"]
    assert isinstance(body, str) and len(body) < 1700
    assert "observe/before/run-planned.jsonl line 3" in body


def test_groups_are_refused_when_behavior_was_not_compared(tmp_path):
    def not_compared(data):
        data["behavior"] = {"result": "not_compared", "reason": "the investigation is incomplete"}
    with pytest.raises(ToolError, match="the investigation is incomplete"):
        bundle_tools.get_behavior_group(edited(tmp_path, not_compared), 1)


# --- get_observation -------------------------------------------------------------


def test_an_observation_shows_both_versions_with_file_and_line(bundle):
    seen = json.loads(bundle_tools.get_observation(bundle, "GET /items as Reader"))
    assert seen["request"]["path"] == "/items"
    assert seen["before"]["file"] == "observe/before/run-planned.jsonl"
    assert seen["before"]["line"] == 3 and seen["before"]["record"]["status"] == 200
    assert seen["after"]["line"] == 3 and seen["after"]["record"]["status"] == 403


def test_an_unknown_observation_is_refused(bundle):
    with pytest.raises(ToolError, match="no request"):
        bundle_tools.get_observation(bundle, "GET /nothing as Nobody")


# --- The briefing ----------------------------------------------------------------


def comparison_of(reached):
    return json.loads((reached.root / "comparison.json").read_text(encoding="utf-8"))


def test_the_briefing_carries_the_pr_the_diff_and_the_tests(bundle):
    text = bundle_tools.briefing(bundle)
    assert "Reading items now requires the Clerk role." in text
    assert "+ALLOWED = ['Clerk']" in text
    assert "1 failed, 1 passed" in text
    found = re.search(r"tests\.test_app::test_reader_lists \(failed\), test-results\.json line (\d+)", text)
    assert found
    assert "tests.test_app::test_reader_lists" in bundle.lines("test-results.json")[int(found[1]) - 1]


def test_the_briefing_numbers_come_from_the_comparison(bundle):
    text = bundle_tools.briefing(bundle)
    totals = comparison_of(bundle)["behavior"]["totals"]
    assert (f"Compared {totals['compared']} requests in planned order: "
            f"{totals['different']} differ, {totals['same']} same.") in text
    assert "Investigation status: complete" in text


def test_each_group_in_the_briefing_points_at_its_lines_in_the_comparison(bundle):
    text = bundle_tools.briefing(bundle)
    match = re.search(r"Group 1: GET /items as Reader, 2 requests\..*?comparison\.json lines (\d+)-(\d+)", text, re.S)
    assert match
    lines = bundle.text("comparison.json").splitlines()
    start, end = int(match[1]), int(match[2])
    cited = "\n".join(lines[start - 1:end]).rstrip(",")
    assert json.loads(cited) == comparison_of(bundle)["behavior"]["groups"][0]


def test_the_briefing_lists_only_access_rows_that_changed(bundle):
    text = bundle_tools.briefing(bundle)
    assert "GET /items as Reader: 200 x2 -> 403 x2" in text
    assert "GET /items as Clerk: 200 x1 -> 200 x1" not in text


def test_the_briefing_lists_specification_differences(bundle):
    text = bundle_tools.briefing(bundle)
    assert re.search(r"responses added at paths > /items > get > responses > 403 \(GET /items\), comparison\.json lines \d+-\d+", text)
    assert "Committed against generated: before matches; after matches." in text


def test_the_briefing_always_carries_what_was_not_examined(bundle):
    text = bundle_tools.briefing(bundle)
    for sentence in NOT_EXAMINED + ["Authorization coverage is limited to these identities.",
                                    "Other state is not captured."]:
        assert sentence in text
    assert "Isolation: none" in text


def test_the_briefing_passes_on_a_part_that_was_not_compared(tmp_path):
    def not_compared(data):
        data["behavior"] = {"result": "not_compared", "reason": "the investigation is incomplete"}
    text = bundle_tools.briefing(edited(tmp_path, not_compared))
    assert "Behavior: not_compared. Reason: the investigation is incomplete" in text
    for sentence in NOT_EXAMINED:
        assert sentence in text


def test_the_briefing_caps_groups_and_says_so(tmp_path):
    def many(data):
        group = data["behavior"]["groups"][0]
        data["behavior"]["groups"] = [dict(group, endpoint=f"GET /items/{n}") for n in range(45)]
    text = bundle_tools.briefing(edited(tmp_path, many))
    assert "40 of 45 groups shown" in text
    assert "Group 40:" in text and "Group 41:" not in text


def test_the_diff_in_the_briefing_carries_the_files_line_numbers(bundle):
    text = bundle_tools.briefing(bundle)
    assert "    6| +ALLOWED = ['Clerk']" in text
    assert "line numbers" in text.split("## The diff: change.diff", 1)[1].split("````", 1)[0]


# Blank lines, a blank context line, trailing spaces, a line that looks numbered, and no final newline.
AWKWARD_DIFF = (
    "\n"
    "diff --git a/notes.txt b/notes.txt\n"
    "@@ -1,4 +1,4 @@\n"
    " \n"
    "-old  \n"
    "+    7| looks numbered\n"
    "\n"
    "+last"
)


@pytest.mark.parametrize("diff", [None, AWKWARD_DIFF], ids=["shop", "awkward"])
def test_every_number_shown_resolves_to_that_line_of_change_diff(tmp_path, diff):
    root = make_bundle(tmp_path / "bundle")
    if diff is not None:
        write(root / "change.diff", diff)
    reached = Bundle(root)
    shown = diff_shown(bundle_tools.briefing(reached))
    physical = (root / "change.diff").read_bytes().decode("utf-8").split("\n")
    if physical[-1] == "":
        physical.pop()  # a final newline ends the last line, it does not start a new one
    assert shown == list(enumerate(physical, 1))
    for number, line in shown:
        quote = line.strip() or None
        if quote:
            cited = Citation(path="change.diff", start_line=number, end_line=number, quote=quote)
            assert citation_problem(cited, root) is None
        assert f"{number:>5}| {line}" in bundle_tools.read_file(reached, "change.diff")


def test_the_numbered_diff_names_no_local_path(tmp_path):
    root = make_bundle(tmp_path / "bundle")
    text = bundle_tools.briefing(Bundle(root))
    for spelling in {str(root), str(root).replace("\\", "/"), str(tmp_path), os.path.expanduser("~")}:
        assert spelling not in text


def test_a_large_diff_is_listed_by_file_not_inlined(tmp_path):
    root = make_bundle(tmp_path / "bundle")
    big = "diff --git a/src/big.py b/src/big.py\n" + "+x = 1\n" * 3000
    write(root / "change.diff", big)
    text = bundle_tools.briefing(Bundle(root))
    assert "+x = 1" not in text
    assert "src/big.py" in text and "read_file" in text


COVERAGE = {
    "type": "changed_line_coverage", "format": 1, "status": "incomplete",
    "reasons": ["src/shop/data/seed.json changed, and it is not Python, so line coverage cannot measure it"],
    "result": "some_unreached", "source_dir": "src",
    "totals": {"changed": 5, "reached": 2, "unreached": 3},
    "files": [
        {"path": "after/src/shop/app.py", "version": "after", "changed": [1, 3, 4, 7], "reached": [1], "unreached": [3, 4, 7]},
        {"path": "before/src/shop/app.py", "version": "before", "changed": [1], "reached": [1], "unreached": []},
    ],
    "not_measured": [
        {"path": "docs/items.md", "reason": "not in the source folder"},
        {"path": "src/shop/data/seed.json", "reason": "in the source folder, but not Python"},
    ],
    "limitations": ["First limit of line coverage.", "Second limit of line coverage."],
}


def test_the_briefing_reports_which_changed_lines_ran_and_which_did_not(tmp_path):
    root = make_bundle(tmp_path / "bundle")
    write(root / "coverage.json", json.dumps(COVERAGE, indent=2) + "\n")
    text = bundle_tools.briefing(Bundle(root))
    section = text.split("## Changed-line coverage: coverage.json\n", 1)[1].split("\n## ", 1)[0]
    assert "Status: incomplete." in section
    assert COVERAGE["reasons"][0] in section
    assert "Changed executable lines: 5. Ran: 2. Did not run: 3." in section
    assert "- after/src/shop/app.py: lines 3-4, 7" in section
    assert "before/src/shop/app.py" not in section  # every changed line of it ran
    assert "- docs/items.md: not in the source folder" in section
    assert "- src/shop/data/seed.json: in the source folder, but not Python" in section
    for limit in COVERAGE["limitations"]:
        assert limit in section
    assert text.index("## Changed-line coverage") < text.index("## Test results")


def test_the_briefing_says_when_coverage_was_not_measured(bundle):
    section = bundle_tools.briefing(bundle).split("## Changed-line coverage: coverage.json\n", 1)[1].split("\n## ", 1)[0]
    assert "coverage.json is not in the bundle" in section
    assert "not known" in section


def test_the_briefing_lists_the_bundle_files_and_is_the_same_every_time(bundle):
    text = bundle_tools.briefing(bundle)
    assert "after/docs/items.md" in text
    assert text == bundle_tools.briefing(bundle)


# --- Tool definitions --------------------------------------------------------------


def test_the_model_is_offered_exactly_five_tools():
    names = [tool["name"] for tool in bundle_tools.TOOLS]
    assert names == ["search_files", "read_file", "get_behavior_group", "get_observation", "submit_report"]
    for tool in bundle_tools.TOOLS:
        assert tool["description"] and tool["input_schema"]["type"] == "object"


def test_run_tool_refuses_a_tool_that_is_not_read_only(bundle):
    with pytest.raises(ToolError, match="no tool"):
        bundle_tools.run_tool(bundle, "write_file", {"path": "x"})
    with pytest.raises(ToolError, match="arguments"):
        bundle_tools.run_tool(bundle, "read_file", {"file": "x"})


# --- Which evidence may go to a model (4.1 corrections) ----------------------------------------------------

NOT_COMPARED = {"result": "not_compared", "runs": None, "tested": None, "totals": None, "access": [], "groups": []}
SOME_COVERAGE = '{"type": "changed_line_coverage", "status": "complete"}\n'


def with_coverage(bundle_root):
    write(bundle_root / "coverage.json", SOME_COVERAGE)
    return Bundle(bundle_root)


def status(value):
    def edit(comparison):
        comparison["investigation"]["status"] = value
    return edit


def no_requests(comparison):
    # The comparer marks an investigation with an empty plan complete, and its behavior not compared.
    comparison["behavior"] = {**NOT_COMPARED, "reason": "not compared: the plan holds no requests, so no behavior was observed"}


def specification_not_compared(comparison):
    comparison["specification"]["before_vs_after"]["result"] = "not_compared"


def committed_not_compared(comparison):
    comparison["specification"]["committed"]["after"]["result"] = "not_compared"


def test_complete_evidence_may_go_to_a_model_and_be_evaluated(tmp_path):
    bundle = with_coverage(make_bundle(tmp_path / "bundle"))
    assert bundle_tools.evidence_problems(bundle) == []
    assert bundle_tools.evidence_problems(bundle, complete=True) == []


@pytest.mark.parametrize("edit, expected", [
    (status("incomplete"), "the investigation is incomplete"),
    (status("inconsistent"), "the investigation is inconsistent"),
    (no_requests, "behavior was not compared (not compared: the plan holds no requests"),
    (specification_not_compared, "specifications of before and after were not compared"),
    (committed_not_compared, "committed specification of after"),
])
def test_an_evaluation_admits_only_complete_evidence_but_an_investigation_may_use_partial_evidence(tmp_path, edit, expected):
    bundle = with_coverage(make_bundle(tmp_path / "bundle", edit_comparison=edit))
    assert any(expected in problem for problem in bundle_tools.evidence_problems(bundle, complete=True))
    assert bundle_tools.evidence_problems(bundle) == []  # partial evidence still reaches the agent


@pytest.mark.parametrize("damage, expected", [
    ("no-comparison", "comparison.json is missing"),
    ("unreadable-comparison", "comparison.json is not readable"),
    ("not-a-comparison", "not a comparison"),
    ("unknown-status", "not a comparison"),
    ("invalid", "the investigation is invalid"),
])
def test_evidence_that_is_missing_damaged_or_invalid_never_goes_to_a_model(tmp_path, damage, expected):
    root = make_bundle(tmp_path / "bundle", edit_comparison=status("invalid") if damage == "invalid" else None)
    if damage == "no-comparison":
        (root / "comparison.json").unlink()
    elif damage == "unreadable-comparison":
        write(root / "comparison.json", '{"type": "comparison", "investig')
    elif damage == "not-a-comparison":
        write(root / "comparison.json", "[]\n")
    elif damage == "unknown-status":
        comparison = json.loads((root / "comparison.json").read_text(encoding="utf-8"))
        comparison["investigation"]["status"] = "fine"
        write(root / "comparison.json", json.dumps(comparison))
    bundle = with_coverage(root)
    for complete in (False, True):
        problems = bundle_tools.evidence_problems(bundle, complete=complete)
        assert any(expected in problem for problem in problems), problems


@pytest.mark.parametrize("name, content, expected", [
    ("coverage.json", None, "coverage.json is missing"),
    ("pr.md", None, "pr.md is missing"),
    ("test-results.json", "{}\n", "test-results.json is not a list"),
    ("observe/investigation.json", '{"type": "investig', "observe/investigation.json is not readable"),
    ("observe/investigation.json", '{"type": "investigation", "status": "incomplete"}\n', "observe/investigation.json says"),
    ("change.diff", b"\xff\xfe not text", "change.diff is not readable"),
])
def test_an_evaluation_needs_every_required_file_readable_and_consistent(tmp_path, name, content, expected):
    root = make_bundle(tmp_path / "bundle")
    write(root / "coverage.json", SOME_COVERAGE)
    if content is None:
        (root / name).unlink()
    elif isinstance(content, bytes):
        (root / name).write_bytes(content)
    else:
        write(root / name, content)
    problems = bundle_tools.evidence_problems(Bundle(root), complete=True)
    assert any(expected in problem for problem in problems), problems
