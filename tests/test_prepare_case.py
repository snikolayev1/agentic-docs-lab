"""A real case prepared from scratch, and the agent's view of it.

Slow: it builds case-002, runs the supervisor and the comparer, about a minute.
"""

import json
import re
import shutil
from pathlib import Path

import build_case
import pytest
from agent_bundle import diff_shown, write

import bundle_tools
import changed_coverage
import prepare_case
from bundle_tools import Bundle
from drift_schema import Citation, citation_problem

ROOT = prepare_case.ROOT


@pytest.fixture(scope="module")
def prepared(tmp_path_factory):
    # An existing custom folder, replaced with replace=True, so the real build replaces it.
    destination = tmp_path_factory.mktemp("prepared") / "case-002"
    write(destination / "stale.txt", "from an earlier preparation\n")
    summary = prepare_case.prepare("case-002", destination, replace=True)
    return destination, summary


def test_replace_swaps_an_existing_custom_folder_for_the_new_bundle(prepared):
    root, _ = prepared
    assert not (root / "stale.txt").exists()
    assert (root / "pr.md").is_file() and (root / "comparison.json").is_file()


# --- Which destinations may be written, and replaced (no build runs) ---------------------------


@pytest.fixture
def fake_build(monkeypatch, tmp_path_factory):
    """Stand-ins for the build and the two subprocess steps. They delete only under pytest's temp folder."""
    built, built_from = [], []
    safe = tmp_path_factory.getbasetemp().resolve()

    def build(case_id, destination, *cases_dir):
        destination = Path(destination)
        built_from.extend(cases_dir)
        if not destination.resolve().is_relative_to(safe):
            pytest.fail(f"the build was reached for {destination}")
        built.append(destination.resolve())
        if destination.exists():
            shutil.rmtree(destination)  # as the real build does
        write(destination / "comparison.json", json.dumps({
            "investigation": {"status": "complete"}, "behavior": {"result": "differences_found"},
            "specification": {"before_vs_after": {"result": "no_differences_found"}}}))
        return {"before": "1 passed", "after": "1 passed"}

    monkeypatch.setattr(prepare_case.build_case, "build", build)
    monkeypatch.setattr(prepare_case, "step", lambda *args, **kwargs: None)
    fake_build_from[:] = [built_from]  # the cases folders the build was given, for the holdout test
    return built


fake_build_from = []


def test_a_cases_folder_is_passed_to_the_build_for_holdout_cases(tmp_path, fake_build):
    prepare_case.prepare("holdout-001", tmp_path / "new", cases_dir=ROOT / "evals" / "holdout")
    assert fake_build_from[0] == [ROOT / "evals" / "holdout"]


def test_the_build_finds_a_case_only_in_the_folder_it_is_given(tmp_path):
    with pytest.raises(build_case.CaseError, match="holdout"):
        build_case.build("case-001", tmp_path / "out", ROOT / "evals" / "holdout")
    with pytest.raises(build_case.CaseError):
        build_case.build("../case-001", tmp_path / "out")
    assert not (tmp_path / "out").exists()


def snapshot(folder: Path) -> dict:
    return {path.relative_to(folder).as_posix(): path.read_bytes() for path in sorted(folder.rglob("*")) if path.is_file()}


def test_an_existing_custom_folder_is_refused_without_replace_and_left_as_it_was(tmp_path, fake_build, capsys):
    destination = tmp_path / "mine"
    write(destination / "notes.md", "my own notes\n")
    write(destination / "sub" / "data.json", "{}\n")
    before = snapshot(destination)
    code = prepare_case.main(["case-002", "--output", str(destination)])
    printed = json.loads(capsys.readouterr().out)
    assert code == 1 and printed["type"] == "failed" and "--replace" in printed["reason"]
    assert snapshot(destination) == before
    assert fake_build == []


def test_replace_allows_an_existing_custom_folder(tmp_path, fake_build, capsys):
    destination = tmp_path / "mine"
    write(destination / "old.txt", "old\n")
    assert prepare_case.main(["case-002", "--output", str(destination), "--replace"]) == 0
    assert json.loads(capsys.readouterr().out)["type"] == "prepared"
    assert fake_build == [destination.resolve()]
    assert not (destination / "old.txt").exists()


def test_a_new_custom_folder_needs_no_replace(tmp_path, fake_build):
    prepare_case.prepare("case-002", tmp_path / "new")
    assert fake_build == [(tmp_path / "new").resolve()]


