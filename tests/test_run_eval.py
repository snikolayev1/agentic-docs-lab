"""The evaluation harness: layout, manifest, trials, resume, budget, splits, scoring and export.

No test here calls the Claude API. Methods are stand-ins, and the one test of
the real agent method drives it with a scripted client. Each test works in a
small Git repository of its own, holding copies of the files the manifest
hashes, so the clean-tree check and the commit are real.
"""

import hashlib
import json
import os
import platform
import shutil
import subprocess
from pathlib import Path

import pytest
from agent_bundle import good_report, make_bundle, write
from test_investigate import FakeClient, reply, submit, text

import investigate
import run_eval
from run_eval import Harness, Method, Refused

ROOT = Path(__file__).resolve().parents[1]
API_KEY = "sk-ant-harness-test-key-never-written"
SHOP_KEY = {
    "classification": "intended_change", "summary": "Reading items now needs the Clerk role.", "question": None,
    "required": [{"claim": "The docs say any reader can list items.",
                  "locations": [{"path": "after/docs/items.md", "start_line": 5, "end_line": 5,
                                 "quote": "**Access:** any reader."}],
                  "evidence": [{"path": "after/src/shop/app.py", "start_line": 1, "end_line": 1,
                                "quote": "ALLOWED = ['Clerk']"}]}],
    "optional": [],
}
COMPLETE_COVERAGE = {
    "type": "changed_line_coverage", "format": 1, "status": "complete", "reasons": [], "result": "all_reached",
    "source_dir": "src", "totals": {"changed": 1, "reached": 1, "unreached": 0},
    "files": [{"path": "after/src/shop/app.py", "version": "after", "changed": [1], "reached": [1], "unreached": []}],
    "not_measured": [], "limitations": [],
}


def git(root: Path, *arguments) -> str:
    done = subprocess.run(["git", "-C", str(root), *arguments], capture_output=True, text=True, check=True)
    return done.stdout.strip()


@pytest.fixture
def project(tmp_path) -> Path:
    """A committed project with the hashed files, two development cases and one holdout case."""
    root = tmp_path / "project"
    for name in run_eval.hashed_files(ROOT) + [".gitignore"]:
        write(root / name, (ROOT / name).read_text(encoding="utf-8"))
    for split, case in (("cases", "case-001"), ("cases", "case-002"), ("holdout", "holdout-001")):
        write(root / "evals" / split / case / "case.json", '{"base_commit": "0000000"}\n')
        write(root / "evals" / split / case / "answer.json", json.dumps(SHOP_KEY, indent=2) + "\n")
    git(root, "init", "-q")
    git(root, "config", "user.email", "test@example.invalid")
    git(root, "config", "user.name", "Test")
    git(root, "add", "-A")
    git(root, "commit", "-q", "-m", "start")
    return root


class Prepared:
    """A stand-in for prepare_case: writes the shop bundle and a complete coverage.json.

    `edit` may change the comparison, `coverage` may replace coverage.json (False: none), and `extra` adds files.
    """

    def __init__(self, coverage=True, edit=None, extra=None):
        self.calls = []
        self.coverage = coverage
        self.edit = edit
        self.extra = extra or {}

    def __call__(self, case_id, destination, cases_dir):
        self.calls.append((case_id, Path(cases_dir).name))
        make_bundle(Path(destination), edit_comparison=self.edit)
        if self.coverage:
            coverage = COMPLETE_COVERAGE if self.coverage is True else self.coverage
            write(Path(destination) / "coverage.json", json.dumps(coverage) + "\n")
        for name, content in self.extra.items():
            write(Path(destination) / name, content)


def fake(name="agent", *, cost=0.5, paid=True, check_rules=False, report=None, fail=None, secret=None, leak=False,
         status="report_accepted", trace=None):
    calls = []

    def run(bundle: Path, output: Path):
        calls.append((bundle.name, output.parent.name, output.name))
        output.mkdir(parents=True, exist_ok=True)
        if fail:
            raise fail
        record = {"type": "fake_run", "status": status, "reason": None,
                  "report_attempts": [{"accepted": status == "report_accepted", "problems": []}], "turns": 1,
                  "usage": {"input": 10, "output": 5, "cache_write": 0, "cache_read": 0}, "cost_usd": cost}
        write(output / "run.json", json.dumps(record) + "\n")
        if trace is not None:
            write(output / "trace.jsonl", trace)
        if status != "report_accepted":
            return
        written = report or good_report()
        if leak:
            written = {**written, "summary": f"the key is {secret}"}
        write(output / "report.json", json.dumps(written) + "\n")

    method = Method(name=name, run=run, paid=paid, max_cost_usd=2.0 if paid else 0.0, check_rules=check_rules,
                    config={"model": "fake-model", "effort": "high"}, secrets=(secret,) if secret else ())
    method.calls = calls
    return method


def harness(project, *methods, prepare=None, budget=40.0):
    # Paid execution is off by default until 4.2. These tests turn it on to check the logic with stand-ins
    # that cost nothing; test_paid_methods_are_refused_until_milestone_4_2_enables_them checks the default.
    return Harness(root=project, methods={m.name: m for m in methods}, prepare=prepare or Prepared(), budget=budget,
                   paid_execution=True)


def evaluation_dir(project, split="development", name="dev-1") -> Path:
    return project / "work" / "evaluations" / split / name


def trial_dirs(folder: Path) -> list[str]:
    return sorted(p.relative_to(folder / "trials").as_posix() for p in (folder / "trials").glob("*/*/trial-*"))


def every_file_text(folder: Path) -> str:
    return "".join(p.read_text(encoding="utf-8", errors="replace") for p in folder.rglob("*") if p.is_file())


# --- Layout and trials -----------------------------------------------------------------------


