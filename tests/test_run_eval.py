"""The evaluation harness: layout, manifest, trials, resume, budget, splits, scoring and export.

No test here calls the Claude API. Methods are stand-ins, and the tests of
the real agent method drive it with a scripted client. Each test works in a
small Git repository of its own, holding copies of the files the manifest
hashes, so the clean-tree check and the commit are real. Paid execution is
turned on for each test, with a spending ledger in that repository's .git:
paid stand-ins spend through the real gate, priced as the settings say.
"""

import hashlib
import json
import os
import platform
import shutil
import subprocess
import sys
from decimal import Decimal
from pathlib import Path

import pytest
from agent_bundle import good_report, make_bundle, write
from paid_helpers import KEY, SETTINGS, Meter, Scripted, answer, attest, enable, make_paid_root, spend
from test_investigate import FakeClient, reply, submit, text

import run_eval
import spending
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
    return make_paid_root(root)  # .env is ignored and the ledger is in .git: the tree stays clean


@pytest.fixture(autouse=True)
def paid_execution(monkeypatch):
    """On for these tests, whose paid methods are stand-ins; test_paid_methods_are_refused_while_paid_execution_is_off
    checks the committed default."""
    enable(monkeypatch)


def development_budget(monkeypatch, dollars) -> None:
    """Leave the development split `dollars` of the project budget. The holdout reserve stays as committed."""
    monkeypatch.setattr(spending, "PROJECT_BUDGET_USD", Decimal(str(dollars)) + spending.HOLDOUT_RESERVE_USD)


def counted(project) -> Decimal:
    return Decimal(spending.summary(project)["counted_usd"])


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


SAME = object()


def fake(name="agent", *, cost=0.5, paid=True, check_rules=False, report=None, fail=None, secret=None, leak=False,
         status="report_accepted", trace=None, recorded=SAME):
    """A stand-in method. A paid one spends `cost` through its session, in one request; its run.json says it spent
    `recorded` (by default, `cost`)."""
    calls = []

    def run(bundle: Path, output: Path, session):
        calls.append((bundle.name, output.parent.name, output.name))
        output.mkdir(parents=True, exist_ok=True)
        if fail:
            raise fail
        if paid and cost:
            spend(session, cost)
        record = {"type": "fake_run", "status": status, "reason": None,
                  "report_attempts": [{"accepted": status == "report_accepted", "problems": []}], "turns": 1,
                  "usage": {"input": 10, "output": 5, "cache_write": 0, "cache_read": 0},
                  "cost_usd": cost if recorded is SAME else recorded}
        if paid:
            record["api_requests"] = {"sent": session.sent, "answered": session.answered}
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
                    config={"model": "fake-model", "effort": "high"}, secrets=(secret,) if secret else (),
                    settings=SETTINGS if paid else None, client=Meter if paid else None)
    method.calls = calls
    return method


def harness(project, *methods, prepare=None):
    return Harness(root=project, methods={m.name: m for m in methods}, prepare=prepare or Prepared())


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


def test_git_ignores_holdout_answer_keys_but_not_development_keys():
    """Holdout keys stay out of the public repository until the holdout evaluation is complete (CLAUDE.md)."""
    def ignored(path):
        return subprocess.run(["git", "-C", str(ROOT), "check-ignore", "-q", "--no-index", path]).returncode == 0
    assert ignored("evals/holdout/holdout-001/answer.json")
    assert ignored("evals/holdout/h1/nested/answer.json")
    assert not ignored("evals/cases/case-001/answer.json")
    assert not ignored("evals/holdout/holdout-001/case.json")


def test_no_method_is_still_planned_and_an_unknown_name_is_refused(project):
    assert run_eval.PLANNED == {}
    with pytest.raises(Refused, match="unknown method"):
        Harness(root=project, prepare=Prepared()).run("development", "dev-1", ["twoshot"], ["case-001"], 1)
    assert not evaluation_dir(project).exists()


def test_the_oneshot_method_is_refused_while_paid_execution_is_off_before_anything_of_it_is_read(project, monkeypatch):
    monkeypatch.setattr(spending, "PAID_EXECUTION", False)
    monkeypatch.setattr(run_eval, "oneshot_method", lambda *a, **k: pytest.fail("the method was built"))
    with pytest.raises(Refused, match="PAID_EXECUTION"):
        Harness(root=project, prepare=Prepared()).run("development", "dev-1", ["oneshot"], ["case-001"], 1)
    assert not evaluation_dir(project).exists()


def test_the_oneshot_method_runs_one_call_through_the_gate_and_is_scored_with_the_rules(project):
    import baseline_oneshot
    from test_baseline_oneshot import answer as oneshot_answer

    clients = []

    def client():
        clients.append(FakeClient(oneshot_answer()))
        return clients[-1]

    method = run_eval.oneshot_method(project, client=client)
    assert method.paid and method.check_rules is True and method.max_cost_usd == 2.0
    assert method.settings == json.loads((project / "agent" / "settings.json").read_text(encoding="utf-8"))
    assert method.config["client"]["max_retries"] == 0 and method.config["model"] == "claude-opus-5-5"
    assert method.config["schema_sha256"] == baseline_oneshot.schema_sha256()
    assert method.config["prompt_sha256"] == run_eval.sha256((project / "agent" / "oneshot_prompt.md").read_bytes())
    h = Harness(root=project, methods={"oneshot": method}, prepare=Prepared())
    assert h.run("development", "dev-1", ["oneshot"], ["case-001"], 1)["status"] == "finished"
    folder = evaluation_dir(project)
    trial_dir = folder / "trials" / "oneshot" / "case-001" / "trial-1"
    run = json.loads((trial_dir / "run.json").read_text(encoding="utf-8"))
    assert run["status"] == "report_accepted" and len(clients) == 1 and len(clients[0].calls) == 1
    assert json.loads((trial_dir / "request.json").read_text(encoding="utf-8")) == clients[0].calls[0]
    settle = ledger_entries(project)[-1]
    assert settle["event"] == "settle" and trial_record(project, method="oneshot")["ledger"]["settle_seq"] == settle["seq"]
    assert Decimal(str(run["cost_usd"])) == Decimal(settle["estimated_cost_usd"]).quantize(Decimal("0.000001"))
    manifest = json.loads((folder / "manifest.json").read_text(encoding="utf-8"))
    assert "agent/oneshot_prompt.md" in manifest["files"] and "scripts/baseline_oneshot.py" in manifest["files"]
    assert manifest["methods"]["oneshot"]["check_rules"] is True
    assert KEY not in every_file_text(folder)
    assert h.score("development", "dev-1")["groups"][0]["method"] == "oneshot"


