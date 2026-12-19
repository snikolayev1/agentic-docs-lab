"""Run an evaluation: methods × cases × trials, reproducibly, within the budget.

    python scripts/run_eval.py run --split development --evaluation dev-1 --methods agent --cases case-001 case-002 --trials 3
    python scripts/run_eval.py score --split development --evaluation dev-1
    python scripts/run_eval.py verify --split development --evaluation dev-1
    python scripts/run_eval.py export --split development --evaluation dev-1

Paid methods go through scripts/spending.py, and are refused while its
PAID_EXECUTION is off. Methods that cost nothing run. Each command holds the
spending lock from start to end, so one evaluation process runs at a time.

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

A paid trial starts only if the spending ledger admits it: its cap must fit in
the $40 project budget, and outside the holdout split in what the holdout
reserve leaves. The ledger, not the trial records, is what counts spending. A
paid trial's record links to its run in the ledger; `score` and `export` refuse
an evaluation whose trials and ledger runs do not match, in either direction.

Splits are never mixed: an evaluation has one split, its cases come from that
split's folder (evals/cases or evals/holdout), and `score` reads only that
folder's answer keys. `run` never reads an answer key.

A holdout evaluation runs only on the frozen system, checked by content
against the one committed development export (results/development/<name>/)
that ran on the commit the tag phase-4-freeze names and holds the complete,
scored matrix (every development case, the three methods, three trials each;
an acceptance check does not qualify): nothing has changed since
that commit but holdout cases, exported results and the implementation log;
the hashed files, the locked packages and Python equal the export's; and each
method is configured as it was there.

`score` refuses a dirty working tree, and any trial whose record, files,
bundle or manifest do not match. It records what scored (scoring.json), scores
finished trials from their files, and every other trial as no report.

`export` checks those links again, and that the aggregate is what the scores
give. It copies into results/<split>/<evaluation>/ the manifest, the scoring
record, the aggregate and each trial's record and score, with the run record and
report of finished trials, the SHA-256 of every file it leaves behind, and a copy
of the spending ledger (spending.jsonl, described by spending.json).

Exit codes: 0 done; 1 stopped (the budget, a trial that did not finish, a
spending problem, or a verification that found differences); 2 refused.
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
from decimal import Decimal
from importlib import metadata
from pathlib import Path
from typing import Callable

import aggregate_scores
import bundle_tools
import score_report
import spending
from investigate import write_atomically

ROOT = Path(__file__).resolve().parents[1]
FORMAT = 1
SPLITS = {"development": "evals/cases", "holdout": "evals/holdout"}
FREEZE_TAG = "phase-4-freeze"
# Where the committed exports of development evaluations are. The one that ran on the frozen commit records what
# was frozen: dev-1 if the tuning round changed nothing, otherwise dev-final.
DEVELOPMENT_EXPORTS = "results/development"
# All that may change after the freeze: holdout cases, exported results and the log.
AFTER_FREEZE_FOLDERS = ("evals/holdout/", "results/")
AFTER_FREEZE_FILES = ("IMPLEMENTATION_LOG.md",)
# The environment a holdout run must share with the frozen evaluation. Not the operating system's build, which updates itself.
FROZEN_ENVIRONMENT = ("python", "implementation", "lockfile_sha256", "locked")
# What the freeze reference must hold: every development case, under these methods, this many trials each.
REFERENCE_METHODS = ("agent", "deterministic", "oneshot")
REFERENCE_TRIALS = 3
MICRO = Decimal("0.000001")
PLANNED: dict[str, str] = {}
NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,39}")
TERMINAL = ("finished", "failed", "uncertain", "invalid", "interrupted")
# Run statuses that measure the method. Any other ends the trial as failed, uncertain or invalid.
MEASURED = {"report_accepted", "report_rejected", "no_report", "refused", "budget_exhausted", "turn_too_long"}
# Hashed into the manifest. The commit pins every file; these hashes let a reader check the parts that decide a result.
HASHED = ["requirements.lock.txt", "evals/SCORING.md", "evals/observe.json", "agent/prompt.md", "agent/oneshot_prompt.md",
          "agent/settings.json"]
HASHED_SCRIPTS = ["score_report.py", "aggregate_scores.py", "report_rules.py", "drift_schema.py", "changed_coverage.py",
                  "bundle_tools.py", "investigate.py", "prepare_case.py", "build_case.py", "supervise_runs.py",
                  "run_requests.py", "plan_requests.py", "compare_runs.py", "run_eval.py", "spending.py",
                  "baseline_deterministic.py", "baseline_oneshot.py"]
# What decides a score, hashed into scoring.json when the evaluation is scored.
SCORING_FILES = ["evals/SCORING.md", "scripts/score_report.py", "scripts/aggregate_scores.py",
                 "scripts/report_rules.py", "scripts/drift_schema.py", "scripts/bundle_tools.py", "scripts/run_eval.py"]
RECORDS = {"trial.json", "score.json"}  # the harness's own files in a trial folder
EXPORTED = ["trial.json", "run.json", "report.json", "score.json"]


Refused = spending.Refused  # one kind of refusal, whether the harness or the spending ledger refuses


@dataclass
class Method:
    """One way of producing a report. `run(bundle, output, session)` writes run.json, and report.json if it has one.

    run.json carries status, reason, report_attempts, turns, usage and cost_usd, as the agent's does, and
    api_requests ({"sent", "answered"}) when the method calls an API. A paid method sends every request through
    `session` (a spending.Session, priced and limited by `settings`); an unpaid one gets None.
    """

    name: str
    run: Callable[[Path, Path, object], None]
    paid: bool
    max_cost_usd: float
    check_rules: bool  # True when the method's reports were not checked by report_rules before acceptance
    config: dict  # recorded in the manifest: model and request settings, never a secret
    secrets: tuple = field(default=())
    settings: dict | None = None  # a paid method's model, prices and max_cost_usd, as spending.py reads them
    client: Callable | None = None  # makes a stand-in for the API client: tests only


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


def ledger_key(split: str, evaluation: str, method: str, case: str, number: int) -> str:
    """A trial's run key in the spending ledger."""
    return f"eval/{split}/{evaluation}/{method}/{case}/trial-{number}"