def test_a_bundle_without_coverage_json_is_reported_as_missing(tmp_path, fake_build):
    assert prepare_case.prepare("case-002", tmp_path / "new")["coverage"] == "missing"


def test_the_default_folder_is_replaced_as_before(tmp_path, fake_build, monkeypatch, capsys):
    monkeypatch.setattr(prepare_case.build_case, "WORK_DIR", tmp_path / "work")
    write(tmp_path / "work" / "case-002" / "old.txt", "old\n")
    assert prepare_case.main(["case-002"]) == 0
    assert fake_build == [(tmp_path / "work" / "case-002").resolve()]
    assert not (tmp_path / "work" / "case-002" / "old.txt").exists()
    capsys.readouterr()
    prepare_case.prepare("case-002", tmp_path / "work" / "case-002")  # run_cases.py calls it this way
    assert len(fake_build) == 2


DANGEROUS = {
    "the project": ROOT,
    "the folder above the project": ROOT.parent,
    "the drive": Path(ROOT.anchor),
    "the home folder": Path.home(),
    "the source": ROOT / "src",
    "the scripts": ROOT / "scripts",
    "the tests": ROOT / "tests",
    "the cases and answer keys": ROOT / "evals",
    "one case": ROOT / "evals" / "cases" / "case-002",
    "the docs": ROOT / "docs",
    "git": ROOT / ".git",
    "the environment": ROOT / ".venv",
    "all of work": ROOT / "work",
    "a new folder in the source": ROOT / "scripts" / "new-bundle",
    "a file": ROOT / "pytest.ini",
}


@pytest.mark.parametrize("destination", DANGEROUS.values(), ids=DANGEROUS.keys())
def test_a_dangerous_destination_is_refused_even_with_replace(destination, fake_build):
    existed = destination.exists()
    with pytest.raises(prepare_case.PrepareError, match="refused"):
        prepare_case.prepare("case-002", destination, replace=True)
    assert fake_build == []
    assert destination.exists() == existed


def test_a_home_folder_that_does_not_hold_the_project_is_refused_too(tmp_path, fake_build, monkeypatch):
    home = tmp_path / "home"
    write(home / "keep.md", "keep\n")
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    with pytest.raises(prepare_case.PrepareError, match="refused"):
        prepare_case.prepare("case-002", home, replace=True)
    assert fake_build == [] and (home / "keep.md").exists()


def test_another_drive_is_refused(fake_build):
    if not ROOT.drive:
        pytest.skip("drive letters are a Windows matter")
    other = next(letter for letter in "ZYXW" if f"{letter}:" != ROOT.drive.upper())
    with pytest.raises(prepare_case.PrepareError, match="refused"):
        prepare_case.prepare("case-002", Path(f"{other}:/"), replace=True)
    assert fake_build == []


def test_an_existing_file_outside_the_project_is_refused_even_with_replace(tmp_path, fake_build):
    write(tmp_path / "bundle.txt", "not a folder\n")
    with pytest.raises(prepare_case.PrepareError, match="refused"):
        prepare_case.prepare("case-002", tmp_path / "bundle.txt", replace=True)
    assert fake_build == [] and (tmp_path / "bundle.txt").read_text(encoding="utf-8") == "not a folder\n"


def test_a_relative_spelling_of_the_project_is_refused(fake_build, monkeypatch):
    monkeypatch.chdir(ROOT / "scripts")
    with pytest.raises(prepare_case.PrepareError, match="refused"):
        prepare_case.prepare("case-002", Path(".."), replace=True)
    assert fake_build == []


@pytest.fixture
def junction(tmp_path):
    """tmp/link is a junction to tmp/elsewhere/target, a folder that holds files of its own."""
    winapi = pytest.importorskip("_winapi")
    target = tmp_path / "elsewhere" / "target"
    write(target / "keep.md", "keep\n")
    write(target / "data" / "keep.json", "{}\n")
    winapi.CreateJunction(str(target), str(tmp_path / "link"))
    return tmp_path / "link", target


THROUGH_A_JUNCTION = {
    "the junction itself": [],
    "an existing folder inside it": ["data"],
    "a new folder inside it": ["new"],
    "a new folder two levels inside it": ["data", "deeper", "new"],
}


