"""Tests for the supervisor.

The supervisor is started as a separate process, the way a person or a later
step of the pipeline will start it. It starts the runner eight times: describe
and three orders for each version. These tests look only at what it writes to
its output folder, what it prints and its exit code.

Each test writes two versions of the shop (tests/shop_api.py) into a temporary
folder, with routes that make a runner process crash, hang, print without end
or write too much. The last section investigates two copies of this checkout.

Sections: a complete investigation, processes that do not finish, starting
data and consistency, secrets and paths, inputs refused before anything runs,
and the real API.
"""

import hashlib
import importlib.util
import itertools
import json
import os
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

import build_case
import pytest
from shop_api import (
    ITEMS, SECRETS, SHOP_CREDENTIALS, SHOP_SETTINGS, child_environment, code_ran, write_json, write_shop,
)
from skerry.auth import FAKE_TOKENS

ROOT = build_case.ROOT

SETTINGS = SHOP_SETTINGS | {
    "identities": ["anonymous", "clerk", "manager"],
    "id_sources": {"item_id": "items"},
    "max_requests": 1000,
    "dataset": "src/shop/data/seed.json",
    "time_limits": {"describe": 60, "run": 120},
    "output_limits": {"stream_bytes": 1_000_000, "result_bytes": 10_000_000},
}

ORDERS = ["planned", "reversed", "shuffled"]
VERSIONS = ["before", "after"]
# Every process, in the order the supervisor starts them.
PROCESSES = [(version, "describe", None) for version in VERSIONS] + [
    (version, "run", order) for version in VERSIONS for order in ORDERS
]
RUN_FILES = {f"{version}/run-{order}.jsonl" for version in VERSIONS for order in ORDERS}
DESCRIBED_ONLY = {"dataset.json", "before/describe.json", "after/describe.json", "investigation.json"}
# Which source lines ran, recorded in the planned-order run only.
LINES_FILES = {f"{version}/lines.json" for version in VERSIONS}
EVERY_FILE = DESCRIBED_ONLY | RUN_FILES | LINES_FILES | {"plan.json", "plan-summary.txt"}

# The variables a runner may see. Nothing else from the supervisor's environment.
ALLOWED_ENVIRONMENT = {
    "PATH", "SYSTEMROOT", "WINDIR", "TEMP", "TMP", "TMPDIR",
    "PYTHONHASHSEED", "PYTHONIOENCODING", "PYTHONUTF8",
}
PROBE = "SUPERVISOR_TEST_PROBE"


# Routes the tests add to the shop.

NEW = '''

@app.get("/new")
def new_route():
    return {"new": True}
'''

NOISY = '''

@app.get("/noisy")
def noisy():
    import sys
    from pathlib import Path

    tree = Path(__file__).resolve().parents[2]
    lines = [
        "token shop-manager-secret",
        f"file {__file__}",
        # On Windows the drive letter in the other case: c:\\ for C:\\.
        f"drive {__file__[:1].swapcase()}{__file__[1:]}",
        f"python {sys.executable}",
        "elsewhere /srv/elsewhere/probe.txt",
        f"sibling {tree}-notes",
    ]
    print(*lines, sep="\\n", flush=True)
    print(*lines, sep="\\n", file=sys.stderr, flush=True)
    return {"file": __file__, "python": sys.executable}
'''

ENVIRONMENT = '''

@app.get("/environment")
def environment_names():
    return sorted(os.environ)
'''

EXIT = '''

@app.get("/exit-{name}")
def exit_{name}():
    from pathlib import Path

    # Counts how often this was reached, so a test can tell whether a run was retried.
    with open(Path(__file__).resolve().parents[2] / "exits.log", "a", encoding="utf-8") as log:
        log.write("exit\\n")
    os._exit({code})
'''

SLOW = '''

@app.get("/slow")
def slow():
    import time

    time.sleep(60)
    return {}
'''

CHATTY = '''

@app.get("/chatty")
def chatty():
    while True:
        print("x" * 1000, flush=True)
'''

LARGE = '''

@app.get("/large")
def large():
    return {"data": "x" * 300_000}
'''

VISITS = '''

@app.get("/visits")
def count_visit():
    store.visits += 1
    return {"visits": store.visits}
'''