def micro(value) -> Decimal | None:
    """A cost as recorded (a float in run.json, a string in the ledger), to a millionth of a dollar."""
    if isinstance(value, str):
        try:
            return spending.amount(value).quantize(MICRO)
        except ValueError:
            return None
    return Decimal(repr(value)).quantize(MICRO) if is_amount(value) and value >= 0 else None


def requests_sent(run: dict | None):
    requests = (run or {}).get("api_requests")
    sent = requests.get("sent") if isinstance(requests, dict) else None
    return sent if isinstance(sent, int) and not isinstance(sent, bool) else None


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


def changeable_after_freeze(path: str) -> bool:
    return path in AFTER_FREEZE_FILES or path.startswith(AFTER_FREEZE_FOLDERS)


def method_record(method: "Method") -> dict:
    """How a method is recorded in a manifest, and compared with the frozen evaluation's at the freeze."""
    return {"paid": method.paid, "max_cost_usd": method.max_cost_usd, "check_rules": method.check_rules,
            "config": method.config}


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


def outcome(method: Method, error, removed: list, run: dict | None, trial_dir: Path,
            session=None) -> tuple[str, str | None]:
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
    if method.paid and (session is None or micro(run["cost_usd"]) != session.estimated.quantize(MICRO)):
        return "failed", "the run record's cost is not the spending ledger's estimate for the run"
    if method.paid and requests_sent(run) != (session.sent if session else None):
        return "failed", "the run record's count of requests sent is not the spending ledger's"
    return "finished", None


def default_prepare(case_id: str, destination: Path, cases_dir: Path) -> None:
    import prepare_case
    prepare_case.prepare(case_id, destination, cases_dir=cases_dir)


