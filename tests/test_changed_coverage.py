"""Which changed lines of application source ran while both versions were observed.

These bundles are made by hand: a small shop app, a diff made from its two
versions, and the lines files the runner writes. Two of them stand for the
cases this measurement exists to tell apart:

- a refactor whose changed lines all ran, as in case-003: nothing differs,
  and the observation reached the change, so "no change" can be concluded;
- an added branch that no planned request reaches, as in case-008: nothing
  differs either, but only because the change never ran.
"""

import difflib
import json
from pathlib import Path

import pytest
from agent_bundle import write

import changed_coverage
from drift_schema import Citation, citation_problem

APP = "src/shop/app.py"

BEFORE = (
    "LIMIT = 10\n"
    "\n"
    "\n"
    "def list_items(role):\n"
    "    if role == 'Clerk':\n"
    "        return 200\n"
    "    return 403\n"
)
# Same behavior, different structure.
REFACTORED = (
    "LIMIT = 10\n"
    "\n"
    "\n"
    "def allowed(role):\n"
    "    return role == 'Clerk'\n"
    "\n"
    "\n"
    "def list_items(role):\n"
    "    if allowed(role):\n"
    "        return 200\n"
    "    return 403\n"
)
# A new branch for a role no planned request uses.
BRANCHED = (
    "LIMIT = 10\n"
    "\n"
    "\n"
    "def list_items(role):\n"
    "    if role == 'Clerk':\n"
    "        return 200\n"
    "    if role == 'Auditor':\n"
    "        return 200\n"
    "    return 403\n"
)
# The lines that run when the app is imported and list_items is called as Clerk and as Reader.
RAN_BEFORE = [1, 4, 5, 6, 7]
RAN_REFACTORED = [1, 4, 5, 8, 9, 10, 11]
RAN_BRANCHED = [1, 4, 5, 6, 7, 9]  # line 8 needs an Auditor


def git_diff(path: str, before: str | None, after: str | None) -> str:
    old = f"a/{path}" if before is not None else "/dev/null"
    new = f"b/{path}" if after is not None else "/dev/null"
    body = difflib.unified_diff(
        (before or "").splitlines(keepends=True), (after or "").splitlines(keepends=True), old, new,
    )
    return f"diff --git a/{path} b/{path}\n" + "".join(body)


def lines_record(version: str, files: dict) -> dict:
    return {"type": "lines", "format": 1, "label": version, "source_dir": "src", "files": files}


def make(root: Path, changes: dict, ran: dict, *, finished: bool = True, diff: str | None = None) -> Path:
    """A bundle: `changes` maps a path to its (before, after) text, None where the file is absent.

    `ran` maps a version to the lines its run recorded ({path: [lines]}), or None for no lines file.
    """
    for path, texts in changes.items():
        for version, text in zip(("before", "after"), texts):
            if text is not None:
                write(root / version / path, text)
    write(root / "change.diff", diff if diff is not None else "".join(git_diff(p, *t) for p, t in changes.items()))
    for version, files in ran.items():
        if files is not None:
            write(root / "observe" / version / "lines.json", json.dumps(lines_record(version, files)) + "\n")
    processes = [
        {"version": version, "mode": "run", "order": order, "outcome": "finished" if finished else "timeout"}
        for version in ("before", "after") for order in ("planned", "reversed", "shuffled")
    ]
    write(root / "observe" / "investigation.json", json.dumps({"type": "investigation", "processes": processes}))
    return root


def refactor(root: Path) -> Path:
    return make(root, {APP: (BEFORE, REFACTORED)}, {"before": {APP: RAN_BEFORE}, "after": {APP: RAN_REFACTORED}})


def branch(root: Path) -> Path:
    return make(root, {APP: (BEFORE, BRANCHED)}, {"before": {APP: RAN_BEFORE}, "after": {APP: RAN_BRANCHED}})


def entry(coverage: dict, path: str) -> dict:
    found = [f for f in coverage["files"] if f["path"] == path]
    assert len(found) == 1, coverage["files"]
    return found[0]


# --- Reading the diff and the source ---------------------------------------------