# Each record takes the next number from a counter when it is created.
SERIAL = "    serial: int = Field(default_factory=lambda: next(_serials))\n"

# A number that goes up each time a process loads this version. Within one
# process every record gets the same number, so each reset restores the same
# state. The next process loads a different one.
LAUNCH = '''\
    launch: int = (lambda counter: (
        counter.write_text(str(int(counter.read_text()) + 1 if counter.exists() else 1)),
        int(counter.read_text()),
    )[1])(Path(__file__).resolve().parents[2] / "launches.txt")
'''

# Rewrites the version's own seed file when the version is loaded.
REWRITES_ITS_SEED = '''\
from pathlib import Path as _Path

(_Path(store.__file__).parent / "data" / "seed.json").write_text(
    '{"items": [{"id": "itm-7", "name": "ladle", "stock": 1}]}', encoding="utf-8"
)
'''


# Starting the supervisor.


def supervisor_script() -> Path:
    """scripts/supervise_runs.py, or a broken scratch copy that comes first on
    pytest's pythonpath. Before the supervisor exists, this names a missing
    file, and every investigation fails."""
    spec = importlib.util.find_spec("supervise_runs")
    if spec is None or spec.origin is None:
        return ROOT / "scripts" / "supervise_runs.py"
    return Path(spec.origin)


def start(options: dict, cwd: Path, environment: dict | None = None) -> subprocess.CompletedProcess:
    arguments = [part for name, value in options.items() for part in (f"--{name}", str(value))]
    return subprocess.run(
        [sys.executable, "-B", str(supervisor_script()), *arguments],
        cwd=cwd, capture_output=True, text=True, encoding="utf-8", errors="replace",
        env=environment or child_environment(), timeout=900,
    )


def strings(value):
    """Every string in a JSON value, keys included."""
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for key, item in value.items():
            yield key
            yield from strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from strings(item)


@dataclass
class Investigation:
    process: subprocess.CompletedProcess
    output: Path

    @property
    def exit_code(self) -> int:
        return self.process.returncode

    @property
    def printed(self) -> dict:
        lines = self.process.stdout.splitlines()
        assert len(lines) == 1, self.explain()
        return json.loads(lines[0])

    def files(self) -> dict[str, bytes]:
        if not self.output.exists():
            return {}
        return {
            path.relative_to(self.output).as_posix(): path.read_bytes()
            for path in sorted(self.output.rglob("*")) if path.is_file()
        }

    @property
    def record(self) -> dict:
        path = self.output / "investigation.json"
        assert path.exists(), self.explain()
        return json.loads(path.read_text(encoding="utf-8"))

    @property
    def status(self) -> str:
        return self.record["status"]

    def entry(self, version: str, mode: str, order: str | None = None) -> dict:
        found = [
            p for p in self.record["processes"]
            if (p["version"], p["mode"], p["order"]) == (version, mode, order)
        ]
        assert len(found) == 1, self.explain()
        return found[0]

    def lines(self, name: str) -> list[dict]:
        return [json.loads(line) for line in (self.output / name).read_text(encoding="utf-8").splitlines()]

    def observation(self, name: str, request_id: str) -> dict:
        found = [r for r in self.lines(name) if r["type"] == "observation" and r["id"] == request_id]
        assert len(found) == 1, f"{len(found)} observations of {request_id!r} in {name}"
        return found[0]

    def everything(self) -> str:
        """All the supervisor wrote and printed."""
        written = "".join(content.decode("utf-8", errors="replace") for content in self.files().values())
        return written + self.process.stdout + self.process.stderr

    def explain(self) -> str:
        record = self.output / "investigation.json"
        text = record.read_text(encoding="utf-8")[:4000] if record.exists() else "(none)"
        return (
            f"exit code {self.exit_code}\n--- stdout\n{self.process.stdout[:3000]}"
            f"\n--- stderr\n{self.process.stderr[:3000]}\n--- investigation.json\n{text}"
        )