def test_a_run_prepares_each_case_and_writes_one_folder_per_trial(project):
    agent, prepare = fake(), Prepared()
    result = harness(project, agent, prepare=prepare).run("development", "dev-1", ["agent"], ["case-001", "case-002"], 3)
    folder = evaluation_dir(project)
    assert result["status"] == "finished" and result["ran"] == 6
    assert prepare.calls == [("case-001", "cases"), ("case-002", "cases")]
    assert (folder / "manifest.json").is_file()
    assert {p.name for p in (folder / "bundles").iterdir()} == {"case-001", "case-002"}
    assert trial_dirs(folder) == [f"agent/{case}/trial-{n}" for case in ("case-001", "case-002") for n in (1, 2, 3)]
    trial = json.loads((folder / "trials/agent/case-001/trial-2/trial.json").read_text(encoding="utf-8"))
    assert {k: trial[k] for k in ("split", "method", "case", "trial", "status")} == {
        "split": "development", "method": "agent", "case": "case-001", "trial": 2, "status": "finished"}
    assert trial["wall_seconds"] >= 0 and trial["bundle_sha256"] and trial["manifest_sha256"]


def test_every_method_gets_the_same_bundle(project):
    agent, other = fake("agent"), fake("other", paid=False)
    harness(project, agent, other).run("development", "dev-1", ["agent", "other"], ["case-001"], 1)
    assert [c[0] for c in agent.calls] == [c[0] for c in other.calls] == ["case-001"]


def test_methods_planned_for_later_milestones_are_refused_by_name(project):
    h = Harness(root=project, prepare=Prepared())
    for name, milestone in (("deterministic", "4.3"), ("oneshot", "4.4")):
        with pytest.raises(Refused, match=milestone):
            h.run("development", "dev-1", [name], ["case-001"], 1)
    assert not evaluation_dir(project).exists()


@pytest.mark.parametrize("name", ["", "Dev 1", "../escape", "a/b", "x" * 60])
def test_an_unsafe_evaluation_name_is_refused(project, name):
    with pytest.raises(Refused):
        harness(project, fake()).run("development", name, ["agent"], ["case-001"], 1)


def test_a_bundle_without_coverage_json_is_refused_before_any_trial(project):
    agent = fake()
    with pytest.raises(Refused, match="coverage.json"):
        harness(project, agent, prepare=Prepared(coverage=False)).run("development", "dev-1", ["agent"], ["case-001"], 1)
    assert agent.calls == []


# --- The manifest ----------------------------------------------------------------------------------