def test_the_deterministic_baseline_runs_scores_and_exports_through_the_harness(project):
    import baseline_deterministic

    h = Harness(root=project, prepare=Prepared())
    result = h.run("development", "dev-1", ["deterministic"], ["case-001"], 2)
    assert result["status"] == "finished" and result["ran"] == 2
    folder = evaluation_dir(project)
    manifest = json.loads((folder / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["methods"]["deterministic"]["paid"] is False
    assert manifest["methods"]["deterministic"]["check_rules"] is True
    assert manifest["methods"]["deterministic"]["config"]["rules_sha256"] == baseline_deterministic.rules_sha256()
    assert "scripts/baseline_deterministic.py" in manifest["files"]
    trials = [folder / "trials" / "deterministic" / "case-001" / f"trial-{n}" for n in (1, 2)]
    for trial_dir in trials:
        trial = json.loads((trial_dir / "trial.json").read_text(encoding="utf-8"))
        assert (trial["status"], trial["run_status"], trial["ledger"]) == ("finished", "report_accepted", None)
    assert (trials[0] / "report.json").read_bytes() == (trials[1] / "report.json").read_bytes()
    aggregate = h.score("development", "dev-1")
    (group,) = aggregate["groups"]
    assert group["method"] == "deterministic" and group["trials"] == 2
    assert group["classification"]["confusion"] == {"intended_change": {"intended_change": 2}}
    exported = h.export("development", "dev-1")
    assert (exported / "trials" / "deterministic" / "case-001" / "trial-1" / "report.json").is_file()


def test_the_deterministic_baseline_runs_while_paid_execution_is_off_and_spends_nothing(project, monkeypatch):
    monkeypatch.setattr(spending, "PAID_EXECUTION", False)
    before = spending.summary(project)
    result = Harness(root=project, prepare=Prepared()).run("development", "dev-1", ["deterministic"], ["case-001"], 1)
    assert result["status"] == "finished"
    assert spending.summary(project) == before


def test_a_deterministic_trial_whose_report_breaks_the_rules_is_scored_as_no_report(project, monkeypatch):
    import baseline_deterministic

    real = baseline_deterministic.decide

    def broken(bundle):
        report, decisions, why = real(bundle)
        report["classification_evidence"] = []
        return report, decisions, why

    monkeypatch.setattr(baseline_deterministic, "decide", broken)
    h = Harness(root=project, prepare=Prepared())
    assert h.run("development", "dev-1", ["deterministic"], ["case-001"], 1)["status"] == "finished"
    trial_dir = evaluation_dir(project) / "trials" / "deterministic" / "case-001" / "trial-1"
    assert json.loads((trial_dir / "trial.json").read_text(encoding="utf-8"))["run_status"] == "report_rejected"
    assert not (trial_dir / "report.json").exists()
    assert h.score("development", "dev-1")["groups"][0]["no_report"] == 1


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


def test_resuming_repeats_no_finished_trial_and_prepares_nothing_again(project, monkeypatch):
    agent, prepare = fake(cost=1.5), Prepared()
    # A trial is admitted only if its whole $2 cap fits: with $4, the third would not (1.5 + 1.5 + 2 > 4).
    development_budget(monkeypatch, 4.0)
    first = harness(project, agent, prepare=prepare).run("development", "dev-1", ["agent"], ["case-001", "case-002"], 2)
    assert first["status"] == "stopped_for_budget" and first["ran"] == 2
    development_budget(monkeypatch, 24.0)
    second = harness(project, agent, prepare=prepare).run("development", "dev-1", ["agent"], ["case-001", "case-002"], 2)
    assert second == {**second, "status": "finished", "ran": 2, "skipped": 2}
    assert len(agent.calls) == 4 and len(set(agent.calls)) == 4
    assert len(prepare.calls) == 2


def die(*arguments, **options):
    raise KeyboardInterrupt  # the process stops here, as if it were killed


def test_a_trial_stopped_before_its_run_settled_is_never_run_again_and_counts_its_cap(project, monkeypatch):
    agent = fake()
    with monkeypatch.context() as patched:  # its request was sent and answered; the settlement is never written
        patched.setattr(spending.Session, "settle", die)
        with pytest.raises(KeyboardInterrupt):
            harness(project, agent).run("development", "dev-1", ["agent"], ["case-001"], 1)
    assert trial_record(project)["status"] == "started" and counted(project) == 2  # an open run counts its cap
    result = harness(project, agent).run("development", "dev-1", ["agent"], ["case-001"], 1)
    assert result["status"] == "stopped" and result["ran"] == 0 and len(agent.calls) == 1
    trial = trial_record(project)
    assert trial["status"] == "interrupted" and trial["ledger"]["settle_seq"] is None
    assert Decimal(trial["ledger"]["counted_usd"]) == 2 == counted(project)
    aggregate = harness(project, agent).score("development", "dev-1")
    assert aggregate["groups"][0]["no_report"] == 1


def test_a_settled_run_whose_trial_record_was_not_written_is_reconciled_not_sent_again(project, monkeypatch):
    agent = fake(cost=0.5)
    real = run_eval.write_json

    def dies_before_the_final_record(path, value):
        if path.name == "trial.json" and value.get("status") != "started":
            die()
        real(path, value)

    with monkeypatch.context() as patched:
        patched.setattr(run_eval, "write_json", dies_before_the_final_record)
        with pytest.raises(KeyboardInterrupt):
            harness(project, agent).run("development", "dev-1", ["agent"], ["case-001"], 1)
    entries = ledger_entries(project)
    assert [entry["event"] for entry in entries][-2:] == ["reserve", "settle"]
    assert trial_record(project)["status"] == "started"
    result = harness(project, agent).run("development", "dev-1", ["agent"], ["case-001"], 1)
    assert result["status"] == "stopped" and result["ran"] == 0 and len(agent.calls) == 1
    trial = trial_record(project)
    assert trial["status"] == "interrupted" and trial["ledger"]["settle_seq"] == entries[-1]["seq"]
    assert Decimal(trial["ledger"]["counted_usd"]) == Decimal("0.5") == counted(project)
    assert ledger_entries(project) == entries  # nothing reserved or sent again


def ledger_entries(project) -> list:
    return spending.read_ledger(project).entries


def test_every_command_is_refused_while_another_process_holds_the_spending_lock(project):
    # One evaluation process at a time: two could otherwise both pass admission, or both take the same trial.
    from test_spending import HOLD_LOCK, SCRIPTS

    holder = subprocess.Popen([sys.executable, "-c", HOLD_LOCK, str(SCRIPTS), str(project)], stdout=subprocess.PIPE,
                              text=True)
    try:
        assert holder.stdout.readline().strip() == "held"
        agent, other = fake(), fake("other", paid=False)  # an unpaid method is held back too: the lock is per process
        h = harness(project, agent, other)
        for command in (lambda: h.run("development", "dev-1", ["other"], ["case-001"], 1),
                        lambda: h.run("development", "dev-1", ["agent"], ["case-001"], 1),
                        lambda: h.score("development", "dev-1"), lambda: h.verify("development", "dev-1"),
                        lambda: h.export("development", "dev-1")):
            with pytest.raises(spending.Busy):
                command()
        assert agent.calls == other.calls == [] and not evaluation_dir(project).exists()
    finally:
        holder.kill()
        holder.wait(timeout=30)


HARNESS_KILL = r"""
import os, sys
sys.path[:0] = [sys.argv[1], sys.argv[2]]
import paid_helpers, run_eval, spending
from test_run_eval import Prepared, fake

spending.PAID_EXECUTION = True
spending.PROVIDER_LIMIT_DECISION = "tests: no provider limit"
point, agent = sys.argv[4], fake()
real = run_eval.write_json

def die(*arguments, **options):
    os._exit(9)  # killed, with no clean-up of any kind

def write_json(path, value):
    if point == "after-settle" and path.name == "trial.json" and value.get("status") != "started":
        die()  # the run has settled, and the trial's final record is never written
    real(path, value)

run_eval.write_json = write_json
if point == "before-request":
    agent.run = die  # the trial's record says started; nothing has been reserved or sent
elif point == "in-flight":
    paid_helpers.Meter.create = die  # the reservation is on disk and the request has gone out; no answer comes back
run_eval.Harness(root=sys.argv[3], methods={"agent": agent}, prepare=Prepared()).run(
    "development", "dev-1", ["agent"], ["case-001"], 1)
"""


@pytest.mark.parametrize("point, events, counts", [
    ("before-request", [], "0"),            # nothing was reserved, so nothing can have been sent
    ("in-flight", ["reserve"], "2.00"),     # the run stays open at its whole cap
    ("after-settle", ["reserve", "settle"], "0.5"),
])
def test_a_harness_killed_at_any_point_is_resumed_without_sending_again(project, tmp_path, point, events, counts):
    start = len(ledger_entries(project))
    script = tmp_path / "kill_harness.py"
    script.write_text(HARNESS_KILL, encoding="utf-8")
    done = subprocess.run([sys.executable, str(script), str(ROOT / "scripts"), str(ROOT / "tests"), str(project),
                           point], capture_output=True, text=True, timeout=300)
    assert done.returncode == 9, done.stderr[-3000:]
    entries = ledger_entries(project)
    assert [entry["event"] for entry in entries[start:]] == events
    assert trial_record(project)["status"] == "started" and counted(project) == Decimal(counts)
    agent = fake()
    result = harness(project, agent).run("development", "dev-1", ["agent"], ["case-001"], 1)  # the lock was freed
    assert result["status"] == "stopped" and result["ran"] == 0 and agent.calls == []
    trial = trial_record(project)
    assert trial["status"] == "interrupted" and ledger_entries(project) == entries
    if events:
        assert trial["ledger"]["reserve_seq"] == entries[start]["seq"]
        assert trial["ledger"]["settle_seq"] == (entries[-1]["seq"] if "settle" in events else None)
        assert Decimal(trial["ledger"]["counted_usd"]) == Decimal(counts)
    else:
        assert trial["ledger"] is None
    assert harness(project, agent).score("development", "dev-1")["groups"][0]["no_report"] == 1


HARNESS_PAUSE = r"""
import sys
sys.path[:0] = [sys.argv[1], sys.argv[2]]
import run_eval, spending
from test_run_eval import Prepared, fake

spending.PAID_EXECUTION = True
spending.PROVIDER_LIMIT_DECISION = "tests: no provider limit"
agent = fake()
real = agent.run

def run(bundle, output, session):
    print("inside", flush=True)
    sys.stdin.readline()  # the parent's own harness tries the same evaluation meanwhile
    real(bundle, output, session)

agent.run = run
result = run_eval.Harness(root=sys.argv[3], methods={"agent": agent}, prepare=Prepared()).run(
    "development", "dev-1", ["agent"], ["case-001"], 1)
print(result["status"], flush=True)
"""


def test_two_harnesses_on_one_evaluation_run_its_trial_once(project, tmp_path, capsys):
    script = tmp_path / "pause_harness.py"
    script.write_text(HARNESS_PAUSE, encoding="utf-8")
    first = subprocess.Popen([sys.executable, str(script), str(ROOT / "scripts"), str(ROOT / "tests"), str(project)],
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        assert first.stdout.readline().strip() == "inside"  # the first harness holds the lock, inside the trial
        before = sorted(path for path in project.rglob("*") if ".git" not in path.parts)
        code = run_eval.main(["run", "--split", "development", "--evaluation", "dev-1", "--methods", "agent",
                              "--cases", "case-001", "--trials", "1"], root=project)
        said = json.loads(capsys.readouterr().out)
        assert code == 2 and said == {"type": "refused", "reason": spending.BUSY}
        assert sorted(path for path in project.rglob("*") if ".git" not in path.parts) == before
        out, err = first.communicate("go\n", timeout=300)
        assert first.returncode == 0 and out.strip() == "finished", err[-3000:]
    finally:
        if first.poll() is None:
            first.kill()
            first.wait(timeout=30)
    events = [(entry["event"], entry.get("run")) for entry in ledger_entries(project)][-2:]
    key = run_eval.ledger_key("development", "dev-1", "agent", "case-001", 1)
    assert events == [("reserve", key), ("settle", key)] and ledger_entries(project)[-1]["requests_sent"] == 1
    assert trial_record(project)["status"] == "finished"


def test_deleting_the_evaluations_folder_changes_no_total_and_starts_no_trial_again(project):
    agent = fake(cost=0.5)
    harness(project, agent).run("development", "dev-1", ["agent"], ["case-001"], 1)
    entries = ledger_entries(project)
    shutil.rmtree(project / "work")  # everything the harness wrote outside .git
    assert counted(project) == Decimal("0.5")
    result = harness(project, agent).run("development", "dev-1", ["agent"], ["case-001"], 1)
    assert result["status"] == "stopped" and "already holds a run for agent/case-001/trial-1" in result["reason"]
    assert len(agent.calls) == 1 and ledger_entries(project) == entries
    assert not (evaluation_dir(project) / "trials").exists()  # no record of a trial that never started


def test_a_trial_that_ran_only_on_a_reconciled_history_never_starts_again(project, tmp_path):
    # The review's case: the trial's run is in a copy of another history, not in this ledger. Before the fix,
    # reconcile counted its cost but forgot its key, and the harness ran the trial a second time.
    shared = spending.ledger_path(project).read_bytes()
    agent = fake(cost=0.5)
    harness(project, agent).run("development", "dev-1", ["agent"], ["case-001"], 1)
    copy = tmp_path / "other-history.jsonl"
    copy.write_bytes(spending.ledger_path(project).read_bytes())
    spending.ledger_path(project).write_bytes(shared)  # this history never had the run...
    attest(project)  # ...and went on without it
    shutil.rmtree(project / "work")
    entry = spending.reconcile(project, copy, Decimal("0"), note="the trial ran on the other history")
    assert entry["copy_runs"] == ["eval/development/dev-1/agent/case-001/trial-1"]
    assert counted(project) == Decimal("0.5")
    entries = ledger_entries(project)
    result = harness(project, agent).run("development", "dev-1", ["agent"], ["case-001"], 1)
    assert result["status"] == "stopped" and "already holds a run for agent/case-001/trial-1" in result["reason"]
    assert len(agent.calls) == 1 and ledger_entries(project) == entries
    problems = harness(project, agent).ledger_problems("development", "dev-1", [])
    assert problems == [f"run eval/development/dev-1/agent/case-001/trial-1 of this evaluation ran on another history "
                        f"(reconciled in ledger entry {entry['seq']}), so these trial records cannot account for it"]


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


def test_a_paid_trial_starts_only_if_its_cap_still_fits_in_the_budget(project, monkeypatch):
    development_budget(monkeypatch, 3.0)
    agent = fake(cost=0.5)
    result = harness(project, agent).run("development", "dev-1", ["agent"], ["case-001"], 3)
    # 0.5 spent after one; 0.5 + 2.0 fits; 1.0 + 2.0 fits; three trials, $1.50.
    assert result["ran"] == 3
    result = harness(project, fake(cost=0.5)).run("development", "dev-2", ["agent"], ["case-001"], 1)
    assert result["status"] == "stopped_for_budget" and result["ran"] == 0  # 1.5 + 2.0 > 3.0
    assert "budget" in result["reason"] and not (evaluation_dir(project, name="dev-2") / "trials").exists()


def test_spending_counts_every_evaluation_in_both_splits(project):
    freeze(project, fake(cost=1.25))
    harness(project, fake(cost=1.0)).run("holdout", "hold-1", ["agent"], ["holdout-001"], 1)
    assert counted(project) == Decimal("8.50")  # six paid development trials at 1.25, one holdout trial at 1.00
    runs = spending.read_ledger(project).state.runs
    assert {key: run["split"] for key, run in runs.items()} == {
        **{f"eval/development/dev-final/agent/{case}/trial-{n}": "development"
           for case in ("case-001", "case-002") for n in (1, 2, 3)},
        "eval/holdout/hold-1/agent/holdout-001/trial-1": "holdout"}


def test_a_method_whose_cap_is_over_two_dollars_is_refused(project):
    agent = fake()
    agent.max_cost_usd = 2.5
    with pytest.raises(Refused, match="2.00"):
        harness(project, agent).run("development", "dev-1", ["agent"], ["case-001"], 1)


def test_unpaid_methods_run_whatever_the_budget(project, monkeypatch):
    development_budget(monkeypatch, 0)
    result = harness(project, fake("other", paid=False, cost=0.0)).run(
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


FULL_MATRIX = (("agent", "deterministic", "oneshot"), ("case-001", "case-002"), 3)


def freeze(project, *methods, names=("dev-final",), annotated=False, matrix=FULL_MATRIX) -> str:
    """The freeze procedure: the last development evaluation on commit F, scored and exported, the export
    committed, F tagged. `names` may run more than one evaluation on F. By default each runs the full matrix:
    every development case of the project, the three methods, three trials. A method not given is a free stand-in."""
    given = {m.name: m for m in methods}
    names_run, cases, trials = matrix
    every = [given.get(name) or (fake() if name == "agent" else fake(name, paid=False, cost=0.0))
             for name in names_run]
    h = harness(project, *every)
    for name in names:
        h.run("development", name, list(names_run), list(cases), trials)
        h.score("development", name)
    frozen = git(project, "rev-parse", "HEAD")
    for name in names:
        h.export("development", name)
    git(project, "add", "-A")
    git(project, "commit", "-q", "-m", "export")
    git(project, "tag", *(["-a", "-m", "the freeze"] if annotated else []), "phase-4-freeze", frozen)
    return frozen


def commit_change(project, name, text, message="after the freeze"):
    path = project / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    git(project, "add", "-A")
    git(project, "commit", "-q", "-m", message)


def holdout_run(project, method=None):
    return harness(project, method or fake()).run("holdout", "hold-1", ["agent"], ["holdout-001"], 1)


def test_a_holdout_evaluation_needs_the_freeze_tag_in_its_history(project):
    with pytest.raises(Refused, match="phase-4-freeze"):
        holdout_run(project)
    assert not evaluation_dir(project, "holdout", "hold-1").exists()


def test_a_holdout_evaluation_runs_on_the_frozen_system_with_only_the_allowed_additions(project):
    freeze(project)
    commit_change(project, "evals/holdout/holdout-002/case.json", '{"base_commit": "0000000"}\n')
    commit_change(project, "IMPLEMENTATION_LOG.md", "The freeze was tagged.\n")
    prepare = Prepared()
    result = harness(project, fake(), prepare=prepare).run("holdout", "hold-1", ["agent"], ["holdout-001"], 1)
    assert result["status"] == "finished" and prepare.calls == [("holdout-001", "holdout")]


def test_a_tag_without_an_export_of_the_frozen_commit_is_refused(project):
    # Review B1: the tag alone is not a freeze. The export of the evaluation run on the frozen commit says what was.
    git(project, "tag", "phase-4-freeze")
    with pytest.raises(Refused, match="no committed development export ran on"):
        holdout_run(project)


def test_the_first_evaluation_is_the_reference_when_tuning_changed_nothing(project):
    freeze(project, names=("dev-1",))
    assert holdout_run(project)["status"] == "finished"


def test_an_annotated_tag_names_its_commit(project):
    # An annotated tag is an object of its own. The check compares the commit it names.
    freeze(project, annotated=True)
    assert holdout_run(project)["status"] == "finished"


def test_two_exports_of_the_frozen_commit_are_refused(project):
    freeze(project, names=("dev-1", "dev-final"))
    with pytest.raises(Refused, match=r"more than one .*\(dev-1, dev-final\)"):
        holdout_run(project)


# The reference must be the whole development evaluation, scored: an acceptance check or a partial evaluation
# that ran on the frozen commit does not record what was frozen.
@pytest.mark.parametrize("matrix, problem", [
    ((("agent",), ("case-001",), 1), "methods"),                                    # an acceptance check
    ((("agent", "oneshot"), ("case-001", "case-002"), 3), "methods"),               # a method left out
    ((("agent", "deterministic", "oneshot"), ("case-001",), 3), "cases"),           # a case left out
    ((("agent", "deterministic", "oneshot"), ("case-001", "case-002"), 2), "trials"),  # too few trials
], ids=["acceptance-check", "two-methods", "one-case", "two-trials"])
def test_a_partial_evaluation_on_the_frozen_commit_is_not_a_reference(project, matrix, problem):
    freeze(project, matrix=matrix)
    with pytest.raises(Refused, match=rf"no complete, scored development evaluation ran on .*dev-final: .*{problem}"):
        holdout_run(project)
    assert not evaluation_dir(project, "holdout", "hold-1").exists()


def test_a_partial_evaluation_beside_the_complete_one_does_not_count_as_a_second_reference(project):
    methods, cases, trials = FULL_MATRIX
    h = harness(project, fake(), fake("deterministic", paid=False, cost=0.0), fake("oneshot", paid=False, cost=0.0))
    h.run("development", "accept-1", ["agent"], ["case-001"], 1)  # an acceptance check, on the frozen commit
    h.run("development", "dev-final", list(methods), list(cases), trials)
    for name in ("accept-1", "dev-final"):
        h.score("development", name)
    frozen = git(project, "rev-parse", "HEAD")
    for name in ("accept-1", "dev-final"):
        h.export("development", name)
    git(project, "add", "-A")
    git(project, "commit", "-q", "-m", "export")
    git(project, "tag", "phase-4-freeze", frozen)
    assert holdout_run(project)["status"] == "finished"


@pytest.mark.parametrize("damage, problem", [
    (lambda ref: (ref / "trials" / "agent" / "case-002" / "trial-3" / "score.json").unlink(), "agent/case-002/trial-3"),
    (lambda ref: (ref / "aggregate.json").unlink(), "aggregate.json"),
    (lambda ref: (ref / "scoring.json").write_text(
        (ref / "scoring.json").read_text(encoding="utf-8").replace('"evaluation_manifest_sha256": "',
                                                                    '"evaluation_manifest_sha256": "0'),
        encoding="utf-8"), "scoring.json belongs to another manifest"),
    (lambda ref: (ref / "aggregate.json").write_text(
        (ref / "aggregate.json").read_text(encoding="utf-8").replace('"scoring_sha256": "', '"scoring_sha256": "0'),
        encoding="utf-8"), "aggregate.json does not hold"),
    (lambda ref: (ref / "aggregate.json").write_text(json.dumps(
        (lambda a: a | {"provenance": a["provenance"] | {"scores": {
            label: digest for label, digest in a["provenance"]["scores"].items() if label != "agent/case-001/trial-2"}}})(
            read(ref / "aggregate.json")), indent=2) + "\n", encoding="utf-8"), "aggregate.json does not hold"),
    (lambda ref: (ref / "trials" / "oneshot" / "case-001" / "trial-1" / "score.json").write_text(
        "{}\n", encoding="utf-8"), "oneshot/case-001/trial-1"),
], ids=["score-missing", "aggregate-missing", "scoring-of-another-manifest", "aggregate-of-another-scoring",
        "aggregate-without-a-trial", "score-changed"])
def test_a_reference_that_is_not_scored_throughout_is_refused(project, damage, problem):
    freeze(project)
    reference = project / "results" / "development" / "dev-final"
    damage(reference)
    git(project, "add", "-A")
    git(project, "commit", "-q", "-m", "damage the export")
    with pytest.raises(Refused, match=rf"no complete, scored development evaluation ran on .*{problem}"):
        holdout_run(project)


def test_a_one_character_change_to_a_frozen_file_is_refused(project):
    freeze(project)
    prompt = (project / "agent" / "prompt.md").read_text(encoding="utf-8")
    commit_change(project, "agent/prompt.md", prompt + "x")
    with pytest.raises(Refused, match="agent/prompt.md"):
        holdout_run(project)
    assert not evaluation_dir(project, "holdout", "hold-1").exists()


def test_a_new_file_outside_the_allowed_paths_is_refused(project):
    # No list of hashed files knows about a new file. The diff from the frozen commit does.
    freeze(project)
    commit_change(project, "scripts/new_helper.py", "HELP = True\n")
    with pytest.raises(Refused, match="scripts/new_helper.py"):
        holdout_run(project)


def test_a_moved_tag_is_refused(project):
    freeze(project)
    git(project, "tag", "-f", "phase-4-freeze", "HEAD")
    with pytest.raises(Refused, match="no committed development export ran on"):
        holdout_run(project)


def test_frozen_files_are_hashed_again_whatever_the_diff_says(project):
    # The hashes hold even when the tag and the manifest's commit agree: here the manifest was edited, and the
    # scoring and aggregate records rewritten to match it, so the export is still complete and scored.
    freeze(project)
    reference = project / "results" / "development" / "dev-final"
    manifest = read(reference / "manifest.json")
    manifest["files"]["agent/settings.json"] = "0" * 64
    (reference / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    scoring = read(reference / "scoring.json")
    scoring["evaluation_manifest_sha256"] = hashlib.sha256((reference / "manifest.json").read_bytes()).hexdigest()
    (reference / "scoring.json").write_text(json.dumps(scoring, indent=2) + "\n", encoding="utf-8")
    aggregate = read(reference / "aggregate.json")
    aggregate["provenance"]["scoring_sha256"] = hashlib.sha256((reference / "scoring.json").read_bytes()).hexdigest()
    commit_change(project, "results/development/dev-final/aggregate.json", json.dumps(aggregate, indent=2) + "\n")
    with pytest.raises(Refused, match="agent/settings.json"):
        holdout_run(project)


def test_another_python_is_refused(project, monkeypatch):
    freeze(project)
    monkeypatch.setattr(run_eval.platform, "python_version", lambda: "3.99.0")
    with pytest.raises(Refused, match="python"):
        holdout_run(project)


def test_a_method_configured_otherwise_is_refused(project):
    freeze(project)
    other = fake()
    other.config = {"model": "fake-model", "effort": "max"}
    with pytest.raises(Refused, match="the agent method"):
        holdout_run(project, other)


def test_a_method_that_was_not_frozen_is_refused(project):
    freeze(project)
    with pytest.raises(Refused, match="the other method"):
        harness(project, fake("other", paid=False, cost=0.0)).run("holdout", "hold-1", ["other"], ["holdout-001"], 1)


def test_a_git_failure_while_listing_changes_since_the_freeze_is_reported_as_one(project, monkeypatch):
    freeze(project)
    monkeypatch.setattr(run_eval, "git", failing_git("diff"))
    with pytest.raises(Refused, match="git failed"):
        holdout_run(project)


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


def test_an_evaluation_with_trials_still_to_run_is_not_scored(project, monkeypatch):
    development_budget(monkeypatch, 2.0)
    harness(project, fake(cost=1.5)).run("development", "dev-1", ["agent"], ["case-001"], 2)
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
    assert exported == ["aggregate.json", "manifest.json", "scoring.json", "spending.json", "spending.jsonl",
                        "traces.json",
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


def test_the_agent_method_runs_investigate_through_the_ledger_and_keeps_the_key_out(project):
    clients = []

    def client():
        clients.append(FakeClient(submit()))
        return clients[-1]

    method = run_eval.agent_method(project, client=client)
    assert method.paid and method.max_cost_usd == 2.0 and method.check_rules is False
    assert method.settings["model"] == method.config["model"] == "claude-opus-5-5" and "prompt_sha256" in method.config
    Harness(root=project, methods={"agent": method}, prepare=Prepared()).run(
        "development", "dev-1", ["agent"], ["case-001"], 1)
    folder = evaluation_dir(project)
    run = json.loads((folder / "trials/agent/case-001/trial-1/run.json").read_text(encoding="utf-8"))
    assert run["status"] == "report_accepted" and len(clients) == 1
    settle = ledger_entries(project)[-1]
    assert settle["event"] == "settle" and trial_record(project)["ledger"]["settle_seq"] == settle["seq"]
    assert Decimal(str(run["cost_usd"])) == Decimal(settle["estimated_cost_usd"]).quantize(Decimal("0.000001"))
    assert KEY not in every_file_text(folder) and all(KEY not in json.dumps(call) for call in clients[0].calls)


def test_a_paid_evaluation_without_a_key_is_refused_before_anything_starts(project):
    (project / ".env").write_text("", encoding="utf-8")
    agent = fake()
    with pytest.raises(Refused, match=spending.KEY_NAME):
        harness(project, agent).run("development", "dev-1", ["agent"], ["case-001"], 1)
    assert agent.calls == [] and not evaluation_dir(project).exists()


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


def scripted_agent(project, *scripts):
    """The real agent method, its client replaced by one scripted client per trial."""
    scripts, clients = list(scripts), []

    def client():
        clients.append(FakeClient(*scripts.pop(0)))
        return clients[-1]

    method = run_eval.agent_method(project, client=client)
    method.clients = clients
    return method


def agent_harness(project, method):
    return Harness(root=project, methods={"agent": method}, prepare=Prepared())


def test_paid_methods_are_refused_while_paid_execution_is_off(project, monkeypatch, capsys):
    monkeypatch.setattr(spending, "PAID_EXECUTION", False)  # as committed: test_spending checks that
    agent = fake()
    with pytest.raises(Refused, match="PAID_EXECUTION"):
        Harness(root=project, methods={"agent": agent}, prepare=Prepared()).run("development", "dev-1", ["agent"], ["case-001"], 1)
    assert agent.calls == [] and not evaluation_dir(project).exists()

    def read_the_agent(*arguments, **options):
        raise AssertionError("nothing of the agent may be read")

    monkeypatch.setattr(run_eval, "agent_method", read_the_agent)
    monkeypatch.setattr(spending, "_read_key", read_the_agent)
    assert run_eval.main(RUN_ARGS, root=project) == 2
    assert "PAID_EXECUTION" in json.loads(capsys.readouterr().out)["reason"]


def test_unpaid_methods_run_while_paid_execution_is_disabled(project, monkeypatch):
    monkeypatch.setattr(spending, "PAID_EXECUTION", False)
    other = fake("other", paid=False, cost=0.0)
    result = Harness(root=project, methods={"other": other}, prepare=Prepared()).run(
        "development", "dev-1", ["other"], ["case-001"], 1)
    assert result["status"] == "finished" and len(other.calls) == 1


def test_the_agent_method_records_a_client_that_never_retries(project):
    # An SDK retry is a second request the gate never sees: it could not be counted, so no paid run makes one.
    assert run_eval.agent_method(project).config["client"]["max_retries"] == 0
    assert spending._sdk_client("sk-ant-not-a-real-key", SETTINGS).max_retries == 0


def test_an_api_failure_stops_the_evaluation_and_that_trial_is_never_sent_again(project):
    # Review probe G: before the 4.1 corrections every remaining trial failed the same way and was marked finished.
    agent = scripted_agent(project, [RuntimeError("connection reset")], [submit()], [submit()], [submit()])
    first = agent_harness(project, agent).run("development", "dev-1", ["agent"], ["case-001", "case-002"], 2)
    assert first["status"] == "stopped" and first["trial"] == "agent/case-001/trial-1" and first["ran"] == 1
    trial = trial_record(project)
    assert (trial["status"], trial["run_status"]) == ("uncertain", "api_error") and len(agent.clients) == 1
    # It may have been charged: the ledger counts the request's predicted maximum, at least its 16,000 output tokens.
    assert counted(project) == Decimal(trial["ledger"]["counted_usd"]) > Decimal("0.32")
    again = agent_harness(project, agent).run("development", "dev-1", ["agent"], ["case-001", "case-002"], 2)
    assert again == {**again, "status": "finished", "ran": 3, "skipped": 1} and len(agent.clients) == 4


def test_an_answer_the_loop_could_not_use_is_a_failed_trial_and_stops_the_evaluation(project):
    agent = scripted_agent(project, [reply(text("Pausing."), stop="pause_turn")])
    result = agent_harness(project, agent).run("development", "dev-1", ["agent"], ["case-001"], 2)
    trial = trial_record(project)
    assert result["status"] == "stopped" and result["ran"] == 1
    assert (trial["status"], trial["run_status"]) == ("failed", "api_error")


def test_a_response_over_its_prediction_stops_the_evaluation_until_the_owner_reviews_it(project):
    # The limiter bounds each request by its prediction. An answer that passed it ($2.40 here, on a $2 cap) is kept
    # and counted; it stops the run, and no paid run starts until the ledger records a review.
    agent = fake(cost=0.5, recorded=2.4)
    agent.client = lambda: Scripted(answer(600_000, 0))
    result = harness(project, agent).run("development", "dev-1", ["agent"], ["case-001"], 2)
    assert result["status"] == "stopped" and result["ran"] == 1 and "flagged" in result["reason"]
    assert trial_record(project)["status"] == "finished" and counted(project) == Decimal("2.4")
    with pytest.raises(Refused, match="review --seq"):
        harness(project, fake()).run("development", "dev-1", ["agent"], ["case-001"], 2)
    spending.review(project, spending.read_ledger(project).state.unreviewed()[0], note="compared with the Console")
    assert harness(project, fake()).run("development", "dev-1", ["agent"], ["case-001"], 2)["status"] == "finished"


@pytest.mark.parametrize("cost", [None, -0.5, float("nan"), "0.5"])
def test_a_paid_trial_without_a_trustworthy_cost_stops_the_run_and_the_ledger_still_counts_it(project, cost):
    # Before the 4.1 corrections a missing cost counted as $0, a negative one lowered the total, and text crashed.
    # Spending is the ledger's now: what the run record says cannot lower it.
    result = harness(project, fake(cost=0.5, recorded=cost)).run("development", "dev-1", ["agent"], ["case-001"], 2)
    assert result["status"] == "stopped" and result["ran"] == 1 and "cost" in result["reason"]
    assert trial_record(project)["status"] == "failed" and counted(project) == Decimal("0.5")


def test_a_finished_trial_whose_run_record_became_unreadable_is_never_scored(project):
    # Review probe J: a cut-off run.json crashed the spending and the scoring with a JSON error. The ledger counts
    # spending now, so the run goes on; scoring refuses the changed record.
    harness(project, fake()).run("development", "dev-1", ["agent"], ["case-001"], 1)
    write(evaluation_dir(project) / "trials/agent/case-001/trial-1/run.json", '{"status": "report_acc')
    with pytest.raises(Refused, match="case-001"):
        harness(project, fake()).score("development", "dev-1")
    agent = fake()
    assert harness(project, agent).run("development", "dev-1", ["agent"], ["case-001"], 1)["status"] == "finished"
    assert agent.calls == []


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


def test_the_budget_cannot_be_set_from_the_command_line(project):
    # The $40 and the reserve are spending.py's committed policy; 4.1 took a --budget of at most $40.
    with pytest.raises(SystemExit) as stopped:
        run_eval.main(RUN_ARGS + ["--budget", "100"], root=project)
    assert stopped.value.code == 2 and not evaluation_dir(project).exists()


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
    development_budget(monkeypatch, 2.0)
    first = harness(project, fake(cost=1.5)).run("development", "dev-1", ["agent"], ["case-001"], 2)
    assert first["status"] == "stopped_for_budget"
    installed = {**run_eval.installed_packages(), "left-pad": "1.0.0"}
    monkeypatch.setattr(run_eval, "installed_packages", lambda: dict(installed))
    development_budget(monkeypatch, 4.0)
    assert harness(project, fake(cost=1.5)).run("development", "dev-1", ["agent"], ["case-001"], 2)["status"] == "finished"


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


@pytest.mark.parametrize("tamper", ["unlinked", "other-run", "estimate", "unpaid", "no-ledger", "sent-unreserved",
                                    "cost", "extra-run"])
def test_scoring_refuses_trial_records_and_ledger_runs_that_do_not_match(project, tamper):
    # Both directions: every paid trial's link must be a run the ledger holds, as the ledger holds it, and every run
    # the ledger holds for this evaluation must be linked by its trial.
    harness(project, fake(cost=0 if tamper == "sent-unreserved" else 0.5)).run(
        "development", "dev-1", ["agent"], ["case-001"], 1)
    trial_dir = evaluation_dir(project) / "trials/agent/case-001/trial-1"
    trial = read(trial_dir / "trial.json")
    if tamper in ("sent-unreserved", "cost"):  # the run record changed, and the trial's hashes with it
        run = read(trial_dir / "run.json")
        if tamper == "cost":
            run["cost_usd"] = 0.4
        else:
            run["api_requests"] = {"sent": 1, "answered": 1}
        write(trial_dir / "run.json", json.dumps(run) + "\n")
        trial["outputs"] = run_eval.output_hashes(trial_dir)
    elif tamper == "extra-run":
        with spending.paid_run(project, run="eval/development/dev-1/agent/case-001/trial-2", split="development",
                               purpose="a test", settings=SETTINGS, client=Meter()) as session:
            spend(session, 0.1)
    elif tamper == "unpaid":
        trial["paid"] = False
    elif tamper == "no-ledger":
        spending.ledger_path(project).unlink()
    elif tamper == "unlinked":
        trial["ledger"] = None
    else:
        trial["ledger"] = {**trial["ledger"], **({"reserve_seq": 99} if tamper == "other-run"
                                                 else {"estimated_cost_usd": "0.4"})}
    write(trial_dir / "trial.json", json.dumps(trial) + "\n")
    with pytest.raises(Refused, match="spending ledger do not match"):
        harness(project, fake()).score("development", "dev-1")
    assert not (evaluation_dir(project) / "aggregate.json").exists()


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
    assert exported == ["aggregate.json", "manifest.json", "scoring.json", "spending.json", "spending.jsonl",
                        "traces.json",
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