class Pair:
    """Two versions of the shop, and the settings and credentials files next
    to them, outside both version folders."""

    def __init__(self, base: Path, *, before=None, after=None, settings=None, credentials=None):
        self.base = base
        self.before = write_shop(base / "before", **(before or {}))
        self.after = write_shop(base / "after", **(after or {}))
        self.settings = write_json(base / "inputs" / "settings.json", SETTINGS if settings is None else settings)
        self.credentials = write_json(base / "inputs" / "credentials.json", credentials or SHOP_CREDENTIALS)
        self.numbers = itertools.count(1)

    def investigate(self, environment: dict | None = None, **replace) -> Investigation:
        options = {
            "before": self.before, "after": self.after, "credentials": self.credentials,
            "settings": self.settings, "output": self.base / f"investigation-{next(self.numbers)}",
        } | replace
        return Investigation(start(options, self.base, environment), Path(options["output"]))


def assert_finished(investigation: Investigation, *processes):
    for version, mode, order in processes:
        entry = investigation.entry(version, mode, order)
        assert (entry["outcome"], entry["exit_code"]) == ("finished", 0), investigation.explain()


def started_processes(investigation: Investigation) -> list[tuple]:
    return [(p["version"], p["mode"], p["order"]) for p in investigation.record["processes"]]


# 1. A complete investigation.
#
# Two versions that differ in one route. Each prints a credential and some
# paths while it answers, and reports which environment variables it sees.


@pytest.fixture(scope="module")
def pair(tmp_path_factory) -> Pair:
    return Pair(
        tmp_path_factory.mktemp("pair"),
        before={"routes": NOISY + ENVIRONMENT},
        after={"routes": NOISY + ENVIRONMENT + NEW},
    )


def probe_environment() -> dict:
    # A variable the supervisor has, and the runners must not get.
    return child_environment() | {PROBE: "not-for-the-runners"}


@pytest.fixture(scope="module")
def first(pair) -> Investigation:
    return pair.investigate(probe_environment())


@pytest.fixture(scope="module")
def second(pair) -> Investigation:
    return pair.investigate(probe_environment())


def test_a_complete_investigation_writes_every_file_and_exits_0(first):
    assert first.exit_code == 0, first.explain()
    assert set(first.files()) == EVERY_FILE
    record = first.record
    assert {key: record[key] for key in ("type", "format", "isolation", "status", "reasons")} == {
        "type": "investigation", "format": 1, "isolation": "none", "status": "complete", "reasons": [],
    }
    assert first.printed == {
        "type": "investigation", "status": "complete", "reasons": [], "file": "investigation.json",
    }


def test_complete_does_not_mean_that_the_versions_behave_the_same(first):
    # /new exists only after the change. The investigation is still complete:
    # telling the versions apart is the comparer's job.
    assert first.status == "complete", first.explain()
    assert "does not mean that before and after behave the same" in first.record["status_note"]
    before = first.observation("before/run-planned.jsonl", "GET /new as clerk")
    after = first.observation("after/run-planned.jsonl", "GET /new as clerk")
    assert (before["status"], after["status"]) == (404, 200)


def test_each_of_the_eight_processes_is_started_once_and_finishes(first):
    assert started_processes(first) == PROCESSES
    assert_finished(first, *PROCESSES)
    requests = first.record["plan"]["requests"]
    for version, mode, order in PROCESSES:
        entry = first.entry(version, mode, order)
        assert entry["in_flight"] is None
        assert entry["file_truncated"] is False
        if mode == "run":
            assert entry["file"] == f"{version}/run-{order}.jsonl"
            assert entry["observations"] == requests
        else:
            assert entry["file"] == f"{version}/describe.json"


def test_the_plan_comes_from_both_versions_and_the_shared_dataset(first):
    plan = json.loads(first.files()["plan.json"])
    record = first.record["plan"]
    assert record == {
        "file": "plan.json", "summary": "plan-summary.txt",
        "requests": len(plan["requests"]), "not_examined": plan["not_examined"],
    }
    endpoints = {coverage["endpoint"]: coverage for coverage in plan["coverage"]}
    assert endpoints["GET /new"]["found_in"] == ["after"]
    item_ids = {r["path"] for r in plan["requests"] if r["endpoint"] == "GET /items/{item_id}"}
    assert item_ids == {"/items/itm-1", "/items/itm-2", "/items/does-not-exist"}
    assert "requests planned" in first.files()["plan-summary.txt"].decode("utf-8")