def test_the_manifest_records_the_commit_the_environment_and_every_hash(project):
    harness(project, fake()).run("development", "dev-1", ["agent"], ["case-001"], 2)
    manifest = json.loads((evaluation_dir(project) / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["git"] == {"commit": git(project, "rev-parse", "HEAD"), "clean": True}
    assert manifest["environment"]["python"] == platform.python_version()
    assert manifest["environment"]["os"] == platform.platform()
    for name in ("requirements.lock.txt", "evals/SCORING.md", "scripts/score_report.py",
                 "scripts/aggregate_scores.py", "agent/prompt.md", "agent/settings.json"):
        assert manifest["files"][name] == hashlib.sha256((project / name).read_bytes()).hexdigest()
    assert manifest["methods"] == {"agent": {"paid": True, "max_cost_usd": 2.0, "check_rules": False,
                                             "config": {"model": "fake-model", "effort": "high"}}}
    assert manifest["matrix"] == {"split": "development", "methods": ["agent"], "cases": ["case-001"], "trials": 2}
    assert set(manifest["bundles"]["case-001"]) == {"files", "sha256"}


def test_no_secret_or_local_path_is_written_anywhere(project):
    agent = fake(secret=API_KEY, fail=RuntimeError(f"connection failed with key {API_KEY}"))
    harness(project, agent).run("development", "dev-1", ["agent"], ["case-001"], 1)
    text = every_file_text(evaluation_dir(project))
    assert API_KEY not in text
    for location in (str(project), str(project).replace("\\", "/"), str(Path.home())):
        assert location not in text


def test_a_trial_whose_files_hold_a_method_secret_is_invalid_and_the_files_removed(project):
    harness(project, fake(secret=API_KEY, leak=True)).run("development", "dev-1", ["agent"], ["case-001"], 1)
    folder = evaluation_dir(project) / "trials/agent/case-001/trial-1"
    trial = json.loads((folder / "trial.json").read_text(encoding="utf-8"))
    assert trial["status"] == "invalid" and trial["removed"] == ["report.json"]
    assert not (folder / "report.json").exists()
    assert API_KEY not in every_file_text(evaluation_dir(project))


# --- Clean tree, resume and changes ---------------------------------------------------------------


@pytest.mark.parametrize("change", ["untracked", "modified", "staged"])
def test_a_dirty_working_tree_is_refused_and_nothing_is_written(project, change):
    if change == "untracked":
        write(project / "stray.txt", "x\n")
    else:
        write(project / "evals" / "SCORING.md", "changed\n")
        if change == "staged":
            git(project, "add", "evals/SCORING.md")
    with pytest.raises(Refused, match="working tree"):
        harness(project, fake()).run("development", "dev-1", ["agent"], ["case-001"], 1)
    assert not evaluation_dir(project).exists()


def test_ignored_runtime_files_do_not_make_the_tree_dirty(project):
    write(project / "work" / "scratch.txt", "ignored\n")
    assert harness(project, fake()).run("development", "dev-1", ["agent"], ["case-001"], 1)["status"] == "finished"


def test_resuming_repeats_no_finished_trial_and_prepares_nothing_again(project):
    agent, prepare = fake(cost=2.0), Prepared()
    # Each trial costs its whole $2 cap, so a $4 budget stops the run after two of four.
    first = harness(project, agent, prepare=prepare, budget=4.0).run("development", "dev-1", ["agent"], ["case-001", "case-002"], 2)
    assert first["status"] == "stopped_for_budget" and first["ran"] == 2
    second = harness(project, agent, prepare=prepare, budget=40.0).run("development", "dev-1", ["agent"], ["case-001", "case-002"], 2)
    assert second == {**second, "status": "finished", "ran": 2, "skipped": 2}
    assert len(agent.calls) == 4 and len(set(agent.calls)) == 4
    assert len(prepare.calls) == 2


def test_an_interrupted_trial_is_not_run_again_and_counts_at_the_cap(project):
    agent = fake()
    h = harness(project, agent)
    h.run("development", "dev-1", ["agent"], ["case-001"], 1)
    folder = evaluation_dir(project) / "trials/agent/case-001/trial-1"
    trial = json.loads((folder / "trial.json").read_text(encoding="utf-8"))
    (folder / "run.json").unlink()
    (folder / "report.json").unlink()
    write(folder / "trial.json", json.dumps({**trial, "status": "started"}) + "\n")  # as if the process died
    result = harness(project, agent).run("development", "dev-1", ["agent"], ["case-001"], 1)
    assert result["status"] == "stopped" and result["ran"] == 0 and len(agent.calls) == 1
    assert json.loads((folder / "trial.json").read_text(encoding="utf-8"))["status"] == "interrupted"
    assert run_eval.spent(project / "work" / "evaluations") == pytest.approx(2.0)


def test_a_changed_bundle_is_refused_on_resume(project):
    harness(project, fake()).run("development", "dev-1", ["agent"], ["case-001"], 1)
    write(evaluation_dir(project) / "bundles/case-001/pr.md", "edited\n")
    with pytest.raises(Refused, match="bundle case-001 changed"):
        harness(project, fake()).run("development", "dev-1", ["agent"], ["case-001"], 1)


def test_a_new_commit_or_a_different_matrix_is_refused_on_resume(project):
    harness(project, fake()).run("development", "dev-1", ["agent"], ["case-001"], 1)
    with pytest.raises(Refused, match="matrix"):
        harness(project, fake()).run("development", "dev-1", ["agent"], ["case-001", "case-002"], 1)
    write(project / "agent" / "prompt.md", "a tuned prompt\n")
    git(project, "commit", "-q", "-am", "tune")
    with pytest.raises(Refused, match="agent/prompt.md"):
        harness(project, fake()).run("development", "dev-1", ["agent"], ["case-001"], 1)


def test_a_different_method_configuration_is_refused_on_resume(project):
    harness(project, fake()).run("development", "dev-1", ["agent"], ["case-001"], 1)
    changed = fake()
    changed.config = {"model": "another-model", "effort": "high"}
    with pytest.raises(Refused, match="methods"):
        harness(project, changed).run("development", "dev-1", ["agent"], ["case-001"], 1)


# --- Budget -------------------------------------------------------------------------------------------


def test_a_paid_trial_starts_only_if_its_cap_still_fits_in_the_budget(project):
    agent = fake(cost=0.5)
    result = harness(project, agent, budget=3.0).run("development", "dev-1", ["agent"], ["case-001"], 3)
    # 0.5 spent after one; 0.5 + 2.0 fits; 1.0 + 2.0 fits; three trials, $1.50.
    assert result["ran"] == 3
    result = harness(project, fake(cost=0.5), budget=3.0).run("development", "dev-2", ["agent"], ["case-001"], 1)
    assert result["status"] == "stopped_for_budget" and result["ran"] == 0  # 1.5 + 2.0 > 3.0


def test_spending_counts_every_evaluation_in_both_splits(project):
    harness(project, fake(cost=1.25)).run("development", "dev-1", ["agent"], ["case-001"], 1)
    git(project, "tag", "phase-4-freeze")
    harness(project, fake(cost=1.0)).run("holdout", "hold-1", ["agent"], ["holdout-001"], 1)
    assert run_eval.spent(project / "work" / "evaluations") == pytest.approx(2.25)


def test_a_method_whose_cap_is_over_two_dollars_is_refused(project):
    agent = fake()
    agent.max_cost_usd = 2.5
    with pytest.raises(Refused, match="2.00"):
        harness(project, agent).run("development", "dev-1", ["agent"], ["case-001"], 1)


def test_unpaid_methods_run_whatever_the_budget(project):
    result = harness(project, fake("other", paid=False, cost=0.0), budget=0.0).run(
        "development", "dev-1", ["other"], ["case-001"], 2)
    assert result["ran"] == 2


# --- Splits ---------------------------------------------------------------------------------------------


def test_each_split_finds_only_its_own_cases(project):
    git(project, "tag", "phase-4-freeze")
    with pytest.raises(Refused, match="holdout-001"):
        harness(project, fake()).run("development", "dev-1", ["agent"], ["holdout-001"], 1)
    with pytest.raises(Refused, match="case-001"):
        harness(project, fake()).run("holdout", "hold-1", ["agent"], ["case-001"], 1)
    with pytest.raises(Refused, match="split"):
        harness(project, fake()).run("training", "t-1", ["agent"], ["case-001"], 1)


def test_a_holdout_evaluation_needs_the_freeze_tag_in_its_history(project):
    with pytest.raises(Refused, match="phase-4-freeze"):
        harness(project, fake()).run("holdout", "hold-1", ["agent"], ["holdout-001"], 1)
    git(project, "tag", "phase-4-freeze")
    prepare = Prepared()
    harness(project, fake(), prepare=prepare).run("holdout", "hold-1", ["agent"], ["holdout-001"], 1)
    assert prepare.calls == [("holdout-001", "holdout")]


def test_trials_run_without_any_answer_key(project):
    for key in project.glob("evals/*/*/answer.json"):
        key.unlink()
    git(project, "commit", "-q", "-am", "no keys")
    assert harness(project, fake()).run("development", "dev-1", ["agent"], ["case-001"], 1)["status"] == "finished"


def test_scores_and_the_aggregate_hold_one_split_only(project):
    harness(project, fake()).run("development", "dev-1", ["agent"], ["case-001", "case-002"], 2)
    aggregate = harness(project, fake()).score("development", "dev-1")
    assert [(g["split"], g["method"], g["trials"]) for g in aggregate["groups"]] == [("development", "agent", 4)]
    saved = json.loads((evaluation_dir(project) / "aggregate.json").read_text(encoding="utf-8"))
    assert saved == aggregate


def test_scoring_reads_keys_from_the_evaluations_own_split(project):
    harness(project, fake()).run("development", "dev-1", ["agent"], ["case-001"], 1)
    (project / "evals" / "holdout" / "holdout-001" / "answer.json").unlink()  # never needed for development
    write(project / "evals" / "cases" / "case-001" / "answer.json", json.dumps({**SHOP_KEY, "classification": "needs_clarification", "question": "q?"}))
    git(project, "commit", "-q", "-am", "change the keys")  # scoring needs a clean tree
    aggregate = harness(project, fake()).score("development", "dev-1")
    assert aggregate["groups"][0]["classification"]["confusion"] == {"needs_clarification": {"intended_change": 1}}


# --- Scoring -----------------------------------------------------------------------------------------------


def test_an_evaluation_with_trials_still_to_run_is_not_scored(project):
    harness(project, fake(cost=2.0), budget=2.0).run("development", "dev-1", ["agent"], ["case-001"], 2)
    with pytest.raises(Refused, match="resume"):
        harness(project, fake()).score("development", "dev-1")
    assert not (evaluation_dir(project) / "aggregate.json").exists()


def test_each_trial_is_scored_with_its_wall_clock_time(project):
    harness(project, fake()).run("development", "dev-1", ["agent"], ["case-001"], 1)
    harness(project, fake()).score("development", "dev-1")
    folder = evaluation_dir(project) / "trials/agent/case-001/trial-1"
    score = json.loads((folder / "score.json").read_text(encoding="utf-8"))
    trial = json.loads((folder / "trial.json").read_text(encoding="utf-8"))
    assert score["classification"]["correct"] is True
    assert score["run"]["seconds"] == trial["wall_seconds"]


def test_rules_are_checked_for_methods_whose_reports_were_not_checked(project):
    unchecked = fake("other", paid=False, check_rules=True, report=good_report(classification_evidence=[]))
    harness(project, fake(), unchecked).run("development", "dev-1", ["agent", "other"], ["case-001"], 1)
    harness(project, fake(), unchecked).score("development", "dev-1")
    trials = evaluation_dir(project) / "trials"
    checked = json.loads((trials / "other/case-001/trial-1/score.json").read_text(encoding="utf-8"))
    assert checked["rule_violations"]["count"] >= 1
    assert "rule_violations" not in json.loads((trials / "agent/case-001/trial-1/score.json").read_text(encoding="utf-8"))


def test_a_method_that_raises_stops_the_evaluation_and_is_scored_as_no_report(project):
    # Before the 4.1 corrections the evaluation went on, so one broken method failed every trial in turn.
    agent = fake(fail=RuntimeError("the method broke"))
    result = harness(project, agent).run("development", "dev-1", ["agent"], ["case-001"], 2)
    assert result["status"] == "stopped" and result["trial"] == "agent/case-001/trial-1" and len(agent.calls) == 1
    trial = json.loads((evaluation_dir(project) / "trials/agent/case-001/trial-1/trial.json").read_text(encoding="utf-8"))
    assert (trial["status"], trial["error"]) == ("failed", "RuntimeError")
    again = harness(project, agent).run("development", "dev-1", ["agent"], ["case-001"], 2)
    assert again["status"] == "stopped" and again["skipped"] == 1 and len(agent.calls) == 2
    aggregate = harness(project, agent).score("development", "dev-1")
    assert aggregate["groups"][0]["no_report"] == 2


# --- Inspecting and reproducing -------------------------------------------------------------------------------


def test_verify_prepares_every_case_again_and_compares(project):
    harness(project, fake()).run("development", "dev-1", ["agent"], ["case-001"], 1)
    assert harness(project, fake()).verify("development", "dev-1") == {"matches": True, "differences": []}

    class Drifting(Prepared):
        def __call__(self, case_id, destination, cases_dir):
            super().__call__(case_id, destination, cases_dir)
            write(Path(destination) / "pr.md", "prepared differently\n")

    verdict = harness(project, fake(), prepare=Drifting()).verify("development", "dev-1")
    assert verdict["matches"] is False and verdict["differences"] == ["case-001: pr.md"]
    assert not list((project / "work").glob("**/verify-*"))  # its temporary folders are removed


def test_export_copies_the_committable_record_and_hashes_the_traces(project):
    agent = fake(trace='{"event": "briefing"}\n')
    harness(project, agent).run("development", "dev-1", ["agent"], ["case-001"], 1)
    trial = evaluation_dir(project) / "trials/agent/case-001/trial-1"
    h = harness(project, agent)
    destination = project / "results" / "development" / "dev-1"
    with pytest.raises(Refused, match="score"):
        h.export("development", "dev-1", destination)
    h.score("development", "dev-1")
    h.export("development", "dev-1", destination)
    exported = sorted(p.relative_to(destination).as_posix() for p in destination.rglob("*") if p.is_file())
    assert exported == ["aggregate.json", "manifest.json", "scoring.json", "traces.json",
                        "trials/agent/case-001/trial-1/report.json", "trials/agent/case-001/trial-1/run.json",
                        "trials/agent/case-001/trial-1/score.json", "trials/agent/case-001/trial-1/trial.json"]
    traces = json.loads((destination / "traces.json").read_text(encoding="utf-8"))
    assert traces == {"agent/case-001/trial-1/trace.jsonl": hashlib.sha256((trial / "trace.jsonl").read_bytes()).hexdigest()}
    with pytest.raises(Refused, match="exists"):
        h.export("development", "dev-1", destination)


def test_export_refuses_a_trial_without_its_score(project):
    h = harness(project, fake())
    h.run("development", "dev-1", ["agent"], ["case-001"], 2)
    h.score("development", "dev-1")
    (evaluation_dir(project) / "trials/agent/case-001/trial-2/score.json").unlink()
    with pytest.raises(Refused, match="score"):
        h.export("development", "dev-1", project / "results" / "development" / "dev-1")
    assert not (project / "results").exists()


# --- The real agent method, with a scripted client ------------------------------------------------------------


def test_the_agent_method_runs_investigate_and_keeps_the_key_out(project, tmp_path):
    env = tmp_path / "secret.env"
    env.write_text(f"ANTHROPIC_API_KEY={API_KEY}\n", encoding="utf-8")
    clients = []

    def client_factory(key, settings):
        assert key == API_KEY
        clients.append(FakeClient(submit()))
        return clients[-1]

    method = run_eval.agent_method(project, env_file=env, client_factory=client_factory)
    assert method.paid and method.max_cost_usd == 2.0 and method.check_rules is False
    assert method.config["model"] == "claude-opus-5-5" and "prompt_sha256" in method.config
    Harness(root=project, methods={"agent": method}, prepare=Prepared(), paid_execution=True).run(
        "development", "dev-1", ["agent"], ["case-001"], 1)
    folder = evaluation_dir(project)
    run = json.loads((folder / "trials/agent/case-001/trial-1/run.json").read_text(encoding="utf-8"))
    assert run["status"] == "report_accepted" and len(clients) == 1
    assert API_KEY not in every_file_text(folder)


def test_the_agent_method_without_a_key_is_refused_before_anything_starts(project, tmp_path):
    env = tmp_path / "empty.env"
    env.write_text("", encoding="utf-8")
    with pytest.raises(Refused, match="ANTHROPIC_API_KEY"):
        run_eval.agent_method(project, env_file=env)


def test_the_command_line_refuses_an_unknown_method_with_exit_2(project, capsys):
    code = run_eval.main(["run", "--split", "development", "--evaluation", "dev-1", "--methods", "nobody",
                          "--cases", "case-001", "--trials", "1"], root=project)
    assert code == 2
    assert json.loads(capsys.readouterr().out)["type"] == "refused"


# --- 4.1 corrections: paid execution, failures and recovery ---------------------------------------------------

RUN_ARGS = ["run", "--split", "development", "--evaluation", "dev-1", "--methods", "agent", "--cases", "case-001",
            "--trials", "1"]


def read(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def trial_record(project, case="case-001", number=1, method="agent") -> dict:
    return read(evaluation_dir(project) / "trials" / method / case / f"trial-{number}" / "trial.json")


def scripted_agent(project, tmp_path, *scripts):
    """The real agent method, its client replaced by one scripted client per trial."""
    env = tmp_path / "secret.env"
    env.write_text(f"ANTHROPIC_API_KEY={API_KEY}\n", encoding="utf-8")
    scripts, clients = list(scripts), []

    def factory(key, settings):
        clients.append(FakeClient(*scripts.pop(0)))
        return clients[-1]

    method = run_eval.agent_method(project, env_file=env, client_factory=factory)
    method.clients = clients
    return method


def agent_harness(project, method):
    return Harness(root=project, methods={"agent": method}, prepare=Prepared(), paid_execution=True)


def test_paid_methods_are_refused_until_milestone_4_2_enables_them(project, monkeypatch, capsys):
    assert run_eval.PAID_EXECUTION is False
    agent = fake()
    with pytest.raises(Refused, match="4.2"):
        Harness(root=project, methods={"agent": agent}, prepare=Prepared()).run("development", "dev-1", ["agent"], ["case-001"], 1)
    assert agent.calls == [] and not evaluation_dir(project).exists()

    def read_key(*arguments, **options):
        raise AssertionError("the key must not be read")

    monkeypatch.setattr(run_eval, "agent_method", read_key)
    assert run_eval.main(RUN_ARGS, root=project) == 2
    assert "4.2" in json.loads(capsys.readouterr().out)["reason"]


def test_unpaid_methods_run_while_paid_execution_is_disabled(project):
    other = fake("other", paid=False, cost=0.0)
    result = Harness(root=project, methods={"other": other}, prepare=Prepared()).run(
        "development", "dev-1", ["other"], ["case-001"], 1)
    assert result["status"] == "finished" and len(other.calls) == 1


def test_the_evaluation_client_never_retries_on_its_own(project, tmp_path):
    # An SDK retry is a second request the harness never sees: it cannot be counted, so an evaluation makes none.
    assert run_eval.EVALUATION_MAX_RETRIES == 0
    assert run_eval.evaluation_client("sk-ant-not-a-real-key", {"request_timeout_seconds": 5}).max_retries == 0
    env = tmp_path / "secret.env"
    env.write_text(f"ANTHROPIC_API_KEY={API_KEY}\n", encoding="utf-8")
    assert run_eval.agent_method(project, env_file=env).config["client"]["max_retries"] == 0


def test_an_api_failure_stops_the_evaluation_and_that_trial_is_never_sent_again(project, tmp_path):
    # Review probe G: before the 4.1 corrections every remaining trial failed the same way and was marked finished.
    agent = scripted_agent(project, tmp_path, [RuntimeError("connection reset")], [submit()], [submit()], [submit()])
    first = agent_harness(project, agent).run("development", "dev-1", ["agent"], ["case-001", "case-002"], 2)
    assert first["status"] == "stopped" and first["trial"] == "agent/case-001/trial-1" and first["ran"] == 1
    trial = trial_record(project)
    assert (trial["status"], trial["run_status"]) == ("uncertain", "api_error") and len(agent.clients) == 1
    assert run_eval.spent(project / "work" / "evaluations") == pytest.approx(2.0)  # may have been charged: its cap
    again = agent_harness(project, agent).run("development", "dev-1", ["agent"], ["case-001", "case-002"], 2)
    assert again == {**again, "status": "finished", "ran": 3, "skipped": 1} and len(agent.clients) == 4


def test_an_answer_the_loop_could_not_use_is_a_failed_trial_and_stops_the_evaluation(project, tmp_path):
    agent = scripted_agent(project, tmp_path, [reply(text("Pausing."), stop="pause_turn")])
    result = agent_harness(project, agent).run("development", "dev-1", ["agent"], ["case-001"], 2)
    trial = trial_record(project)
    assert result["status"] == "stopped" and result["ran"] == 1
    assert (trial["status"], trial["run_status"]) == ("failed", "api_error")


def test_a_trial_that_cost_more_than_its_cap_stops_the_evaluation(project):
    result = harness(project, fake(cost=2.4)).run("development", "dev-1", ["agent"], ["case-001"], 2)
    assert result["status"] == "stopped" and result["ran"] == 1 and "cap" in result["reason"]


@pytest.mark.parametrize("cost", [None, -0.5, float("nan"), "0.5"])
def test_a_paid_trial_without_a_trustworthy_cost_stops_the_run_and_counts_at_its_cap(project, cost):
    # Before the 4.1 corrections a missing cost counted as $0, a negative one lowered the total, and text crashed.
    result = harness(project, fake(cost=cost)).run("development", "dev-1", ["agent"], ["case-001"], 2)
    assert result["status"] == "stopped" and result["ran"] == 1 and "cost" in result["reason"]
    assert trial_record(project)["status"] == "failed"
    assert run_eval.spent(project / "work" / "evaluations") == pytest.approx(2.0)


def test_spending_refuses_a_finished_trial_whose_cost_became_unreadable(project):
    # Review probe J: a cut-off run.json crashed the spending and the scoring with a JSON error.
    harness(project, fake()).run("development", "dev-1", ["agent"], ["case-001"], 1)
    write(evaluation_dir(project) / "trials/agent/case-001/trial-1/run.json", '{"status": "report_acc')
    with pytest.raises(Refused, match="spending"):
        run_eval.spent(project / "work" / "evaluations")
    with pytest.raises(Refused):
        harness(project, fake()).score("development", "dev-1")
    with pytest.raises(Refused):
        harness(project, fake()).run("development", "dev-1", ["agent"], ["case-001"], 1)


@pytest.mark.parametrize("damage", ["cut-off", "not-an-object", "missing"])
def test_a_damaged_or_missing_trial_record_is_refused_and_nothing_runs_again(project, damage):
    agent = fake()
    harness(project, agent).run("development", "dev-1", ["agent"], ["case-001"], 1)
    record = evaluation_dir(project) / "trials/agent/case-001/trial-1/trial.json"
    if damage == "cut-off":
        write(record, '{"type": "trial", "sta')
    elif damage == "not-an-object":
        write(record, "[]\n")
    else:
        record.unlink()  # its run.json and report.json remain
    with pytest.raises(Refused, match="trial record"):
        harness(project, agent).run("development", "dev-1", ["agent"], ["case-001"], 1)
    with pytest.raises(Refused, match="trial record"):
        harness(project, agent).score("development", "dev-1")
    assert len(agent.calls) == 1


def test_an_invalid_trial_is_scored_as_no_report_even_with_a_report_on_disk(project):
    # Review probe H: a trial made invalid by a secret in its trace was scored from the report beside it.
    agent = fake(secret=API_KEY, trace=json.dumps({"event": "briefing", "text": API_KEY}) + "\n")
    result = harness(project, agent).run("development", "dev-1", ["agent"], ["case-001"], 1)
    folder = evaluation_dir(project) / "trials/agent/case-001/trial-1"
    trial = trial_record(project)
    assert result["status"] == "stopped" and (folder / "report.json").is_file()
    assert (trial["status"], trial["removed"]) == ("invalid", ["trace.jsonl"])
    aggregate = harness(project, agent).score("development", "dev-1")
    assert aggregate["groups"][0]["no_report"] == 1 and read(folder / "score.json")["run"]["status"] == "invalid"


def test_an_interrupted_trial_is_never_scored_from_the_files_it_left(project):
    # Review probe I: the process died after the method had written complete files.
    harness(project, fake()).run("development", "dev-1", ["agent"], ["case-001"], 1)
    folder = evaluation_dir(project) / "trials/agent/case-001/trial-1"
    write(folder / "trial.json", json.dumps({**read(folder / "trial.json"), "status": "started"}) + "\n")
    with pytest.raises(Refused, match="started"):
        harness(project, fake()).score("development", "dev-1")
    result = harness(project, fake()).run("development", "dev-1", ["agent"], ["case-001"], 1)
    assert result["status"] == "stopped" and trial_record(project)["status"] == "interrupted"
    aggregate = harness(project, fake()).score("development", "dev-1")
    assert aggregate["groups"][0]["no_report"] == 1 and read(folder / "score.json")["run"]["status"] == "interrupted"


def test_a_failed_preparation_leaves_nothing_behind_and_can_be_run_again(project):
    # Before the 4.1 corrections the folder it had made blocked every later attempt.
    def broken(case_id, destination, cases_dir):
        raise RuntimeError("the build failed")

    with pytest.raises(Refused, match="case-001"):
        harness(project, fake(), prepare=broken).run("development", "dev-1", ["agent"], ["case-001"], 1)
    assert not evaluation_dir(project).exists()
    assert harness(project, fake()).run("development", "dev-1", ["agent"], ["case-001"], 1)["status"] == "finished"


# --- 4.1 corrections: evidence ---------------------------------------------------------------------------------


def comparison_edit(status=None, behavior_reason=None):
    def edit(comparison):
        if status:
            comparison["investigation"]["status"] = status
        if behavior_reason:
            comparison["behavior"] = {"result": "not_compared", "reason": behavior_reason, "runs": None,
                                      "tested": None, "totals": None, "access": [], "groups": []}
    return edit


@pytest.mark.parametrize("prepare, expected", [
    (Prepared(edit=comparison_edit(behavior_reason="not compared: the plan holds no requests")), "behavior was not compared"),
    (Prepared(edit=comparison_edit(status="invalid", behavior_reason="not compared: invalid")), "invalid"),
    (Prepared(edit=comparison_edit(status="incomplete", behavior_reason="not compared: incomplete")), "incomplete"),
    (Prepared(extra={"observe/investigation.json": '{"type": "investigation", "status": "incomplete"}\n'}), "investigation.json"),
    (Prepared(extra={"test-results.json": "{}\n"}), "test-results.json"),
])
def test_evidence_that_cannot_be_evaluated_is_refused_before_any_trial(project, prepare, expected):
    # Review probe B and the empty plan: before the 4.1 corrections only the presence of the files was checked.
    agent = fake()
    with pytest.raises(Refused, match="cannot be evaluated") as refused:
        harness(project, agent, prepare=prepare).run("development", "dev-1", ["agent"], ["case-001"], 1)
    assert expected in str(refused.value) and agent.calls == [] and not evaluation_dir(project).exists()


def test_a_bundle_holding_an_answer_key_is_refused_for_every_method(project):
    other = fake("other", paid=False)
    with pytest.raises(Refused, match="answer keys"):
        harness(project, other, prepare=Prepared(extra={"answer.json": "{}\n"})).run(
            "development", "dev-1", ["other"], ["case-001"], 1)
    assert other.calls == []


def test_a_coverage_gap_is_reported_not_refused(project):
    gap = {**COMPLETE_COVERAGE, "status": "incomplete", "reasons": ["the after version's lines were not recorded"]}
    result = harness(project, fake(), prepare=Prepared(coverage=gap)).run("development", "dev-1", ["agent"], ["case-001"], 1)
    assert result["status"] == "finished"


# --- 4.1 corrections: budget inputs, Git and the environment ----------------------------------------------------


@pytest.mark.parametrize("budget", [float("nan"), float("inf"), -1.0, 40.01])
def test_a_budget_outside_the_phase_4_budget_is_refused(project, budget):
    with pytest.raises(Refused, match="budget"):
        harness(project, fake(), budget=budget).run("development", "dev-1", ["agent"], ["case-001"], 1)
    assert not evaluation_dir(project).exists()


def test_the_command_line_refuses_a_budget_over_forty_dollars(project, capsys):
    assert run_eval.main(RUN_ARGS + ["--budget", "100"], root=project) == 2
    assert "budget" in json.loads(capsys.readouterr().out)["reason"]


@pytest.mark.parametrize("cap", [float("nan"), float("inf"), -1.0, 0.0])
def test_a_paid_method_needs_a_cap_above_zero_and_at_most_two_dollars(project, cap):
    agent = fake()
    agent.max_cost_usd = cap
    with pytest.raises(Refused, match="cap"):
        harness(project, agent).run("development", "dev-1", ["agent"], ["case-001"], 1)


def failing_git(command, code=128):
    real = run_eval.git

    def git_stand_in(root, *arguments):
        if arguments[0] == command:
            return subprocess.CompletedProcess(["git", *arguments], code, "", "fatal: something broke")
        return real(root, *arguments)
    return git_stand_in


def test_a_failed_git_status_is_refused_not_read_as_a_clean_tree(project, monkeypatch):
    monkeypatch.setattr(run_eval, "git", failing_git("status"))
    with pytest.raises(Refused, match="git status failed"):
        harness(project, fake()).run("development", "dev-1", ["agent"], ["case-001"], 1)
    with pytest.raises(Refused, match="git status failed"):
        harness(project, fake()).score("development", "dev-1")


def test_a_git_failure_while_checking_the_freeze_is_reported_as_one(project, monkeypatch):
    git(project, "tag", "phase-4-freeze")
    monkeypatch.setattr(run_eval, "git", failing_git("merge-base"))
    with pytest.raises(Refused, match="git failed"):
        harness(project, fake()).run("holdout", "hold-1", ["agent"], ["holdout-001"], 1)


def test_the_manifest_records_every_installed_package_against_the_lockfile(project):
    # Review probe F: the manifest asked for httpx, which this project does not use; it uses httpx2.
    harness(project, fake()).run("development", "dev-1", ["agent"], ["case-001"], 1)
    environment = read(evaluation_dir(project) / "manifest.json")["environment"]
    locked = run_eval.locked_packages(project)
    assert environment["locked"] == locked and environment["locked"]["httpx2"] == locked["httpx2"]
    assert "httpx" not in locked and "httpx" not in environment["locked"]
    assert environment["lockfile_sha256"] == hashlib.sha256((project / "requirements.lock.txt").read_bytes()).hexdigest()
    assert set(environment["unlocked"]).isdisjoint(locked)


@pytest.mark.parametrize("change", ["other-version", "missing"])
def test_a_locked_package_that_is_missing_or_different_is_refused(project, monkeypatch, change):
    installed = run_eval.installed_packages()
    if change == "other-version":
        installed["httpx2"] = "0.0.1"
    else:
        del installed["httpx2"]
    monkeypatch.setattr(run_eval, "installed_packages", lambda: dict(installed))
    with pytest.raises(Refused, match="httpx2"):
        harness(project, fake()).run("development", "dev-1", ["agent"], ["case-001"], 1)
    assert not evaluation_dir(project).exists()


def test_an_extra_package_is_recorded_not_refused_and_does_not_block_a_resume(project, monkeypatch):
    first = harness(project, fake(cost=2.0), budget=2.0).run("development", "dev-1", ["agent"], ["case-001"], 2)
    assert first["status"] == "stopped_for_budget"
    installed = {**run_eval.installed_packages(), "left-pad": "1.0.0"}
    monkeypatch.setattr(run_eval, "installed_packages", lambda: dict(installed))
    assert harness(project, fake(cost=2.0), budget=4.0).run("development", "dev-1", ["agent"], ["case-001"], 2)["status"] == "finished"


def test_a_record_is_replaced_whole_or_not_at_all(tmp_path, monkeypatch):
    path = tmp_path / "trial.json"
    run_eval.write_json(path, {"status": "started"})

    def fail(source, target):
        raise OSError("the disk is full")

    monkeypatch.setattr(os, "replace", fail)
    with pytest.raises(OSError):
        run_eval.write_json(path, {"status": "finished"})
    assert read(path) == {"status": "started"} and [p.name for p in tmp_path.iterdir()] == ["trial.json"]


# --- 4.1 corrections: scoring provenance, export and verify ------------------------------------------------------


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_scoring_records_what_produced_each_score(project):
    # Review probe K: before the 4.1 corrections scores said nothing about the scorer, the rules or the keys.
    harness(project, fake()).run("development", "dev-1", ["agent"], ["case-001"], 1)
    aggregate = harness(project, fake()).score("development", "dev-1")
    folder = evaluation_dir(project)
    scoring = read(folder / "scoring.json")
    assert scoring["git"] == {"commit": git(project, "rev-parse", "HEAD"), "clean": True}
    assert scoring["evaluation_manifest_sha256"] == sha(folder / "manifest.json")
    for name in ("evals/SCORING.md", "scripts/score_report.py", "scripts/aggregate_scores.py", "scripts/report_rules.py"):
        assert scoring["files"][name] == sha(project / name)
    assert scoring["answer_keys"] == {"case-001": sha(project / "evals/cases/case-001/answer.json")}
    trial_dir = folder / "trials/agent/case-001/trial-1"
    provenance = read(trial_dir / "score.json")["provenance"]
    assert provenance["scoring_sha256"] == sha(folder / "scoring.json") == aggregate["provenance"]["scoring_sha256"]
    assert provenance["trial_sha256"] == sha(trial_dir / "trial.json")
    assert aggregate["provenance"]["scores"] == {"agent/case-001/trial-1": sha(trial_dir / "score.json")}


def test_scoring_refuses_a_dirty_tree(project):
    harness(project, fake()).run("development", "dev-1", ["agent"], ["case-001"], 1)
    write(project / "evals/cases/case-001/answer.json", json.dumps({**SHOP_KEY, "summary": "edited"}) + "\n")
    with pytest.raises(Refused, match="working tree"):
        harness(project, fake()).score("development", "dev-1")
    assert not (evaluation_dir(project) / "aggregate.json").exists()


@pytest.mark.parametrize("tamper", ["report", "added-file", "bundle", "trial-bundle", "trial-manifest", "trial-identity"])
def test_scoring_refuses_a_trial_whose_links_do_not_hold(project, tamper):
    harness(project, fake()).run("development", "dev-1", ["agent"], ["case-001"], 1)
    folder = evaluation_dir(project)
    trial_dir = folder / "trials/agent/case-001/trial-1"
    trial = read(trial_dir / "trial.json")
    if tamper == "report":
        write(trial_dir / "report.json", json.dumps(good_report(summary="Edited after the run.")) + "\n")
    elif tamper == "added-file":
        write(trial_dir / "notes.txt", "added after the run\n")
    elif tamper == "bundle":
        write(folder / "bundles/case-001/pr.md", "edited\n")
    else:
        field, value = {"trial-bundle": ("bundle_sha256", "0" * 64), "trial-manifest": ("manifest_sha256", "0" * 64),
                        "trial-identity": ("case", "case-002")}[tamper]
        write(trial_dir / "trial.json", json.dumps({**trial, field: value}) + "\n")
    with pytest.raises(Refused, match="case-001"):
        harness(project, fake()).score("development", "dev-1")
    assert not (folder / "aggregate.json").exists() and not (trial_dir / "score.json").exists()


@pytest.mark.parametrize("tamper", ["report", "score", "trial", "aggregate", "scoring"])
def test_export_refuses_records_that_changed_after_scoring(project, tamper):
    h = harness(project, fake())
    h.run("development", "dev-1", ["agent"], ["case-001"], 1)
    h.score("development", "dev-1")
    folder = evaluation_dir(project)
    trial_dir = folder / "trials/agent/case-001/trial-1"
    path = {"report": trial_dir / "report.json", "score": trial_dir / "score.json", "trial": trial_dir / "trial.json",
            "aggregate": folder / "aggregate.json", "scoring": folder / "scoring.json"}[tamper]
    value = read(path)
    if tamper == "score":
        value["classification"]["correct"] = False
    elif tamper == "aggregate":
        value["groups"][0]["trials"] = 99
    elif tamper == "scoring":
        value["git"]["commit"] = "0" * 40
    else:
        value["summary" if tamper == "report" else "wall_seconds"] = "changed" if tamper == "report" else 0.0
    write(path, json.dumps(value) + "\n")
    with pytest.raises(Refused):
        h.export("development", "dev-1", project / "results" / "development" / "dev-1")
    assert not (project / "results").exists()


def test_export_never_copies_the_report_of_a_trial_that_did_not_finish(project):
    agent = fake(secret=API_KEY, trace=json.dumps({"event": "briefing", "text": API_KEY}) + "\n")
    h = harness(project, agent)
    h.run("development", "dev-1", ["agent"], ["case-001"], 1)
    h.score("development", "dev-1")
    destination = h.export("development", "dev-1", project / "results" / "development" / "dev-1")
    exported = sorted(p.relative_to(destination).as_posix() for p in destination.rglob("*") if p.is_file())
    assert exported == ["aggregate.json", "manifest.json", "scoring.json", "traces.json",
                        "trials/agent/case-001/trial-1/score.json", "trials/agent/case-001/trial-1/trial.json"]
    assert set(read(destination / "traces.json")) == {"agent/case-001/trial-1/report.json", "agent/case-001/trial-1/run.json"}


def test_verify_compares_both_bundles_with_the_listing_fixed_at_the_start(project):
    # Before the 4.1 corrections verify compared the stored bundle with a fresh one, so drift in both went unseen.
    harness(project, fake()).run("development", "dev-1", ["agent"], ["case-001"], 1)

    class Drifting(Prepared):
        def __call__(self, case_id, destination, cases_dir):
            super().__call__(case_id, destination, cases_dir)
            write(Path(destination) / "pr.md", "prepared differently\n")

    write(evaluation_dir(project) / "bundles/case-001/pr.md", "prepared differently\n")
    verdict = harness(project, fake(), prepare=Drifting()).verify("development", "dev-1")
    assert verdict == {"matches": False, "differences": [
        "case-001: pr.md", "case-001: pr.md (changed since the evaluation started)"]}
