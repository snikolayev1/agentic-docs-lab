"""Run an evaluation: methods × cases × trials, reproducibly, within the budget.

    python scripts/run_eval.py run --split development --evaluation dev-1 --methods agent --cases case-001 case-002 --trials 3
    python scripts/run_eval.py score --split development --evaluation dev-1
    python scripts/run_eval.py verify --split development --evaluation dev-1
    python scripts/run_eval.py export --split development --evaluation dev-1

Paid methods are refused until milestone 4.2 adds the execution lock and the
budget enforcement they need (PAID_EXECUTION). Methods that cost nothing run.

Everything is written under work/evaluations/<split>/<evaluation>/, which Git ignores:

    manifest.json                       what was run, on what, with what: fixed at the start
    bundles/<case>/                     each case prepared from scratch, once
    listings/<case>.tsv                 each bundle's files and their SHA-256; the manifest holds its digest
    trials/<method>/<case>/trial-<n>/   trial.json, and what the method wrote (run.json, report.json, ...)
    scoring.json, aggregate.json        what scored the evaluation, and the counts, from `score`

`run` refuses a dirty working tree, installed packages that differ from
requirements.lock.txt, and evidence that cannot be evaluated: an investigation
that is not complete, or behavior or the specification not compared.

A trial's record is written when it starts, and again, last, when it ends: the
second is the authoritative record of the trial. Its status is one of
    finished      the method ran and its run record holds a measured outcome
    failed        the method raised, left no usable run record, or the API's answer could not be used
    uncertain     an API request failed after it may have been sent: whether it was charged is unknown
    invalid       a secret of the method was found in what it wrote
    interrupted   found still started by a later run: the process stopped during the trial
Any status but finished stops the run, so one fault cannot fail every trial in
turn. A trial with a record is never run again, so no request is repeated:
after a stop, find the cause, then run again to go on with the trials not yet run.

A paid trial starts only if its cap still fits in the Phase 4 budget, counted
over every evaluation in both splits. A finished trial counts at its recorded
cost. Any other paid trial counts at its cap, or at its cost if higher. A record
that cannot be read stops the count. These are estimates from token counts.

Splits are never mixed: an evaluation has one split, its cases come from that
split's folder (evals/cases or evals/holdout), and `score` reads only that
folder's answer keys. `run` never reads an answer key. A holdout evaluation
needs the tag phase-4-freeze in the commit's history.

`score` refuses a dirty working tree, and any trial whose record, files,
bundle or manifest do not match. It records what scored (scoring.json), scores
finished trials from their files, and every other trial as no report.

`export` checks those links again, and that the aggregate is what the scores
give. It copies into results/<split>/<evaluation>/ the manifest, the scoring
record, the aggregate and each trial's record and score, with the run record and
report of finished trials, and the SHA-256 of every file it leaves behind.

Exit codes: 0 done; 1 stopped (the budget, a trial that did not finish, or a
verification that found differences); 2 refused.
"""

import argparse
import hashlib
import json
import math
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from importlib import metadata
from pathlib import Path
from typing import Callable

import aggregate_scores
import bundle_tools
import score_report
from investigate import write_atomically

ROOT = Path(__file__).resolve().parents[1]
FORMAT = 1
SPLITS = {"development": "evals/cases", "holdout": "evals/holdout"}
FREEZE_TAG = "phase-4-freeze"
BUDGET_USD = 40.0
PER_RUN_CAP_USD = 2.0
# Off until milestone 4.2: a paid evaluation needs one process at a time and spending it can rely on.
PAID_EXECUTION = False
PAID_DISABLED = ("paid methods are disabled until milestone 4.2 adds the execution lock and the budget "
                 "enforcement they need: no paid evaluation runs before then")
# An SDK retry is a request the harness never sees, so it could not be counted: an evaluation makes none.
EVALUATION_MAX_RETRIES = 0
PLANNED = {"deterministic": "4.3", "oneshot": "4.4"}
NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,39}")
TERMINAL = ("finished", "failed", "uncertain", "invalid", "interrupted")
# Run statuses that measure the method. Any other ends the trial as failed, uncertain or invalid.
MEASURED = {"report_accepted", "report_rejected", "no_report", "refused", "budget_exhausted", "turn_too_long"}
# Hashed into the manifest. The commit pins every file; these hashes let a reader check the parts that decide a result.
HASHED = ["requirements.lock.txt", "evals/SCORING.md", "evals/observe.json", "agent/prompt.md", "agent/settings.json"]
HASHED_SCRIPTS = ["score_report.py", "aggregate_scores.py", "report_rules.py", "drift_schema.py", "changed_coverage.py",
                  "bundle_tools.py", "investigate.py", "prepare_case.py", "build_case.py", "supervise_runs.py",
                  "run_requests.py", "plan_requests.py", "compare_runs.py", "run_eval.py"]