def test_every_process_used_one_copy_of_the_before_versions_seed(first, pair):
    copy = first.files()["dataset.json"]
    assert copy == (pair.before / "src" / "shop" / "data" / "seed.json").read_bytes()
    sha256 = hashlib.sha256(copy).hexdigest()
    assert first.record["dataset"] == {
        "file": "dataset.json", "copied_from": {"version": "before", "path": "src/shop/data/seed.json"},
        "sha256": sha256,
    }
    for version in VERSIONS:
        assert first.lines(f"{version}/describe.json")[0]["shared_dataset"]["dataset_sha256"] == sha256
        for order in ORDERS:
            assert first.lines(f"{version}/run-{order}.jsonl")[0]["dataset_sha256"] == sha256


def test_both_versions_start_from_the_same_state_and_agree_with_themselves(first):
    record = first.record
    described = {v: first.lines(f"{v}/describe.json")[0] for v in VERSIONS}
    starting = {v: described[v]["shared_dataset"]["starting_state_sha256"] for v in VERSIONS}
    assert record["starting_state"] == starting | {"equal": True}
    assert record["own_seed"] == {v: described[v]["own_seed"]["sha256"] for v in VERSIONS} | {"equal": True}
    assert record["openapi_matches_committed"] == {"before": False, "after": False}
    assert record["order_check"] == {"before": {"result": "agree"}, "after": {"result": "agree"}}
    assert record["state_scope"]["collections"] == ["items"]
    assert "neither reset nor captured" in record["state_scope"]["outside_scope"]


def test_the_limits_used_are_recorded(first):
    assert first.record["limits"] == {
        "time_limits": SETTINGS["time_limits"], "output_limits": SETTINGS["output_limits"],
    }


def test_each_versions_planned_run_records_which_of_its_source_lines_ran(first):
    for version in VERSIONS:
        recorded = json.loads((first.output / version / "lines.json").read_text(encoding="utf-8"))
        assert (recorded["type"], recorded["label"], recorded["source_dir"]) == ("lines", version, "src")
        assert recorded["files"]["src/shop/main.py"], f"no line of {version}'s main.py ran"
    assert {"before/lines.json", "after/lines.json"} <= set(first.record["secret_scan"]["files"])


def test_two_investigations_of_the_same_versions_are_byte_identical(first, second):
    assert first.status == "complete", first.explain()
    assert first.files() == second.files()


def test_runners_get_only_the_allowed_environment(first):
    names = first.observation("after/run-planned.jsonl", "GET /environment as anonymous")["body"]
    assert PROBE not in names
    assert {name.upper() for name in names} <= ALLOWED_ENVIRONMENT
    assert "PYTHONHASHSEED" in names


# 2. Secrets and paths.


def test_stored_process_output_is_redacted_and_known_locations_are_replaced(first):
    for version in VERSIONS:
        for stream in ("stdout", "stderr"):
            stored = first.entry(version, "run", "planned")[stream]
            text = stored["text"]
            assert stored["truncated"] is False
            assert stored["bytes"] >= len(text) > 0
            assert "token [credential: manager]" in text
            assert f"file <{version}>" in text
            assert f"drive <{version}>" in text
            assert "python <python>" in text
            # Not a known location: stored as it is.
            assert "elsewhere /srv/elsewhere/probe.txt" in text
            # A folder whose name only starts with the version folder's name is
            # a different folder, and keeps its name.
            assert f"<{version}>-notes" not in text
            assert f"{version}-notes" in text
    assert first.record["redacted"] == ["manager"]


def test_no_known_location_remains_in_the_investigation_record(first, pair):
    known = [pair.before, pair.after, first.output, ROOT, Path(sys.prefix), Path(sys.base_prefix)]
    forms = {form for path in known for form in (str(path), path.as_posix())}
    for text in strings(first.record):
        for form in forms:
            assert form not in text


def test_the_runners_files_replace_only_the_version_folder(first):
    # The runner replaces its own version folder. Any other absolute path the
    # application returns is recorded as it is.
    body = first.observation("after/run-planned.jsonl", "GET /noisy as clerk")["body"]
    assert body["file"].startswith("<version folder>")
    assert os.path.normcase(body["python"]) == os.path.normcase(sys.executable)