def agent_method(root: Path = ROOT, client=None) -> Method:
    """The investigation agent (scripts/investigate.py). It never sees the key: spending.py reads it."""
    import investigate

    settings = investigate.load_settings(root / "agent" / "settings.json")
    prompt = (root / "agent" / "prompt.md").read_text(encoding="utf-8")

    def run(bundle: Path, output: Path, session) -> None:
        investigate.investigate(bundle_tools.Bundle(bundle), output, settings, prompt, session,
                                secrets=session.secrets)

    config = {
        "provider": "anthropic", "sdk_version": spending.sdk_version(),
        "model": settings["model"], "effort": settings["effort"], "settings": settings,
        "client": {"max_retries": 0, "timeout_seconds": settings["request_timeout_seconds"]},
        "prompt_sha256": sha256(prompt.encode("utf-8")),
        "tools_sha256": sha256(json.dumps(bundle_tools.TOOLS, sort_keys=True).encode("utf-8")),
        "credentials": f"{spending.KEY_NAME}, read by scripts/spending.py at run time and never recorded",
    }
    return Method(name="agent", run=run, paid=True, max_cost_usd=settings["max_cost_usd"], check_rules=False,
                  config=config, settings=settings, client=client)


def oneshot_method(root: Path = ROOT, client=None) -> Method:
    """The one-shot baseline (scripts/baseline_oneshot.py): one model call, no tools, a fixed selection of the
    evidence. It shares the agent's settings, so the same model, effort, output limit and $2 cap apply.

    Its reports are checked only against the schema when written, so they are scored with check_rules."""
    import baseline_oneshot
    import investigate

    settings = investigate.load_settings(root / "agent" / "settings.json")
    prompt = (root / "agent" / "oneshot_prompt.md").read_text(encoding="utf-8")

    def run(bundle: Path, output: Path, session) -> None:
        baseline_oneshot.investigate(bundle_tools.Bundle(bundle), output, settings, prompt, session,
                                     secrets=session.secrets)

    config = {
        "provider": "anthropic", "sdk_version": spending.sdk_version(),
        "model": settings["model"], "effort": settings["effort"], "settings": settings,
        "client": {"max_retries": 0, "timeout_seconds": settings["request_timeout_seconds"]},
        "prompt_sha256": sha256(prompt.encode("utf-8")),
        "schema_sha256": baseline_oneshot.schema_sha256(),
        "credentials": f"{spending.KEY_NAME}, read by scripts/spending.py at run time and never recorded",
    }
    return Method(name="oneshot", run=run, paid=True, max_cost_usd=settings["max_cost_usd"], check_rules=True,
                  config=config, settings=settings, client=client)


def deterministic_method() -> Method:
    """The deterministic baseline (scripts/baseline_deterministic.py): fixed rules, no model, nothing spent.

    Its reports are scored with check_rules, like every method whose reports report_rules did not accept."""
    import baseline_deterministic

    def run(bundle: Path, output: Path, session) -> None:
        baseline_deterministic.run(bundle, output)

    config = {"script": "scripts/baseline_deterministic.py", "rules_sha256": baseline_deterministic.rules_sha256(),
              "model": None}
    return Method(name="deterministic", run=run, paid=False, max_cost_usd=0.0, check_rules=True, config=config)