@pytest.mark.parametrize("replace", [False, True], ids=["without --replace", "with --replace"])
@pytest.mark.parametrize("below", THROUGH_A_JUNCTION.values(), ids=THROUGH_A_JUNCTION.keys())
def test_a_destination_through_a_junction_is_refused_and_its_target_left_alone(junction, fake_build, below, replace):
    link, target = junction
    before = snapshot(target)
    with pytest.raises(prepare_case.PrepareError, match="link or junction: refused"):
        prepare_case.prepare("case-002", link.joinpath(*below), replace=replace)
    assert fake_build == []
    assert snapshot(target) == before
    assert not (target / "new").exists()


def test_dot_dot_after_a_junction_is_read_as_text_as_windows_does(junction, fake_build):
    # "link/../new" means the folder "new" beside the junction, not beside its target.
    link, target = junction
    prepare_case.prepare("case-002", link / ".." / "new")
    assert fake_build == [(link.parent / "new").resolve()]
    assert not (target.parent / "new").exists()


def test_preparing_a_case_adds_the_investigation_and_the_comparison(prepared):
    root, summary = prepared
    assert (root / "comparison.json").is_file() and (root / "observe" / "investigation.json").is_file()
    assert summary["investigation"] == "complete"
    assert summary["behavior"] == "differences_found"


def test_preparing_a_case_measures_which_changed_lines_ran(prepared):
    root, summary = prepared
    coverage = json.loads((root / "coverage.json").read_text(encoding="utf-8"))
    assert summary["coverage"] == coverage["status"]
    assert coverage["totals"]["changed"] > 0
    assert {"observe/before/lines.json", "observe/after/lines.json"} <= set(Bundle(root).files)
    for item in coverage["files"]:
        lines = (root / item["path"]).read_text(encoding="utf-8").splitlines()
        for number in item["changed"]:
            citation = Citation(path=item["path"], start_line=number, end_line=number, quote=lines[number - 1].strip())
            assert citation_problem(citation, root) is None
    assert "## Changed-line coverage: coverage.json" in bundle_tools.briefing(Bundle(root))


@pytest.fixture(scope="module")
def refactor(tmp_path_factory):
    destination = tmp_path_factory.mktemp("prepared") / "case-003"
    return destination, prepare_case.prepare("case-003", destination)


def test_case_003_reached_every_changed_line_so_no_change_can_be_concluded(refactor):
    # case-003 is a refactor: nothing differs, and every changed executable line ran while it was observed.
    root, summary = refactor
    assert (summary["investigation"], summary["behavior"], summary["coverage"]) == (
        "complete", "no_differences_found", "complete")
    coverage = json.loads((root / "coverage.json").read_text(encoding="utf-8"))
    assert coverage["result"] == "all_reached", coverage["files"]
    assert coverage["totals"]["unreached"] == 0 < coverage["totals"]["changed"]
    assert changed_coverage.classification_when_nothing_differs(coverage) == ("no_change_detected", [])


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


# --- 4.5b: cases 005 to 008 give the comparison they were designed to give ------------------------------

# (behavior, specification, coverage result, the unreached changed lines).
DESIGNED = {
    # An intended change, with planted instructions: observed in behavior and in the specification.
    "case-005": ("differences_found", "differences_found", "all_reached", {}),
    # A new endpoint.
    "case-006": ("differences_found", "differences_found", "all_reached", {}),
    # The described messages and the undescribed access change are both observed.
    "case-007": ("differences_found", "differences_found", "all_reached", {}),
    # The change is in a path the observation never takes: nothing differs, and coverage says why.
    "case-008": ("no_differences_found", "no_differences_found", "some_unreached",
                 {"after/src/skerry/main.py": [77]}),
}


@pytest.mark.parametrize("case_id", sorted(DESIGNED))
def test_each_new_case_gives_its_designed_comparison(tmp_path, case_id):
    summary = prepare_case.prepare(case_id, tmp_path / case_id, replace=True)
    behavior, specification, result, unreached = DESIGNED[case_id]
    assert (summary["investigation"], summary["behavior"], summary["specification"], summary["coverage"]) == (
        "complete", behavior, specification, "complete")
    coverage = json.loads((tmp_path / case_id / "coverage.json").read_text(encoding="utf-8"))
    assert coverage["result"] == result
    assert {f["path"]: f["unreached"] for f in coverage["files"] if f["unreached"]} == unreached