def test_no_secret_appears_in_any_output(first, second):
    for investigation in (first, second):
        assert investigation.status == "complete", investigation.explain()
        assert "[credential: manager]" in investigation.files()["investigation.json"].decode("utf-8")
        for secret in SECRETS:
            assert secret not in investigation.everything()
        assert investigation.record["secret_scan"] == {
            "files": sorted(EVERY_FILE - {"investigation.json"}), "removed": [],
        }


def test_a_secret_in_the_dataset_is_found_and_its_file_removed(tmp_path):
    own_seed = [ITEMS[0] | {"name": "kettle for shop-manager-secret"}, ITEMS[1]]
    investigation = Pair(tmp_path, before={"own_seed": own_seed}).investigate()
    assert investigation.exit_code == 1, investigation.explain()
    record = investigation.record
    assert record["status"] == "invalid"
    assert "dataset.json" not in investigation.files()
    assert record["secret_scan"]["removed"] == [{"file": "dataset.json", "identities": ["manager"]}]
    assert any("dataset.json" in reason and "'manager'" in reason for reason in record["reasons"])
    # Every process still ran, and the runners redacted what they wrote.
    assert_finished(investigation, *PROCESSES)
    assert "[credential: manager]" in investigation.files()["before/describe.json"].decode("utf-8")
    for secret in SECRETS:
        assert secret not in investigation.everything()


def test_stored_output_that_starts_inside_a_secret_keeps_no_part_of_it():
    # Only the end of a long output is held, so what is held can start in
    # the middle of a token: "er-secret" is all that is left of the first one.
    import supervise_runs
    from run_requests import Cleaner

    cleaner = Cleaner()
    cleaner.know_secrets(SHOP_CREDENTIALS["identities"])
    # Short enough that the stored text keeps its start: the last 16,000
    # characters would otherwise drop the fragment anyway.
    held = b"er-secret\n" + b"token shop-manager-secret\n" * 100
    redacted: set = set()
    kept = supervise_runs.kept_output(held, len(held) + 7, cleaner, redacted)
    assert (kept["truncated"], kept["bytes"]) == (True, len(held) + 7)
    assert kept["text"].endswith("token [credential: manager]\n" * 99)
    assert "secret" not in kept["text"]
    assert redacted == {"manager"}


def test_the_record_is_not_written_whole_if_a_secret_survived_redaction(tmp_path):
    # The last guard. Redaction runs before it, so only a fault in the
    # supervisor could reach it; here it is called directly.
    import supervise_runs

    path = tmp_path / "investigation.json"
    record = {"type": "investigation", "status": "complete", "processes": [{"stdout": "shop-clerk-secret"}]}
    supervise_runs.write_investigation(path, record, [("shop-clerk-secret", "clerk")])
    text = path.read_text(encoding="utf-8")
    assert "shop-clerk-secret" not in text
    written = json.loads(text)
    assert written["status"] == "invalid"
    assert "processes" not in written
    assert any("'clerk'" in reason for reason in written["reasons"])


# 3. Processes that do not finish. The investigation is incomplete, every
# other process still runs, and nothing is retried.


def test_a_crash_is_recorded_and_every_other_process_still_runs(tmp_path):
    pair = Pair(
        tmp_path,
        before={"routes": EXIT.format(name="zero", code=0)},
        after={"routes": EXIT.format(name="seven", code=7)},
    )
    investigation = pair.investigate()
    assert investigation.exit_code == 1, investigation.explain()
    assert investigation.status == "incomplete"
    assert started_processes(investigation) == PROCESSES
    assert_finished(investigation, ("before", "describe", None), ("after", "describe", None))
    for version, code, route in (("before", 0, "/exit-zero"), ("after", 7, "/exit-seven")):
        for order in ORDERS:
            entry = investigation.entry(version, "run", order)
            assert (entry["outcome"], entry["exit_code"]) == ("process_crash", code)
            assert entry["in_flight"].startswith(f"GET {route} as ")
            observed = [r for r in investigation.lines(entry["file"]) if r["type"] == "observation"]
            assert entry["observations"] == len(observed)
            assert f"{version} run {order} did not finish: process_crash" in investigation.record["reasons"]
        # Exit code 0 alone is not finishing: the output has no run_finished.
        assert ("run_finished" in entry["reason"]) is (code == 0)
        # Reached once in each of the three orders, so never retried.
        assert (getattr(pair, version) / "exits.log").read_text(encoding="utf-8") == "exit\n" * 3
    assert investigation.record["order_check"] == {
        version: {"result": "not_checked", "reason": "not every order finished"} for version in VERSIONS
    }