def test_a_diff_is_read_into_the_removed_and_added_line_numbers_of_each_file():
    diff = (
        "diff --git a/src/a.py b/src/a.py\n"
        "index 1111111..2222222 100644\n"
        "--- a/src/a.py\n+++ b/src/a.py\n"
        "@@ -2,3 +2,3 @@ def f():\n"
        " keep\n-old\n+new\n keep\n"
        "@@ -10 +10,2 @@\n"
        "-last\n"
        "\\ No newline at end of file\n"  # the old file ended without one
        "+last\n+added\n"
        "diff --git a/src/new.py b/src/new.py\n"
        "new file mode 100644\n"
        "--- /dev/null\n+++ b/src/new.py\n"
        "@@ -0,0 +1,2 @@\n+x = 1\n+y = 2\n"
        "diff --git a/src/gone.py b/src/gone.py\n"
        "deleted file mode 100644\n"
        "--- a/src/gone.py\n+++ /dev/null\n"
        "@@ -1 +0,0 @@\n-z = 3\n"
        "diff --git a/src/logo.png b/src/logo.png\n"
        "Binary files a/src/logo.png and b/src/logo.png differ\n"
    )
    assert changed_coverage.parse_diff(diff) == [
        {"old": "src/a.py", "new": "src/a.py", "removed": [3, 10], "added": [3, 10, 11], "binary": False},
        {"old": None, "new": "src/new.py", "removed": [], "added": [1, 2], "binary": False},
        {"old": "src/gone.py", "new": None, "removed": [1], "added": [], "binary": False},
        {"old": "src/logo.png", "new": "src/logo.png", "removed": [], "added": [], "binary": True},
    ]


def test_executable_lines_leave_out_blank_lines_comments_and_line_zero():
    text = "# a comment\n\nX = 1\n\ndef f(a):\n    # inside\n    return a\n"
    assert changed_coverage.executable_lines(text, "x.py") == {3, 5, 7}


# --- case-003 and case-008: nothing differs, for two different reasons -------------


def test_a_refactor_whose_changed_lines_all_ran_allows_no_change(tmp_path):
    coverage = changed_coverage.measure(refactor(tmp_path))
    assert (coverage["status"], coverage["result"], coverage["reasons"]) == ("complete", "all_reached", [])
    after = entry(coverage, "after/src/shop/app.py")
    assert after["changed"] == [4, 5, 9] and after["unreached"] == []
    assert entry(coverage, "before/src/shop/app.py")["changed"] == [5]
    assert coverage["totals"] == {"changed": 4, "reached": 4, "unreached": 0}
    assert changed_coverage.no_change_blockers(coverage) == []
    assert changed_coverage.classification_when_nothing_differs(coverage) == ("no_change_detected", [])


def test_an_added_branch_that_no_request_reached_requires_clarification(tmp_path):
    coverage = changed_coverage.measure(branch(tmp_path))
    assert (coverage["status"], coverage["result"]) == ("complete", "some_unreached")
    after = entry(coverage, "after/src/shop/app.py")
    assert (after["changed"], after["reached"], after["unreached"]) == ([7, 8], [7], [8])
    classification, reasons = changed_coverage.classification_when_nothing_differs(coverage)
    assert classification == "needs_clarification"
    assert len(reasons) == 1 and "after/src/shop/app.py" in reasons[0] and "8" in reasons[0]


def test_a_removed_line_is_checked_against_the_before_run(tmp_path):
    # Lines 5 and 6 of the before version are removed. The before run never reached line 6.
    removed = BEFORE.replace("    if role == 'Clerk':\n        return 200\n", "")
    root = make(tmp_path, {APP: (BEFORE, removed)}, {"before": {APP: [1, 4, 5, 7]}, "after": {APP: [1, 4, 5]}})
    coverage = changed_coverage.measure(root)
    before = entry(coverage, "before/src/shop/app.py")
    assert (before["changed"], before["reached"], before["unreached"]) == ([5, 6], [5], [6])
    assert changed_coverage.classification_when_nothing_differs(coverage)[0] == "needs_clarification"


def test_a_new_file_that_never_ran_has_every_line_unreached(tmp_path):
    extra = "def audit():\n    return 'audited'\n"
    root = make(tmp_path, {"src/shop/audit.py": (None, extra)}, {"before": None, "after": {APP: RAN_BEFORE}})
    coverage = changed_coverage.measure(root)
    assert coverage["status"] == "complete"
    assert entry(coverage, "after/src/shop/audit.py")["unreached"] == [1, 2]


def test_a_version_with_no_changed_lines_to_measure_needs_no_lines_file(tmp_path):
    extra = "def audit():\n    return 'audited'\n"
    root = make(tmp_path, {"src/shop/audit.py": (None, extra)}, {"before": None, "after": {"src/shop/audit.py": [1, 2]}})
    coverage = changed_coverage.measure(root)
    assert (coverage["status"], coverage["result"]) == ("complete", "all_reached")