class Harness:
    def __init__(self, root: Path = ROOT, methods: dict | None = None, prepare=None, evaluations: Path | None = None):
        self.root = Path(root)
        self.methods = dict(methods or {})
        self.prepare = prepare or default_prepare
        self.evaluations = Path(evaluations) if evaluations else self.root / "work" / "evaluations"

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
            spending.gate()  # refused before anything of the agent is read
            self.methods["agent"] = agent_method(self.root)
        if name == "oneshot" and name not in self.methods:
            spending.gate()  # refused before anything of the baseline is read
            self.methods["oneshot"] = oneshot_method(self.root)
        if name == "deterministic" and name not in self.methods:
            self.methods["deterministic"] = deterministic_method()
        if name not in self.methods:
            raise Refused(f"unknown method {name!r}")
        method = self.methods[name]
        if method.paid:
            spending.gate()
            if not isinstance(method.settings, dict):
                raise Refused(f"the {name} method is paid, but names no settings to price and limit it by")
            try:
                cap = spending.run_cap(method.max_cost_usd)
            except Refused as refused:
                raise Refused(f"the {name} method: {refused}") from None
            if spending.run_cap(method.settings.get("max_cost_usd")) != cap:
                raise Refused(f"the {name} method's cap differs from the max_cost_usd of its settings")
            spending.price_table(method.settings)
        return method

    def check_cases(self, split: str, cases: list[str]) -> None:
        if not cases or len(set(cases)) != len(cases):
            raise Refused("name each case once")
        for case in cases:
            if not NAME.fullmatch(case) or not (self.cases_dir(split) / case / "case.json").is_file():
                raise Refused(f"no case {case!r} in {SPLITS[split]}, the {split} split")

    def check_freeze(self, methods: list, recorded: dict) -> None:
        """Refuse unless this is the frozen system: checked by content, against the committed development export
        that ran on the frozen commit."""
        needs = f"a holdout evaluation needs the tag {FREEZE_TAG} in the history of the commit it runs"
        tag = git(self.root, "rev-parse", "-q", "--verify", f"refs/tags/{FREEZE_TAG}^{{commit}}")
        if tag.returncode not in (0, 1):
            raise Refused(f"git failed (exit {tag.returncode}) while looking for the tag {FREEZE_TAG}")
        if tag.returncode == 1:
            raise Refused(needs)
        frozen = tag.stdout.strip()
        ancestor = git(self.root, "merge-base", "--is-ancestor", frozen, "HEAD")
        if ancestor.returncode not in (0, 1):
            raise Refused(f"git failed (exit {ancestor.returncode}) while checking that {FREEZE_TAG} is in the history")
        if ancestor.returncode == 1:
            raise Refused(needs)

        exports = sorted((self.root / DEVELOPMENT_EXPORTS).glob("*/manifest.json"))
        matching = [path for path in exports
                    if (read_record(path, f"manifest of {path.parent.name}").get("git") or {}).get("commit") == frozen]
        if not matching:
            raise Refused(f"no committed development export ran on {frozen[:12]}, the commit {FREEZE_TAG} names, so "
                          "nothing records what was frozen. Export the evaluation run on that commit to "
                          f"{DEVELOPMENT_EXPORTS}/ and commit it")
        # An acceptance check or a partial evaluation on the same commit does not record what was frozen.
        problems = {path.parent.name: self.reference_problems(path.parent) for path in matching}
        complete = [path for path in matching if not problems[path.parent.name]]
        if not complete:
            raise Refused(f"no complete, scored development evaluation ran on {frozen[:12]}, the commit {FREEZE_TAG} "
                          f"names: the reference must hold every development case under the methods "
                          f"{', '.join(REFERENCE_METHODS)}, {REFERENCE_TRIALS} trials each, all scored. "
                          + "; ".join(f"{name}: {problems[name][0]}" for name in sorted(problems)))
        if len(complete) > 1:
            raise Refused(f"more than one committed development export ran on the frozen commit ("
                          + ", ".join(path.parent.name for path in complete) + "): exactly one may record the freeze")
        name, reference = complete[0].parent.name, read_record(complete[0], f"manifest of {complete[0].parent.name}")

        # A new file is in no list of hashed files. The diff from the frozen commit names it.
        changed = git(self.root, "diff", "--name-only", "--no-renames", "-z", frozen, "HEAD")
        if changed.returncode != 0:
            raise Refused(f"git failed (exit {changed.returncode}) while listing the changes since {FREEZE_TAG}")
        outside = [path for path in changed.stdout.split("\0") if path and not changeable_after_freeze(path)]
        if outside:
            raise Refused(f"files changed since {FREEZE_TAG}, where only holdout cases, results and the log may "
                          "change: " + ", ".join(outside[:10]))

        # The hashes still hold if the tag and the manifest were both moved.
        hashes, frozen_hashes = file_hashes(self.root), reference.get("files") or {}
        differ = sorted(file for file in set(hashes) | set(frozen_hashes) if hashes.get(file) != frozen_hashes.get(file))
        if differ:
            raise Refused(f"files differ from what {name} ran: " + ", ".join(differ))
        frozen_environment = reference.get("environment") or {}
        differ = [key for key in FROZEN_ENVIRONMENT if recorded.get(key) != frozen_environment.get(key)]
        if differ:
            raise Refused(f"the environment differs from {name}'s: " + ", ".join(differ))
        frozen_methods = reference.get("methods") or {}
        for method in methods:
            if method.name not in frozen_methods:
                raise Refused(f"the {method.name} method was not part of {name}")
            if method_record(method) != frozen_methods[method.name]:
                raise Refused(f"the {method.name} method is not configured as it was in {name}")

    def reference_problems(self, export: Path) -> list[str]:
        """Why a committed development export is not a complete, scored development evaluation, if it is not."""
        manifest = read_record(export / "manifest.json", f"manifest of {export.name}")
        matrix = manifest.get("matrix") or {}
        cases = sorted(path.parent.name for path in self.cases_dir("development").glob("*/case.json"))
        problems = []
        if sorted(matrix.get("methods") or []) != sorted(REFERENCE_METHODS):
            problems.append("it ran the methods " + ", ".join(matrix.get("methods") or []))
        if sorted(matrix.get("cases") or []) != cases:
            problems.append(f"it ran {len(matrix.get('cases') or [])} of the {len(cases)} development cases")
        if matrix.get("trials") != REFERENCE_TRIALS:
            problems.append(f"it ran {matrix.get('trials')} trials per method and case")
        if problems:
            return problems
        for name in ("scoring.json", "aggregate.json"):
            if not (export / name).is_file():
                return [f"it has no {name}"]
        scoring = read_record(export / "scoring.json", f"scoring record of {export.name}")
        if scoring.get("evaluation_manifest_sha256") != sha256((export / "manifest.json").read_bytes()):
            return ["its scoring.json belongs to another manifest"]
        scoring_sha256 = sha256((export / "scoring.json").read_bytes())
        provenance = read_record(export / "aggregate.json", f"aggregate of {export.name}").get("provenance") or {}
        labels = sorted(f"{method}/{case}/trial-{number}" for method in matrix["methods"] for case in matrix["cases"]
                        for number in range(1, REFERENCE_TRIALS + 1))
        scores = provenance.get("scores") or {}
        if provenance.get("scoring_sha256") != scoring_sha256 or sorted(scores) != labels:
            return ["its aggregate.json does not hold the scores of every trial under its scoring.json"]
        for label in labels:
            score = export / "trials" / label / "score.json"
            if not (export / "trials" / label / "trial.json").is_file() or not score.is_file():
                return [f"the trial {label} is missing or not scored"]
            if sha256(score.read_bytes()) != scores[label]:
                return [f"the score of {label} is not the one its aggregate.json holds"]
        return []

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
            "methods": {m.name: method_record(m) for m in methods},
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
        """Run the trials not yet run. Holds the spending lock throughout: one evaluation process at a time."""
        folder = self.folder(split, evaluation)
        if not method_names or len(set(method_names)) != len(method_names):
            raise Refused("name each method once")
        methods = [self.method(name) for name in method_names]
        self.check_cases(split, cases)
        if not isinstance(trials, int) or not 1 <= trials <= 10:
            raise Refused("trials must be a whole number from 1 to 10")
        with spending.locked(self.root):
            return self.run_locked(folder, split, evaluation, methods, cases, trials)

    def admitted(self, method: Method, split: str, early: bool) -> None:
        """Raise unless the ledger admits a paid run of `method` now. Early, a lack of budget is left to the trial."""
        try:
            spending.preflight(self.root, split, method.settings)
        except spending.NotAdmitted as refused:
            if not (early and refused.budget):
                raise

    def run_locked(self, folder: Path, split: str, evaluation: str, methods: list, cases: list[str],
                   trials: int) -> dict:
        git_info = clean_state(self.root, "ran")
        recorded = environment(self.root)
        problems = environment_problems(self.root, recorded)
        if problems:
            raise Refused("the installed packages differ from requirements.lock.txt: " + "; ".join(problems))
        if split == "holdout":
            self.check_freeze(methods, recorded)
        for method in methods:
            if method.paid:  # before anything is prepared: the ledger, its checks and the key
                self.admitted(method, split, early=True)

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
                    key = ledger_key(split, evaluation, method.name, case, number)
                    if trial_file.exists():
                        trial = read_record(trial_file, f"trial record of {label}")
                        if trial.get("status") == "started":
                            # What the ledger holds of it, written by its own process: never sent again.
                            link = spending.recorded_link(self.root, key) if trial.get("paid") else None
                            trial.update(status="interrupted", outputs=output_hashes(trial_dir), ledger=link,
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
                    if method.paid:  # before its record is written: a trial the ledger refuses never starts
                        try:
                            self.admitted(method, split, early=False)
                        except spending.NotAdmitted as refused:
                            status = "stopped_for_budget" if refused.budget else "stopped"
                            return {"status": status, "reason": str(refused), "trial": label, "ran": ran,
                                    "skipped": skipped, **spending.summary(self.root)}
                        except Refused as refused:
                            return self.stopped(str(refused), label, ran, skipped)
                        if spending.recorded_link(self.root, key) is not None:
                            return self.stopped(f"the ledger already holds a run for {label}, but there is no trial "
                                                "record for it: its folder was deleted or moved, and it may have cost "
                                                "money. Put the folder back, or run under a new evaluation name",
                                                label, ran, skipped)
                    trial = {
                        "type": "trial", "format": FORMAT, "evaluation": evaluation, "split": split,
                        "method": method.name, "case": case, "trial": number, "status": "started",
                        "paid": method.paid, "max_cost_usd": method.max_cost_usd,
                        "manifest_sha256": manifest_sha256, "bundle_sha256": manifest["bundles"][case]["sha256"],
                        "started_at": now(), "finished_at": None, "wall_seconds": None, "error": None,
                        "run_status": None, "stop_reason": None, "outputs": None, "ledger": None,
                    }
                    write_json(trial_file, trial)
                    began = time.monotonic()
                    error = session = None
                    try:
                        if method.paid:
                            with spending.paid_run(self.root, run=key, split=split,
                                                   purpose=f"scripts/run_eval.py {method.name}",
                                                   settings=method.settings,
                                                   client=method.client() if method.client else None) as session:
                                method.run(folder / "bundles" / case, trial_dir, session)
                        else:
                            method.run(folder / "bundles" / case, trial_dir, None)
                    except Exception as caught:  # recorded by type only: its message may quote a secret
                        error = caught
                    trial["wall_seconds"] = round(time.monotonic() - began, 3)
                    trial["finished_at"] = now()
                    held = (*method.secrets, *(session.secrets if session else ()))
                    removed = scrub_secrets(trial_dir, held)
                    run = read_run(trial_dir)  # None if missing, unreadable, or removed for holding a secret
                    status, why = outcome(method, error, removed, run, trial_dir, session)
                    trial.update(status=status, stop_reason=why, run_status=(run or {}).get("status"),
                                 error=type(error).__name__ if error else None,
                                 ledger=session.link() if session else None)
                    if removed:
                        trial["removed"] = removed
                    trial["outputs"] = output_hashes(trial_dir)
                    write_json(trial_file, trial)  # last: the authoritative record of the trial
                    ran += 1
                    if status != "finished":
                        return self.stopped(f"{label} ended {status}: {why}. Find out why before running again; "
                                            "this trial will not run again", label, ran, skipped)
                    if session is not None and session.problems:
                        return self.stopped(f"{label}: the spending gate flagged its run, so no paid run starts until "
                                            "the owner reviews it (`python scripts/spending.py status`): "
                                            + "; ".join(session.problems)[:600], label, ran, skipped)
        return {"status": "finished", "ran": ran, "skipped": skipped, **spending.summary(self.root)}

    def stopped(self, reason: str, label: str, ran: int, skipped: int) -> dict:
        return {"status": "stopped", "reason": reason, "trial": label, "ran": ran, "skipped": skipped,
                **spending.summary(self.root)}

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
        problems = self.ledger_problems(split, evaluation, checked)
        if problems:
            raise Refused(f"the trial records and the spending ledger do not match ({len(problems)}): "
                          + "; ".join(problems[:5]))
        return checked

    def ledger_problems(self, split: str, evaluation: str, trials: list) -> list[str]:
        """Each paid trial's link against the ledger's run, and each of the evaluation's ledger runs against a trial."""
        recorded = spending.recorded_runs(self.root, f"eval/{split}/{evaluation}/")  # None: there is no ledger
        runs = recorded or {}
        problems, linked = [], set()
        for method, case, number, trial_dir, trial in trials:
            label, key = f"{method}/{case}/trial-{number}", ledger_key(split, evaluation, method, case, number)
            link, found, run = trial.get("ledger"), runs.get(key), read_run(trial_dir)
            if not trial.get("paid"):
                if link is not None:
                    problems.append(f"{label} is not paid, but its record links to the ledger")
                continue
            if link is None:  # nothing reserved, so nothing can have been sent
                if found is not None:
                    problems.append(f"the ledger holds a run for {label}, which its record does not link")
                elif (requests_sent(run) or 0) > 0:
                    problems.append(f"{label}'s run record says requests were sent, and the ledger holds no run for it")
                continue
            linked.add(key)
            if recorded is None:
                problems.append(f"{label} links to a spending ledger, and there is none")
                continue
            if found is None:
                problems.append(f"{label} links to a run the ledger does not hold")
                continue
            settle = found["settle"]
            expected = {"ledger_id": found["ledger_id"], "run": key, "reserve_seq": found["reserve_seq"],
                        "settle_seq": settle["seq"] if settle else None,
                        "counted_usd": settle["counted_usd"] if settle else found["cap_usd"]}
            if settle:  # an open run has no estimate in the ledger to compare
                expected["estimated_cost_usd"] = settle["estimated_cost_usd"]
            if not isinstance(link, dict) or {name: link.get(name) for name in expected} != expected:
                problems.append(f"{label}'s link does not match the ledger's run")
            elif trial.get("status") == "finished" and (
                    settle is None or micro((run or {}).get("cost_usd")) != micro(settle["estimated_cost_usd"])
                    or requests_sent(run) != settle["requests_sent"]):
                problems.append(f"{label} finished, but its run record's cost or requests are not what the ledger "
                                "settled")
        problems += [f"the ledger holds run {key}, which no paid trial of this evaluation links"
                     for key in sorted(set(runs) - linked)]
        if recorded is not None:
            problems += [f"run {key} of this evaluation ran on another history (reconciled in ledger entry {seq}), so "
                         "these trial records cannot account for it"
                         for key, seq in sorted(spending.consumed_runs(self.root, f"eval/{split}/{evaluation}/").items())]
        return problems

    def score(self, split: str, evaluation: str) -> dict:
        with spending.locked(self.root):
            return self.score_locked(split, evaluation)

    def score_locked(self, split: str, evaluation: str) -> dict:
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
        with spending.locked(self.root):
            return self.verify_locked(split, evaluation)

    def verify_locked(self, split: str, evaluation: str) -> dict:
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
        with spending.locked(self.root):
            return self.export_locked(split, evaluation, destination)

    def export_locked(self, split: str, evaluation: str, destination: Path | None = None) -> Path:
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
            spending.copy_ledger(self.root, staged)  # the copy a lost or damaged ledger is restored from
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
    args = parser.parse_args(argv)
    harness = Harness(root=root)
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