def test_a_process_that_runs_past_its_time_limit_is_stopped(tmp_path):
    settings = SETTINGS | {"time_limits": {"describe": 60, "run": 6}}
    investigation = Pair(tmp_path, after={"routes": SLOW}, settings=settings).investigate()
    assert investigation.exit_code == 1, investigation.explain()
    assert investigation.status == "incomplete"
    assert_finished(investigation, *[p for p in PROCESSES if p[0] == "before" or p[1] == "describe"])
    for order in ORDERS:
        entry = investigation.entry("after", "run", order)
        assert (entry["outcome"], entry["exit_code"]) == ("timeout", None)
        assert "6 seconds" in entry["reason"]
        assert entry["in_flight"].startswith("GET /slow as ")


@pytest.fixture(scope="module")
def limited(tmp_path_factory) -> Investigation:
    # Before writes a response too large for its output file. After prints
    # without end.
    settings = SETTINGS | {
        "time_limits": {"describe": 60, "run": 30},
        "output_limits": {"stream_bytes": 50_000, "result_bytes": 100_000},
    }
    pair = Pair(
        tmp_path_factory.mktemp("limited"), before={"routes": LARGE}, after={"routes": CHATTY}, settings=settings,
    )
    return pair.investigate()


def test_a_process_that_prints_without_end_is_stopped_at_the_output_limit(limited):
    assert limited.exit_code == 1, limited.explain()
    for order in ORDERS:
        entry = limited.entry("after", "run", order)
        assert (entry["outcome"], entry["exit_code"]) == ("output_limit", None)
        assert "stdout" in entry["reason"] and "50000 bytes" in entry["reason"]
        stdout = entry["stdout"]
        assert stdout["truncated"] is True
        # Reading stops once the limit is passed: at most one more read of 64 KB.
        assert 50_000 < stdout["bytes"] <= 50_000 + 65_536
        assert len(stdout["text"]) <= 16_000
        assert entry["in_flight"].startswith("GET /chatty as ")


def test_an_output_file_over_the_limit_is_cut_back_to_whole_lines(limited):
    for order in ORDERS:
        entry = limited.entry("before", "run", order)
        assert entry["outcome"] == "output_limit", limited.explain()
        assert "output file" in entry["reason"] and "100000 bytes" in entry["reason"]
        assert entry["file_truncated"] is True
        content = limited.files()[entry["file"]]
        assert 0 < len(content) <= 100_000
        assert content.endswith(b"\n")
        records = limited.lines(entry["file"])
        assert records[0]["type"] == "run_started"
        assert entry["in_flight"].startswith("GET /large as ")
        assert entry["observations"] == sum(r["type"] == "observation" for r in records)


def test_the_other_processes_still_run_after_an_output_limit(limited):
    assert limited.status == "incomplete"
    assert started_processes(limited) == PROCESSES
    assert_finished(limited, ("before", "describe", None), ("after", "describe", None))


def test_a_version_that_cannot_load_is_recorded_and_the_other_is_still_described(tmp_path):
    # The reason names the temporary folder, a known location.
    closed = 'import tempfile\nraise RuntimeError(f"the shop is closed, see {tempfile.gettempdir()}")\n'
    investigation = Pair(tmp_path, before={"before_app": closed}).investigate()
    assert investigation.exit_code == 1, investigation.explain()
    record = investigation.record
    assert record["status"] == "incomplete"
    assert started_processes(investigation) == PROCESSES[:2]
    entry = investigation.entry("before", "describe")
    assert (entry["outcome"], entry["exit_code"]) == ("could_not_start", 3)
    assert entry["reason"].endswith("RuntimeError: the shop is closed, see <temp>")
    assert_finished(investigation, ("after", "describe", None))
    assert set(investigation.files()) == DESCRIBED_ONLY
    assert (record["plan"], record["order_check"]) == (None, None)
    assert "before describe did not finish: could_not_start" in record["reasons"]
    assert any(reason.startswith("no plan was made") for reason in record["reasons"])