def test_a_changed_line_inside_a_longer_statement_counts_as_that_statement(tmp_path):
    # Python folds the tuple into one constant, so line 4 holds no code of its own.
    # A changed role there is a change to the statement on line 2, which never ran.
    before = "def check(role):\n    return role in (\n        'Clerk',\n        'Admin',\n    )\n"
    after = before.replace("'Admin'", "'Auditor'")
    assert 4 not in changed_coverage.executable_lines(after, "x.py")
    root = make(tmp_path, {APP: (before, after)}, {"before": {APP: [1]}, "after": {APP: [1]}})
    coverage = changed_coverage.measure(root)
    for version in ("before", "after"):
        item = entry(coverage, f"{version}/src/shop/app.py")
        assert (item["changed"], item["unreached"]) == ([2], [2])
    assert changed_coverage.classification_when_nothing_differs(coverage)[0] == "needs_clarification"


def test_a_changed_line_in_a_multi_line_header_counts_as_that_statement(tmp_path):
    before = "def check(role):\n    if role in (\n        'Clerk',\n    ):\n        return 200\n    return 403\n"
    after = before.replace("'Clerk'", "'Auditor'")
    root = make(tmp_path, {APP: (before, after)}, {"before": {APP: [1, 2, 5]}, "after": {APP: [1, 2, 6]}})
    coverage = changed_coverage.measure(root)
    assert entry(coverage, "after/src/shop/app.py")["changed"] == [2]
    assert coverage["result"] == "all_reached"


def test_a_comment_only_change_has_no_executable_changed_lines(tmp_path):
    after = BEFORE.replace("    return 403\n", "    # Everyone else is refused.\n    return 403\n")
    root = make(tmp_path, {APP: (BEFORE, after)}, {"before": {APP: RAN_BEFORE}, "after": {APP: [1, 4, 5, 6, 8]}})
    coverage = changed_coverage.measure(root)
    assert (coverage["status"], coverage["result"]) == ("complete", "no_executable_changes")
    assert coverage["totals"] == {"changed": 0, "reached": 0, "unreached": 0}
    assert changed_coverage.no_change_blockers(coverage) == []


# --- What makes coverage incomplete, and so never "no change" ------------------------


def test_a_missing_lines_file_makes_coverage_incomplete(tmp_path):
    root = make(tmp_path, {APP: (BEFORE, REFACTORED)}, {"before": {APP: RAN_BEFORE}, "after": None})
    coverage = changed_coverage.measure(root)
    assert coverage["status"] == "incomplete"
    assert any("observe/after/lines.json" in reason for reason in coverage["reasons"])
    classification, reasons = changed_coverage.classification_when_nothing_differs(coverage)
    assert classification == "needs_clarification" and reasons


def test_a_lines_file_from_a_run_that_did_not_finish_is_not_trusted(tmp_path):
    root = make(tmp_path, {APP: (BEFORE, REFACTORED)},
                {"before": {APP: RAN_BEFORE}, "after": {APP: RAN_REFACTORED}}, finished=False)
    coverage = changed_coverage.measure(root)
    assert coverage["status"] == "incomplete"
    assert any("planned run" in reason for reason in coverage["reasons"])


@pytest.mark.parametrize("content", [
    "not json\n",
    json.dumps(["a list"]),
    json.dumps(lines_record("before", {APP: RAN_REFACTORED})),  # the other version's label
    json.dumps({**lines_record("after", {APP: RAN_REFACTORED}), "type": "observation"}),
    json.dumps(lines_record("after", {APP: ["4"]})),
    json.dumps(lines_record("after", {APP: [True]})),
    json.dumps(lines_record("after", [APP])),
], ids=["not json", "not an object", "wrong label", "wrong type", "text line", "boolean line", "files a list"])
def test_a_malformed_lines_file_makes_coverage_incomplete(tmp_path, content):
    root = refactor(tmp_path)
    write(root / "observe" / "after" / "lines.json", content)
    coverage = changed_coverage.measure(root)
    assert coverage["status"] == "incomplete"
    assert any("observe/after/lines.json" in reason for reason in coverage["reasons"])