# What decides a score, hashed into scoring.json when the evaluation is scored.
SCORING_FILES = ["evals/SCORING.md", "scripts/score_report.py", "scripts/aggregate_scores.py",
                 "scripts/report_rules.py", "scripts/drift_schema.py", "scripts/bundle_tools.py", "scripts/run_eval.py"]
RECORDS = {"trial.json", "score.json"}  # the harness's own files in a trial folder
EXPORTED = ["trial.json", "run.json", "report.json", "score.json"]


class Refused(Exception):
    pass


@dataclass
class Method:
    """One way of producing a report. `run(bundle, output)` writes run.json, and report.json if it has one.

    run.json carries status, reason, report_attempts, turns, usage and cost_usd, as the agent's does, and
    api_requests ({"sent", "answered"}) when the method calls an API.
    """

    name: str
    run: Callable[[Path, Path], None]
    paid: bool
    max_cost_usd: float
    check_rules: bool  # True when the method's reports were not checked by report_rules before acceptance
    config: dict  # recorded in the manifest: model and request settings, never a secret
    secrets: tuple = field(default=())


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def write_json(path: Path, value) -> None:
    write_atomically(path, json.dumps(value, indent=2, sort_keys=True, ensure_ascii=False) + "\n")


def read_json(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def read_record(path: Path, what: str) -> dict:
    """A record the harness wrote. One that cannot be read is refused, never guessed at."""
    try:
        value = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        value = None
    if not isinstance(value, dict):
        raise Refused(f"the {what} cannot be read. Nothing was changed: restore it, or find out what damaged it")
    return value


def read_run(trial_dir: Path) -> dict | None:
    """The method's run record, or None if it is missing or unreadable."""
    try:
        value = json.loads((trial_dir / "run.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def is_amount(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def check_budget(budget) -> None:
    if not is_amount(budget) or not 0 <= budget <= BUDGET_USD:
        raise Refused(f"the budget must be a number from 0 to {BUDGET_USD:.2f} USD, the Phase 4 budget, not {budget!r}")


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def hashed_files(root: Path) -> list[str]:
    return HASHED + [f"scripts/{name}" for name in HASHED_SCRIPTS]


def git(root: Path, *arguments) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(root), *arguments], capture_output=True, text=True)


def git_state(root: Path) -> tuple[dict, list[str]]:
    commit = git(root, "rev-parse", "HEAD")
    if commit.returncode != 0:
        raise Refused("the project is not a Git repository with a commit")
    status = git(root, "status", "--porcelain=v1", "--untracked-files=all")
    if status.returncode != 0:
        raise Refused(f"git status failed (exit {status.returncode}), so the working tree cannot be shown to be clean")
    changes = [line for line in status.stdout.splitlines() if line.strip()]
    return {"commit": commit.stdout.strip(), "clean": not changes}, changes


def clean_state(root: Path, doing: str) -> dict:
    info, changes = git_state(root)
    if changes:
        raise Refused(f"the working tree has changes, so the commit would not be the code that {doing}: "
                      + "; ".join(changes[:5]))
    return info


# --- The environment ---


def normal_name(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def locked_packages(root: Path) -> dict:
    """requirements.lock.txt as {normalized name: version}. Every line must be name==version."""
    path = Path(root) / "requirements.lock.txt"
    if not path.is_file():
        raise Refused("requirements.lock.txt is missing")
    locked = {}
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        line = line.split("#", 1)[0].strip()
        if not line:
            continue
        match = re.fullmatch(r"([A-Za-z0-9][A-Za-z0-9._-]*)==([A-Za-z0-9.+!_-]+)", line)
        if not match:
            raise Refused(f"requirements.lock.txt line {number} is not name==version")
        locked[normal_name(match[1])] = match[2]
    return dict(sorted(locked.items()))


def installed_packages() -> dict:
    found = {}
    for distribution in metadata.distributions():
        name = distribution.metadata["Name"]
        if name:
            found[normal_name(name)] = distribution.version
    return dict(sorted(found.items()))


def environment(root: Path) -> dict:
    """Python, the system, and every installed package: the locked ones, and the rest apart."""
    installed, locked = installed_packages(), locked_packages(root)
    return {"python": platform.python_version(), "implementation": platform.python_implementation(),
            "os": platform.platform(), "machine": platform.machine(),
            "lockfile_sha256": sha256((Path(root) / "requirements.lock.txt").read_bytes()),
            "locked": {name: installed.get(name) for name in locked},
            "unlocked": {name: version for name, version in installed.items() if name not in locked}}


def environment_problems(root: Path, recorded: dict) -> list[str]:
    """Locked packages that are missing or at another version. An extra package is recorded, not refused."""
    problems = []
    for name, version in locked_packages(root).items():
        have = recorded["locked"].get(name)
        if have is None:
            problems.append(f"{name} {version} is locked but not installed")
        elif have != version:
            problems.append(f"{name} is {have}, but requirements.lock.txt says {version}")
    return problems


def comparable(recorded: dict) -> dict:
    """What a resume must find unchanged: everything but the unlocked extras."""
    return {key: value for key, value in recorded.items() if key != "unlocked"}


# --- Files and bundles ---


def file_hashes(root: Path) -> dict:
    hashes = {}
    for name in hashed_files(root):
        path = root / name
        hashes[name] = sha256(path.read_bytes()) if path.is_file() else None
    return hashes


def bundle_files(folder: Path) -> dict:
    return {path.relative_to(folder).as_posix(): sha256(path.read_bytes())
            for path in sorted(folder.rglob("*")) if path.is_file()}


def bundle_listing(folder: Path) -> tuple[dict, str]:
    files = bundle_files(folder)
    return files, "".join(f"{name}\t{digest}\n" for name, digest in sorted(files.items()))


def bundle_digest(folder: Path) -> dict:
    files, listing = bundle_listing(folder)
    return {"files": len(files), "sha256": sha256(listing.encode("utf-8"))}


def output_hashes(trial_dir: Path) -> dict:
    """The SHA-256 of every file a method left in its trial folder, so a later change or addition shows."""
    if not trial_dir.is_dir():
        return {}
    return {path.relative_to(trial_dir).as_posix(): sha256(path.read_bytes())
            for path in sorted(trial_dir.rglob("*"))
            if path.is_file() and not (path.parent == trial_dir and path.name in RECORDS)}


def spent(evaluations: Path) -> float:
    """Estimated spending over every trial of every evaluation in both splits.

    A finished trial counts at its recorded cost. Any other paid trial counts at its cap, or at its recorded
    cost if higher: it may have been charged for requests that left no usage behind. Spending that cannot be
    established is refused, never guessed.
    """
    total = 0.0
    evaluations = Path(evaluations)
    for trial_file in sorted(evaluations.glob("*/*/trials/*/*/trial-*/trial.json")):
        label = trial_file.parent.relative_to(evaluations).as_posix()
        trial = read_record(trial_file, f"trial record of {label}")
        if not trial.get("paid"):
            continue
        cap = trial.get("max_cost_usd")
        if not is_amount(cap) or cap < 0:
            raise Refused(f"spending cannot be established: the trial record of {label} has no usable cap")
        run = read_run(trial_file.parent)
        cost = run.get("cost_usd") if run else None
        usable = is_amount(cost) and cost >= 0
        if trial.get("status") == "finished":
            if not usable:
                raise Refused(f"spending cannot be established: the run record of the finished trial {label} "
                              "has no usable cost")
            total += cost
        else:
            total += max(cap, cost) if usable else cap
    return total


def scrub_secrets(folder: Path, secrets) -> list[str]:
    """Remove every file in `folder` that holds one of `secrets`. Returns the removed names."""
    secrets = [secret for secret in secrets if secret]
    removed = []
    for path in sorted(folder.rglob("*")):
        if path.is_file() and path.name != "trial.json":
            content = path.read_bytes()
            if any(secret.encode("utf-8") in content for secret in secrets):
                path.unlink()
                removed.append(path.relative_to(folder).as_posix())
    return removed


def outcome(method: Method, error, removed: list, run: dict | None, trial_dir: Path) -> tuple[str, str | None]:
    """A trial's status when its method returns, and why it did not finish."""
    if removed:
        return "invalid", "a secret of the method was found in " + ", ".join(removed) + "; those files were removed"
    if error is not None:
        return "failed", f"the method raised {type(error).__name__}"
    if run is None:
        return "failed", "the method left no readable run.json"
    status = run.get("status")
    reason = run.get("reason")
    detail = f" ({reason[:300]})" if isinstance(reason, str) and reason else ""
    if status == "api_error":
        requests = run.get("api_requests")
        sent, answered = (requests.get("sent"), requests.get("answered")) if isinstance(requests, dict) else (None, None)
        if isinstance(sent, int) and not isinstance(sent, bool) and sent == answered:
            return "failed", "the API answered, but the answer could not be used" + detail
        return "uncertain", "an API request failed after it may have been sent, so its charge is unknown" + detail
    if status == "invalid":
        return "invalid", "the run record says the run is invalid" + detail
    if status not in MEASURED:
        return "failed", f"the run record's status {status!r} is not a measured outcome"
    if (status == "report_accepted") != (trial_dir / "report.json").is_file():
        return "failed", f"the run record says {status}, which does not match the report.json found"
    if method.paid and not (is_amount(run.get("cost_usd")) and run["cost_usd"] >= 0):
        return "failed", "the run record has no usable cost, so its spending cannot be counted"
    return "finished", None


def default_prepare(case_id: str, destination: Path, cases_dir: Path) -> None:
    import prepare_case
    prepare_case.prepare(case_id, destination, cases_dir=cases_dir)


def evaluation_client(key: str, settings: dict):
    import investigate
    return investigate.default_client(key, settings, max_retries=EVALUATION_MAX_RETRIES)


def agent_method(root: Path = ROOT, env_file: Path | None = None, client_factory=None) -> Method:
    """The investigation agent (scripts/investigate.py). The key is read here, and goes only to the client."""
    import anthropic

    import investigate

    settings = investigate.load_settings(root / "agent" / "settings.json")
    prompt = (root / "agent" / "prompt.md").read_text(encoding="utf-8")
    key = investigate.read_api_key(Path(env_file) if env_file else root / ".env")
    if not key:
        raise Refused(f"no {investigate.KEY_NAME} in the env file. Put your key in .env (see .env.example)")
    factory = client_factory or evaluation_client

    def run(bundle: Path, output: Path) -> None:
        investigate.investigate(bundle_tools.Bundle(bundle), output, settings, prompt, factory(key, settings),
                                secrets=(key,))

    config = {
        "provider": "anthropic", "sdk_version": anthropic.__version__,
        "model": settings["model"], "effort": settings["effort"], "settings": settings,
        "client": {"max_retries": EVALUATION_MAX_RETRIES, "timeout_seconds": settings["request_timeout_seconds"]},
        "prompt_sha256": sha256(prompt.encode("utf-8")),
        "tools_sha256": sha256(json.dumps(bundle_tools.TOOLS, sort_keys=True).encode("utf-8")),
        "credentials": f"{investigate.KEY_NAME}, read from the env file at run time and never recorded",
    }
    return Method(name="agent", run=run, paid=True, max_cost_usd=settings["max_cost_usd"], check_rules=False,
                  config=config, secrets=(key,))


class Harness:
    def __init__(self, root: Path = ROOT, methods: dict | None = None, prepare=None, budget: float = BUDGET_USD,
                 evaluations: Path | None = None, paid_execution: bool | None = None):
        self.root = Path(root)
        self.methods = dict(methods or {})
        self.prepare = prepare or default_prepare
        self.budget = budget
        self.evaluations = Path(evaluations) if evaluations else self.root / "work" / "evaluations"
        self.paid_execution = PAID_EXECUTION if paid_execution is None else paid_execution

    # --- Checks ---

    def folder(self, split: str, evaluation: str) -> Path:
        if split not in SPLITS:
            raise Refused(f"unknown split {split!r}: use one of {', '.join(SPLITS)}")
        if not isinstance(evaluation, str) or not NAME.fullmatch(evaluation):
            raise Refused("an evaluation name is 1 to 40 lower-case letters, digits and hyphens, starting with a letter or digit")
        return self.evaluations / split / evaluation

    def cases_dir(self, split: str) -> Path:
        return self.root / SPLITS[split]

    def method(self, name: str) -> Method:
        if name in PLANNED:
            raise Refused(f"the {name} method is built in milestone {PLANNED[name]}, not yet")
        if name == "agent" and name not in self.methods:
            if not self.paid_execution:  # refused before the key is read
                raise Refused(PAID_DISABLED)
            self.methods["agent"] = agent_method(self.root)
        if name not in self.methods:
            raise Refused(f"unknown method {name!r}")
        method = self.methods[name]
        if method.paid:
            if not self.paid_execution:
                raise Refused(PAID_DISABLED)
            cap = method.max_cost_usd
            if not is_amount(cap) or not 0 < cap <= PER_RUN_CAP_USD + 1e-9:
                raise Refused(f"the {name} method's cap per run must be above $0 and at most ${PER_RUN_CAP_USD:.2f}, "
                              f"not {cap!r}")
        return method

    def check_cases(self, split: str, cases: list[str]) -> None:
        if not cases or len(set(cases)) != len(cases):
            raise Refused("name each case once")
        for case in cases:
            if not NAME.fullmatch(case) or not (self.cases_dir(split) / case / "case.json").is_file():
                raise Refused(f"no case {case!r} in {SPLITS[split]}, the {split} split")

    def check_freeze(self) -> None:
        needs = f"a holdout evaluation needs the tag {FREEZE_TAG} in the history of the commit it runs"
        tag = git(self.root, "rev-parse", "-q", "--verify", f"refs/tags/{FREEZE_TAG}")
        if tag.returncode not in (0, 1):
            raise Refused(f"git failed (exit {tag.returncode}) while looking for the tag {FREEZE_TAG}")
        if tag.returncode == 1:
            raise Refused(needs)
        ancestor = git(self.root, "merge-base", "--is-ancestor", FREEZE_TAG, "HEAD")
        if ancestor.returncode not in (0, 1):
            raise Refused(f"git failed (exit {ancestor.returncode}) while checking that {FREEZE_TAG} is in the history")
        if ancestor.returncode == 1:
            raise Refused(needs)

    def check_bundle(self, folder: Path, case: str, expected: dict | None) -> dict:
        """The bundle opens as the agent's would, and its evidence can be evaluated, by every method."""
        path = folder / "bundles" / case
        try:
            bundle = bundle_tools.Bundle(path)
        except bundle_tools.BundleError as error:
            raise Refused(f"the bundle {case} cannot be used: {error}") from None
        problems = bundle_tools.evidence_problems(bundle, complete=True)
        if problems:
            raise Refused(f"the evidence for {case} cannot be evaluated: " + "; ".join(problems))
        digest = bundle_digest(path)
        if expected is not None and digest != expected:
            raise Refused(f"bundle {case} changed since the evaluation started")
        return digest

    def read_manifest(self, folder: Path, split: str, evaluation: str) -> tuple[dict, str]:
        path = folder / "manifest.json"
        if not path.is_file():
            raise Refused(f"no evaluation {evaluation} in the {split} split")
        return read_record(path, "evaluation manifest"), sha256(path.read_bytes())

    # --- run ---

    def manifest(self, split, methods, cases, trials, git_info, recorded, bundles) -> dict:
        return {
            "type": "evaluation_manifest", "format": FORMAT, "created": now(),
            "git": git_info, "environment": recorded, "files": file_hashes(self.root),
            "methods": {m.name: {"paid": m.paid, "max_cost_usd": m.max_cost_usd, "check_rules": m.check_rules,
                                 "config": m.config} for m in methods},
            "matrix": {"split": split, "methods": [m.name for m in methods], "cases": list(cases), "trials": trials},
            "bundles": bundles,
        }

    def prepare_all(self, folder: Path, split: str, cases: list[str]) -> dict:
        bundles = {}
        for case in cases:
            try:
                self.prepare(case, folder / "bundles" / case, self.cases_dir(split))
            except Exception as error:
                raise Refused(f"{case} could not be prepared: {type(error).__name__}: {error}") from None
            bundles[case] = self.check_bundle(folder, case, None)
            write_atomically(folder / "listings" / f"{case}.tsv", bundle_listing(folder / "bundles" / case)[1])
        return bundles

    def run(self, split: str, evaluation: str, method_names: list[str], cases: list[str], trials: int) -> dict:
        check_budget(self.budget)
        folder = self.folder(split, evaluation)
        if not method_names or len(set(method_names)) != len(method_names):
            raise Refused("name each method once")
        methods = [self.method(name) for name in method_names]
        self.check_cases(split, cases)
        if not isinstance(trials, int) or not 1 <= trials <= 10:
            raise Refused("trials must be a whole number from 1 to 10")
        if split == "holdout":
            self.check_freeze()
        git_info = clean_state(self.root, "ran")
        recorded = environment(self.root)
        problems = environment_problems(self.root, recorded)
        if problems:
            raise Refused("the installed packages differ from requirements.lock.txt: " + "; ".join(problems))

        manifest_path = folder / "manifest.json"
        if manifest_path.exists():
            manifest = read_record(manifest_path, "evaluation manifest")
            fresh = self.manifest(split, methods, cases, trials, git_info, recorded, manifest.get("bundles"))
            differ = [key for key in ("git", "methods", "matrix") if fresh[key] != manifest.get(key)]
            if comparable(recorded) != comparable(manifest.get("environment") or {}):
                differ.append("environment")
            differ += [name for name in fresh["files"] if fresh["files"][name] != (manifest.get("files") or {}).get(name)]
            if differ:
                raise Refused("this evaluation started under other conditions, so it cannot be resumed. "
                              "Differs: " + ", ".join(differ))
            for case in cases:
                expected = (manifest.get("bundles") or {}).get(case)
                if not isinstance(expected, dict):
                    raise Refused(f"the manifest holds no digest for bundle {case}")
                self.check_bundle(folder, case, expected)
        elif folder.exists():
            raise Refused(f"{evaluation} has a folder but no manifest, so its preparation never finished. "
                          "Look at what it holds, remove it by hand, and run again")
        else:
            folder.mkdir(parents=True)
            try:
                bundles = self.prepare_all(folder, split, cases)
                write_json(manifest_path, self.manifest(split, methods, cases, trials, git_info, recorded, bundles))
            except BaseException:
                shutil.rmtree(folder, ignore_errors=True)  # it holds only what this call prepared: nothing ran
                raise
        manifest_sha256 = sha256(manifest_path.read_bytes())
        manifest = read_json(manifest_path)

        ran = skipped = 0
        for number in range(1, trials + 1):
            for case in cases:
                for method in methods:
                    label = f"{method.name}/{case}/trial-{number}"
                    trial_dir = folder / "trials" / method.name / case / f"trial-{number}"
                    trial_file = trial_dir / "trial.json"
                    if trial_file.exists():
                        trial = read_record(trial_file, f"trial record of {label}")
                        if trial.get("status") == "started":
                            trial.update(status="interrupted", outputs=output_hashes(trial_dir),
                                         stop_reason="found still started by a later run: its process stopped")
                            write_json(trial_file, trial)
                            return self.stopped(f"{label} started and never finished, so it may have cost money. "
                                                "It is recorded as interrupted and will not run again", label, ran, skipped)
                        if trial.get("status") not in TERMINAL:
                            raise Refused(f"the trial record of {label} has an unknown status")
                        skipped += 1
                        continue
                    if trial_dir.is_dir() and any(trial_dir.iterdir()):
                        raise Refused(f"{label} holds files but no trial record: it may have run and cost money. "
                                      "Restore its trial.json, or remove the folder by hand once you know it did not")
                    if method.paid:
                        used = spent(self.evaluations)
                        if used + method.max_cost_usd > self.budget + 1e-9:
                            return {"status": "stopped_for_budget", "ran": ran, "skipped": skipped,
                                    "spent_usd": round(used, 6), "budget_usd": self.budget}
                    trial = {
                        "type": "trial", "format": FORMAT, "evaluation": evaluation, "split": split,
                        "method": method.name, "case": case, "trial": number, "status": "started",
                        "paid": method.paid, "max_cost_usd": method.max_cost_usd,
                        "manifest_sha256": manifest_sha256, "bundle_sha256": manifest["bundles"][case]["sha256"],
                        "started_at": now(), "finished_at": None, "wall_seconds": None, "error": None,
                        "run_status": None, "stop_reason": None, "outputs": None,
                    }
                    write_json(trial_file, trial)
                    began = time.monotonic()
                    error = None
                    try:
                        method.run(folder / "bundles" / case, trial_dir)
                    except Exception as caught:  # recorded by type only: its message may quote a secret
                        error = caught
                    trial["wall_seconds"] = round(time.monotonic() - began, 3)
                    trial["finished_at"] = now()
                    removed = scrub_secrets(trial_dir, method.secrets)
                    run = read_run(trial_dir)  # None if missing, unreadable, or removed for holding a secret
                    status, why = outcome(method, error, removed, run, trial_dir)
                    trial.update(status=status, stop_reason=why, run_status=(run or {}).get("status"),
                                 error=type(error).__name__ if error else None)
                    if removed:
                        trial["removed"] = removed
                    trial["outputs"] = output_hashes(trial_dir)
                    write_json(trial_file, trial)  # last: the authoritative record of the trial
                    ran += 1
                    if status != "finished":
                        return self.stopped(f"{label} ended {status}: {why}. Find out why before running again; "
                                            "this trial will not run again", label, ran, skipped)
                    cost = run.get("cost_usd")
                    if method.paid and cost > method.max_cost_usd + 1e-9:
                        return self.stopped(f"{label} cost an estimated ${cost:.4f}, over its ${method.max_cost_usd:.2f} "
                                            "cap per run", label, ran, skipped)
        return {"status": "finished", "ran": ran, "skipped": skipped,
                "spent_usd": round(spent(self.evaluations), 6), "budget_usd": self.budget}

    def stopped(self, reason: str, label: str, ran: int, skipped: int) -> dict:
        return {"status": "stopped", "reason": reason, "trial": label, "ran": ran, "skipped": skipped,
                "spent_usd": round(spent(self.evaluations), 6), "budget_usd": self.budget}

    # --- score ---

    def trial_folders(self, folder: Path, manifest: dict):
        matrix = manifest["matrix"]
        for method in matrix["methods"]:
            for case in matrix["cases"]:
                for number in range(1, matrix["trials"] + 1):
                    yield method, case, number, folder / "trials" / method / case / f"trial-{number}"

    def checked_trials(self, folder: Path, manifest: dict, manifest_sha256: str, split: str, evaluation: str) -> list:
        """Every trial of the matrix with its record, once each link from it to the evaluation holds."""
        for case in manifest["matrix"]["cases"]:
            if bundle_digest(folder / "bundles" / case) != (manifest.get("bundles") or {}).get(case):
                raise Refused(f"bundle {case} changed since the evaluation started")
        checked, missing = [], []
        for method, case, number, trial_dir in self.trial_folders(folder, manifest):
            label = f"{method}/{case}/trial-{number}"
            if not (trial_dir / "trial.json").is_file():
                if trial_dir.is_dir() and any(trial_dir.iterdir()):
                    raise Refused(f"{label} holds files but no trial record")
                missing.append(label)
                continue
            trial = read_record(trial_dir / "trial.json", f"trial record of {label}")
            identity = {"evaluation": evaluation, "split": split, "method": method, "case": case, "trial": number}
            problem = None
            if trial.get("status") == "started":
                problem = ("is still marked started: it is running, or its process stopped. "
                           "Run the evaluation again, which records it as interrupted")
            elif trial.get("status") not in TERMINAL:
                problem = "has an unknown status"
            elif {key: trial.get(key) for key in identity} != identity:
                problem = "holds the record of another trial"
            elif trial.get("manifest_sha256") != manifest_sha256:
                problem = "was run under another manifest"
            elif trial.get("bundle_sha256") != manifest["bundles"][case]["sha256"]:
                problem = "was run on another bundle"
            elif trial.get("outputs") != output_hashes(trial_dir):
                problem = "holds files that changed or were added after it ended"
            if problem:
                raise Refused(f"{label} {problem}")
            checked.append((method, case, number, trial_dir, trial))
        if missing:
            raise Refused(f"{len(missing)} trials have not run, such as {missing[0]}: resume the run first")
        return checked

    def score(self, split: str, evaluation: str) -> dict:
        git_info = clean_state(self.root, "scored")
        folder = self.folder(split, evaluation)
        manifest, manifest_sha256 = self.read_manifest(folder, split, evaluation)
        trials = self.checked_trials(folder, manifest, manifest_sha256, split, evaluation)
        keys = {}
        for case in manifest["matrix"]["cases"]:
            key = self.cases_dir(split) / case / "answer.json"
            if not key.is_file():
                raise Refused(f"no answer key for {case} in {SPLITS[split]}")
            keys[case] = sha256(key.read_bytes())
        scoring = {"type": "scoring", "format": FORMAT, "created": now(), "git": git_info,
                   "evaluation_manifest_sha256": manifest_sha256,
                   "files": {name: sha256((self.root / name).read_bytes()) if (self.root / name).is_file() else None
                             for name in SCORING_FILES},
                   "answer_keys": keys}
        write_json(folder / "scoring.json", scoring)
        scoring_sha256 = sha256((folder / "scoring.json").read_bytes())
        records, hashes = [], {}
        for method, case, number, trial_dir, trial in trials:
            key = self.cases_dir(split) / case / "answer.json"
            bundle = folder / "bundles" / case
            if trial["status"] == "finished":
                result = score_report.score_run(trial_dir, key, bundle, check_rules=manifest["methods"][method]["check_rules"])
                result["run"]["seconds"] = trial["wall_seconds"]
            else:  # never scored from its files, whatever they hold
                result = score_report.score(None, read_json(key), bundle)
                result["run"] = {"status": trial["status"], "reason": trial.get("stop_reason"), "refused_submissions": None,
                                 "turns": None, "tokens": None, "cost_usd": None, "seconds": trial.get("wall_seconds")}
            result["provenance"] = {"scoring_sha256": scoring_sha256,
                                    "trial_sha256": sha256((trial_dir / "trial.json").read_bytes())}
            write_json(trial_dir / "score.json", result)
            hashes[f"{method}/{case}/trial-{number}"] = sha256((trial_dir / "score.json").read_bytes())
            records.append({"split": split, "method": method, "case": case, "trial": number, "score": result})
        aggregate = aggregate_scores.aggregate(records)
        aggregate["provenance"] = {"scoring_sha256": scoring_sha256, "scores": hashes}
        write_json(folder / "aggregate.json", aggregate)
        return read_json(folder / "aggregate.json")

    # --- verify and export ---

    def listing(self, folder: Path, case: str, manifest: dict) -> dict:
        """The bundle's files as they were when the evaluation started, checked against the manifest."""
        path = folder / "listings" / f"{case}.tsv"
        expected = ((manifest.get("bundles") or {}).get(case) or {}).get("sha256")
        if not path.is_file() or sha256(path.read_bytes()) != expected:
            raise Refused(f"the file listing of {case} is missing or does not match the manifest")
        return dict(line.rsplit("\t", 1) for line in path.read_text(encoding="utf-8").splitlines())

    def verify(self, split: str, evaluation: str) -> dict:
        """Prepare every case again, and compare it and the stored bundle with the files the evaluation started with."""
        folder = self.folder(split, evaluation)
        manifest, _ = self.read_manifest(folder, split, evaluation)
        differences = []
        for case in manifest["matrix"]["cases"]:
            original = self.listing(folder, case, manifest)
            with tempfile.TemporaryDirectory(prefix="verify-", dir=folder) as scratch:
                again = Path(scratch) / case
                self.prepare(case, again, self.cases_dir(split))
                fresh = bundle_files(again)
            stored = bundle_files(folder / "bundles" / case)
            differences += [f"{case}: {name}" for name in sorted(set(original) | set(fresh))
                            if original.get(name) != fresh.get(name)]
            differences += [f"{case}: {name} (changed since the evaluation started)"
                            for name in sorted(set(original) | set(stored)) if original.get(name) != stored.get(name)]
        return {"matches": not differences, "differences": differences}

    def export(self, split: str, evaluation: str, destination: Path | None = None) -> Path:
        folder = self.folder(split, evaluation)
        destination = Path(destination) if destination else self.root / "results" / split / evaluation
        if destination.exists():
            raise Refused(f"{destination.name} exists: an export is never overwritten")
        manifest, manifest_sha256 = self.read_manifest(folder, split, evaluation)
        if not (folder / "aggregate.json").is_file() or not (folder / "scoring.json").is_file() \
                or any(not (d / "score.json").is_file() for *_, d in self.trial_folders(folder, manifest)):
            raise Refused("score the evaluation before exporting it")
        trials = self.checked_trials(folder, manifest, manifest_sha256, split, evaluation)
        scoring = read_record(folder / "scoring.json", "scoring record")
        scoring_sha256 = sha256((folder / "scoring.json").read_bytes())
        if scoring.get("evaluation_manifest_sha256") != manifest_sha256:
            raise Refused("scoring.json belongs to another manifest: score the evaluation again")
        records, hashes = [], {}
        for method, case, number, trial_dir, trial in trials:
            label = f"{method}/{case}/trial-{number}"
            score = read_record(trial_dir / "score.json", f"score of {label}")
            if score.get("provenance") != {"scoring_sha256": scoring_sha256,
                                           "trial_sha256": sha256((trial_dir / "trial.json").read_bytes())}:
                raise Refused(f"the score of {label} does not belong to this scoring or to this trial record: "
                              "score the evaluation again")
            hashes[label] = sha256((trial_dir / "score.json").read_bytes())
            records.append({"split": split, "method": method, "case": case, "trial": number, "score": score})
        aggregate = read_record(folder / "aggregate.json", "aggregate")
        if aggregate.get("provenance") != {"scoring_sha256": scoring_sha256, "scores": hashes}:
            raise Refused("aggregate.json does not belong to these scores: score the evaluation again")
        recomputed = aggregate_scores.aggregate(records) | {"provenance": aggregate["provenance"]}
        if json.loads(json.dumps(recomputed)) != aggregate:
            raise Refused("aggregate.json is not what the scores give: score the evaluation again")

        traces = {}
        with tempfile.TemporaryDirectory(prefix="export-", dir=folder) as scratch:
            staged = Path(scratch) / "export"
            staged.mkdir()
            for name in ("manifest.json", "scoring.json", "aggregate.json"):
                shutil.copyfile(folder / name, staged / name)
            for method, case, number, trial_dir, trial in trials:
                relative = f"{method}/{case}/trial-{number}"
                copied = EXPORTED if trial["status"] == "finished" else ["trial.json", "score.json"]
                for path in sorted(trial_dir.rglob("*")):
                    if not path.is_file():
                        continue
                    if path.parent == trial_dir and path.name in copied:
                        target = staged / "trials" / relative / path.name
                        target.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copyfile(path, target)
                    else:
                        traces[f"{relative}/{path.relative_to(trial_dir).as_posix()}"] = sha256(path.read_bytes())
            write_json(staged / "traces.json", traces)
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copytree(staged, destination)
        return destination


def main(argv=None, root: Path = ROOT) -> int:
    parser = argparse.ArgumentParser(description="Run, score, verify or export an evaluation.")
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("run", "score", "verify", "export"):
        sub = commands.add_parser(name)
        sub.add_argument("--split", required=True, choices=list(SPLITS))
        sub.add_argument("--evaluation", required=True)
        if name == "run":
            sub.add_argument("--methods", nargs="+", required=True)
            sub.add_argument("--cases", nargs="+", required=True)
            sub.add_argument("--trials", type=int, required=True)
            sub.add_argument("--budget", type=float, default=BUDGET_USD,
                             help=f"the Phase 4 budget in USD, at most {BUDGET_USD:.2f}")
    args = parser.parse_args(argv)
    harness = Harness(root=root, budget=getattr(args, "budget", BUDGET_USD))
    try:
        if args.command == "run":
            result = harness.run(args.split, args.evaluation, args.methods, args.cases, args.trials)
        elif args.command == "score":
            groups = harness.score(args.split, args.evaluation)["groups"]
            result = {"status": "scored", "groups": [
                {key: group[key] for key in ("split", "method", "trials", "no_report")}
                | {"accuracy": group["classification"]["accuracy"]} for group in groups]}
        elif args.command == "verify":
            result = harness.verify(args.split, args.evaluation)
        else:
            destination = harness.export(args.split, args.evaluation)
            result = {"status": "exported", "to": destination.relative_to(root).as_posix()}
    except Refused as refused:
        print(json.dumps({"type": "refused", "reason": str(refused)}))
        return 2
    print(json.dumps({"type": args.command, **result}))
    if args.command == "run" and result["status"] != "finished":
        return 1
    return 0 if result.get("matches", True) else 1


if __name__ == "__main__":
    sys.exit(main())