def test_a_run_the_runner_stops_itself_is_a_tool_error(tmp_path):
    # The same data never loads into the same state twice, so each runner
    # stops before its first request.
    investigation = Pair(tmp_path, before={"extra_fields": SERIAL}, after={"extra_fields": SERIAL}).investigate()
    assert investigation.exit_code == 1, investigation.explain()
    assert investigation.status == "incomplete"
    for version in VERSIONS:
        for order in ORDERS:
            entry = investigation.entry(version, "run", order)
            assert (entry["outcome"], entry["exit_code"]) == ("tool_error", 4)
            assert "starting state" in entry["reason"]


# 4. Starting data and consistency.


def test_versions_that_load_the_same_data_differently_are_incomparable(tmp_path):
    pair = Pair(tmp_path, after={"extra_fields": "    discontinued: bool = False\n"})
    investigation = pair.investigate()
    assert investigation.exit_code == 1, investigation.explain()
    record = investigation.record
    assert record["status"] == "incomparable"
    assert record["starting_state"]["equal"] is False
    assert started_processes(investigation) == PROCESSES[:2]
    assert_finished(investigation, *PROCESSES[:2])
    assert set(investigation.files()) == DESCRIBED_ONLY
    assert record["plan"] is None
    assert any("different states" in reason for reason in record["reasons"])


def test_the_shared_dataset_is_copied_from_before_before_any_version_code_runs(tmp_path):
    # Before rewrites its own seed when it loads. After has a seed of its own,
    # which must not be the one copied.
    pair = Pair(tmp_path, before={"before_app": REWRITES_ITS_SEED}, after={"own_seed": ITEMS[:1]})
    seed = pair.before / "src" / "shop" / "data" / "seed.json"
    original = seed.read_bytes()
    investigation = pair.investigate()
    assert investigation.exit_code == 0, investigation.explain()
    assert seed.read_bytes() != original
    assert investigation.files()["dataset.json"] == original
    assert investigation.record["dataset"]["sha256"] == hashlib.sha256(original).hexdigest()
    # Each version's own seed is recorded, and a difference is not a failure.
    assert investigation.record["own_seed"]["equal"] is False


def test_a_run_that_starts_from_another_state_than_its_description_is_incomplete(tmp_path):
    pair = Pair(tmp_path, before={"extra_fields": LAUNCH}, after={"extra_fields": LAUNCH})
    investigation = pair.investigate()
    assert investigation.exit_code == 1, investigation.explain()
    record = investigation.record
    assert record["status"] == "incomplete"
    assert_finished(investigation, *PROCESSES)
    assert "before run planned started from a different state than before's description" in record["reasons"]


def test_orders_that_disagree_make_the_investigation_inconsistent(tmp_path):
    investigation = Pair(tmp_path, before={"routes": VISITS}, after={"routes": VISITS}).investigate()
    assert investigation.exit_code == 1, investigation.explain()
    record = investigation.record
    assert record["status"] == "inconsistent"
    assert_finished(investigation, *PROCESSES)
    # The clerk's visit is the second in both planned and reversed order, so
    # only the shuffled order shows that its answer changes too.
    visits = ["GET /visits as anonymous", "GET /visits as clerk", "GET /visits as manager"]
    for version in VERSIONS:
        assert record["order_check"][version] == {"result": "differ", "count": 3, "first": visits}


# 5. Inputs refused before anything runs: exit code 2, one `failed` record
# printed, nothing written and no code from either version folder run.


def without(settings: dict, key: str) -> dict:
    return {name: value for name, value in settings.items() if name != key}


def other_settings(pair: Pair, settings: dict) -> dict:
    return {"settings": write_json(pair.base / "inputs" / "other-settings.json", settings)}


def full_output(pair: Pair) -> dict:
    (pair.base / "full").mkdir()
    (pair.base / "full" / "keep.txt").write_text("keep", encoding="utf-8")
    return {"output": pair.base / "full"}