def test_a_changed_application_file_that_is_not_python_is_not_measured_and_makes_coverage_incomplete(tmp_path):
    seed = ('{"items": []}\n', '{"items": [{"id": "itm-9"}]}\n')
    root = make(tmp_path, {APP: (BEFORE, REFACTORED), "src/shop/data/seed.json": seed},
                {"before": {APP: RAN_BEFORE}, "after": {APP: RAN_REFACTORED}})
    coverage = changed_coverage.measure(root)
    assert coverage["status"] == "incomplete"
    assert [item["path"] for item in coverage["not_measured"]] == ["src/shop/data/seed.json"]
    assert any("src/shop/data/seed.json" in reason for reason in coverage["reasons"])


def test_a_binary_application_file_makes_coverage_incomplete(tmp_path):
    diff = git_diff(APP, BEFORE, REFACTORED) + (
        "diff --git a/src/shop/logo.png b/src/shop/logo.png\n"
        "Binary files a/src/shop/logo.png and b/src/shop/logo.png differ\n"
    )
    root = make(tmp_path, {APP: (BEFORE, REFACTORED)},
                {"before": {APP: RAN_BEFORE}, "after": {APP: RAN_REFACTORED}}, diff=diff)
    coverage = changed_coverage.measure(root)
    assert coverage["status"] == "incomplete"
    assert [item["path"] for item in coverage["not_measured"]] == ["src/shop/logo.png"]


def test_a_renamed_application_file_makes_coverage_incomplete(tmp_path):
    diff = git_diff(APP, BEFORE, REFACTORED) + (
        "diff --git a/src/shop/old.py b/src/shop/new.py\n"
        "similarity index 100%\nrename from src/shop/old.py\nrename to src/shop/new.py\n"
    )
    root = make(tmp_path, {APP: (BEFORE, REFACTORED)},
                {"before": {APP: RAN_BEFORE}, "after": {APP: RAN_REFACTORED}}, diff=diff)
    coverage = changed_coverage.measure(root)
    assert coverage["status"] == "incomplete"
    assert [item["path"] for item in coverage["not_measured"]] == ["src/shop/new.py"]


def test_a_file_name_git_quoted_makes_coverage_incomplete(tmp_path):
    # git quotes a name with unusual characters, so it no longer starts with the source folder.
    diff = git_diff(APP, BEFORE, REFACTORED) + (
        'diff --git "a/src/shop/na\\303\\257ve.py" "b/src/shop/na\\303\\257ve.py"\n'
        '--- "a/src/shop/na\\303\\257ve.py"\n+++ "b/src/shop/na\\303\\257ve.py"\n'
        "@@ -1 +1 @@\n-x = 1\n+x = 2\n"
    )
    root = make(tmp_path, {APP: (BEFORE, REFACTORED)},
                {"before": {APP: RAN_BEFORE}, "after": {APP: RAN_REFACTORED}}, diff=diff)
    coverage = changed_coverage.measure(root)
    assert coverage["status"] == "incomplete"
    assert len(coverage["not_measured"]) == 1


def test_a_python_file_git_calls_binary_makes_coverage_incomplete(tmp_path):
    # git shows no lines for a file it takes as binary, such as one holding a NUL byte.
    diff = git_diff(APP, BEFORE, REFACTORED) + (
        "diff --git a/src/shop/packed.py b/src/shop/packed.py\n"
        "Binary files a/src/shop/packed.py and b/src/shop/packed.py differ\n"
    )
    root = make(tmp_path, {APP: (BEFORE, REFACTORED)},
                {"before": {APP: RAN_BEFORE}, "after": {APP: RAN_REFACTORED}}, diff=diff)
    coverage = changed_coverage.measure(root)
    assert coverage["status"] == "incomplete"
    assert [item["path"] for item in coverage["not_measured"]] == ["src/shop/packed.py"]


def test_changes_outside_the_source_folder_are_listed_but_do_not_block(tmp_path):
    root = make(tmp_path, {
        APP: (BEFORE, REFACTORED),
        "docs/items.md": ("# Items\n", "# Items\n\nOnly clerks.\n"),
        "tests/test_app.py": ("def test_a():\n    pass\n", "def test_a():\n    assert True\n"),
    }, {"before": {APP: RAN_BEFORE}, "after": {APP: RAN_REFACTORED}})
    coverage = changed_coverage.measure(root)
    assert (coverage["status"], coverage["reasons"]) == ("complete", [])
    assert [item["path"] for item in coverage["not_measured"]] == ["docs/items.md", "tests/test_app.py"]
    assert changed_coverage.no_change_blockers(coverage) == []