REFUSALS = {
    "a missing before folder": (lambda p: {"before": p.base / "nowhere"}, "before folder"),
    "a missing after folder": (lambda p: {"after": p.base / "nowhere"}, "after folder"),
    "the same folder twice": (lambda p: {"after": p.before}, "same folder"),
    "one version inside the other": (lambda p: {"after": p.before / "src"}, "inside"),
    "an output folder inside a version": (lambda p: {"output": p.before / "out"}, "output folder"),
    "an output folder that is not empty": (full_output, "not empty"),
    "missing credentials": (lambda p: {"credentials": p.base / "nowhere.json"}, "credentials"),
    "an identity without credentials": (
        lambda p: other_settings(p, SETTINGS | {"identities": [*SETTINGS["identities"], "auditor"]}), "'auditor'",
    ),
    "missing settings": (lambda p: {"settings": p.base / "nowhere.json"}, "settings"),
    "a missing setting": (lambda p: other_settings(p, without(SETTINGS, "time_limits")), "'time_limits'"),
    "a limit that is not positive": (
        lambda p: other_settings(p, SETTINGS | {"output_limits": {"stream_bytes": 0, "result_bytes": 10}}),
        "'output_limits'",
    ),
    "a dataset that is not there": (
        lambda p: other_settings(p, SETTINGS | {"dataset": "src/shop/data/nowhere.json"}), "dataset",
    ),
    "a dataset outside the before folder": (
        lambda p: other_settings(p, SETTINGS | {"dataset": "../after/src/shop/data/seed.json"}), "dataset",
    ),
}


@pytest.mark.parametrize(("change", "reason_contains"), REFUSALS.values(), ids=REFUSALS.keys())
def test_inputs_are_checked_before_anything_runs(tmp_path, change, reason_contains):
    pair = Pair(tmp_path)
    replace = change(pair)
    output = replace.get("output", tmp_path / "investigation-1")
    before = sorted(output.rglob("*")) if output.exists() else None
    investigation = pair.investigate(**replace)
    assert investigation.exit_code == 2, investigation.explain()
    failure = investigation.printed
    assert (failure["type"], failure["outcome"], failure["stage"]) == ("failed", "tool_error", "checking_inputs")
    assert reason_contains in failure["reason"]
    assert str(tmp_path) not in failure["reason"] and tmp_path.as_posix() not in failure["reason"]
    assert (sorted(output.rglob("*")) if output.exists() else None) == before
    assert not code_ran(pair.before) and not code_ran(pair.after)


# 6. The real API: two copies of this checkout.

CREDENTIALS = ROOT / "evals" / "credentials.test-only.json"
INVALID_TOKEN = "lab-token-that-was-never-issued"


def test_the_supervisor_settings_for_skerry():
    settings = json.loads((ROOT / "evals" / "observe.json").read_text(encoding="utf-8"))
    assert {key: settings.get(key) for key in ("dataset", "time_limits", "output_limits")} == {
        "dataset": "src/skerry/data/seed.json",
        "time_limits": {"describe": 60, "run": 300},
        "output_limits": {"stream_bytes": 1_000_000, "result_bytes": 100_000_000},
    }


@pytest.fixture(scope="module")
def skerry(tmp_path_factory) -> Investigation:
    base = tmp_path_factory.mktemp("skerry")
    for version in VERSIONS:
        shutil.copytree(ROOT / "src", base / version / "src", ignore=shutil.ignore_patterns("__pycache__"))
        shutil.copytree(ROOT / "openapi", base / version / "openapi")
    # No --settings: our evals/observe.json.
    options = {
        "before": base / "before", "after": base / "after", "credentials": CREDENTIALS,
        "output": base / "investigation",
    }
    return Investigation(start(options, base), base / "investigation")


def test_skerry_two_copies_of_this_checkout_give_a_complete_investigation(skerry):
    assert skerry.exit_code == 0, skerry.explain()
    record = skerry.record
    assert record["status"] == "complete"
    assert record["plan"]["requests"] == 2125
    for version in VERSIONS:
        for order in ORDERS:
            assert skerry.entry(version, "run", order)["observations"] == 2125
    assert record["order_check"] == {"before": {"result": "agree"}, "after": {"result": "agree"}}
    assert record["openapi_matches_committed"] == {"before": True, "after": True}
    assert record["starting_state"]["equal"] is True


def test_skerry_no_credential_appears_in_any_output(skerry):
    assert skerry.exit_code == 0, skerry.explain()
    assert skerry.record["secret_scan"]["removed"] == []
    everything = skerry.everything()
    for secret in [*FAKE_TOKENS, INVALID_TOKEN]:
        assert secret not in everything