def test_source_that_does_not_compile_makes_coverage_incomplete(tmp_path):
    broken = REFACTORED.replace("def allowed(role):", "def allowed(role)")
    root = make(tmp_path, {APP: (BEFORE, broken)}, {"before": {APP: RAN_BEFORE}, "after": {APP: RAN_REFACTORED}})
    coverage = changed_coverage.measure(root)
    assert coverage["status"] == "incomplete"
    assert any("after/src/shop/app.py" in reason for reason in coverage["reasons"])


def test_a_changed_source_file_missing_from_its_version_makes_coverage_incomplete(tmp_path):
    root = refactor(tmp_path)
    (root / "after" / APP).unlink()
    coverage = changed_coverage.measure(root)
    assert coverage["status"] == "incomplete"
    assert any("after/src/shop/app.py" in reason for reason in coverage["reasons"])


def test_a_missing_diff_makes_coverage_incomplete(tmp_path):
    root = refactor(tmp_path)
    (root / "change.diff").unlink()
    coverage = changed_coverage.measure(root)
    assert coverage["status"] == "incomplete"
    assert any("change.diff" in reason for reason in coverage["reasons"])


@pytest.mark.parametrize("coverage", [
    None, [], {}, {"type": "lines"},
    {"type": "changed_line_coverage", "status": "complete"},  # no files
    {"type": "changed_line_coverage", "status": "complete", "files": [{"path": "x", "unreached": {}}]},
    {"type": "changed_line_coverage", "status": "complete",
     "files": [{"path": "x", "changed": [1], "reached": None, "unreached": None}]},
], ids=["missing", "a list", "empty", "wrong type", "no files", "malformed file", "not known which ran"])
def test_a_missing_or_malformed_coverage_record_blocks_no_change(coverage):
    assert changed_coverage.no_change_blockers(coverage)
    assert changed_coverage.classification_when_nothing_differs(coverage)[0] == "needs_clarification"


def test_an_incomplete_record_blocks_no_change_even_with_no_unreached_line(tmp_path):
    coverage = changed_coverage.measure(refactor(tmp_path))
    coverage["status"], coverage["reasons"] = "incomplete", ["a made-up reason"]
    blockers = changed_coverage.no_change_blockers(coverage)
    assert blockers and "a made-up reason" in blockers[0]


def test_unreached_lines_block_even_if_the_totals_say_otherwise(tmp_path):
    coverage = changed_coverage.measure(branch(tmp_path))
    coverage["totals"]["unreached"] = 0
    coverage["result"] = "all_reached"
    assert changed_coverage.no_change_blockers(coverage)


# --- The record ---------------------------------------------------------------------


def test_every_changed_line_is_named_as_a_citation_that_resolves(tmp_path):
    root = branch(tmp_path)
    coverage = changed_coverage.measure(root)
    for item in coverage["files"]:
        lines = (root / item["path"]).read_text(encoding="utf-8").splitlines()
        for number in item["changed"]:
            citation = Citation(path=item["path"], start_line=number, end_line=number, quote=lines[number - 1].strip())
            assert citation_problem(citation, root) is None


def test_the_record_states_its_limits(tmp_path):
    coverage = changed_coverage.measure(refactor(tmp_path))
    text = " ".join(coverage["limitations"])
    for words in ("not proof", "import", "branch", "planned"):
        assert words in text


def test_main_writes_coverage_json_and_exits_0_when_complete(tmp_path, capsys):
    root = refactor(tmp_path)
    assert changed_coverage.main(["--bundle", str(root)]) == 0
    written = (root / "coverage.json").read_bytes()
    assert json.loads(written) == changed_coverage.measure(root)
    assert written.endswith(b"\n") and b"\r" not in written
    assert str(tmp_path).encode() not in written and str(tmp_path).replace("\\", "/").encode() not in written
    assert json.loads(capsys.readouterr().out)["status"] == "complete"
    assert changed_coverage.main(["--bundle", str(root)]) == 0
    assert (root / "coverage.json").read_bytes() == written


def test_main_exits_1_when_incomplete_and_2_without_a_bundle(tmp_path):
    root = make(tmp_path, {APP: (BEFORE, REFACTORED)}, {"before": None, "after": None})
    assert changed_coverage.main(["--bundle", str(root)]) == 1
    assert json.loads((root / "coverage.json").read_text(encoding="utf-8"))["status"] == "incomplete"
    assert changed_coverage.main(["--bundle", str(tmp_path / "missing")]) == 2
    assert not (tmp_path / "missing").exists()
