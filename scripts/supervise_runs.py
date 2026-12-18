"""Observe one change: start the runner on both versions, and record whether the evidence can be trusted.

    python scripts/supervise_runs.py --before DIR --after DIR --credentials FILE --output DIR
    python scripts/supervise_runs.py ... --settings FILE

For each version the supervisor starts our runner (scripts/run_requests.py)
four times, one process at a time: describe, then run in planned, reversed
and shuffled order. Between the describes and the runs it plans the requests
from both versions' generated OpenAPI documents and the shared dataset.
The planned-order run of each version also writes <version>/lines.json:
which lines of that version's source ran. scripts/changed_coverage.py reads
it. Whether those lines were recorded does not change the status below.

The shared dataset is a copy of the before version's seed (the `dataset`
setting), made before any code from either version runs. Every process gets
that copy.

The supervisor does not compare before with after. investigation.json
records whether every process finished and whether the checks passed:

  complete      every required process finished and the consistency checks
                passed. It does not mean that before and after behave the same.
  inconsistent  every process finished, but a version answered differently
                when the order of the requests changed
  incomparable  the versions load the same dataset into different starting
                states, so no request was sent
  incomplete    a required process did not finish, a run did not start from
                its version's described state, or no plan could be made
  invalid       our own checks failed: a secret was found in a file, which was
                removed, or the processes did not all use the same dataset

A failed process never stops the others, and nothing is retried.

Exit codes: 0 complete; 1 investigation.json was written with another
status; 2 an input was refused, and nothing was started or written.

Isolation: none. The runner loads each version's code with the user's
permissions. This is only for our own synthetic versions of the API.

Paths: investigation.json names files relative to the output folder. In the
process output it stores, these locations are replaced: the before, after and
output folders, this project, the Python installation, the temporary folder
and the home folder. Any other absolute path is kept as it is. In the
runner's own files, only the version folder is replaced.
"""

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

# Our planner and runner, from this scripts folder. Neither runs version code here.
from plan_requests import PlanError, plan_from_config, read_json, summary
from run_requests import EXIT_CODES, SETTINGS_KEYS, Cleaner, Stop, check_credentials, state_scope

PROJECT = Path(__file__).resolve().parents[1]
SETTINGS_PATH = PROJECT / "evals" / "observe.json"
RUNNER = Path(__file__).resolve().with_name("run_requests.py")
FORMAT = 1
ISOLATION = "none"
VERSIONS = ["before", "after"]
ORDERS = ["planned", "reversed", "shuffled"]
PLANNER_KEYS = ["identities", "id_sources", "max_requests"]
# The only variables a runner gets from the supervisor's environment.
ENVIRONMENT_ALLOWLIST = ["PATH", "SYSTEMROOT", "WINDIR", "TEMP", "TMP", "TMPDIR"]
HELD_BYTES = 65_536  # of each stream, while a process runs
STORED_CHARACTERS = 16_000  # of each stream, in investigation.json
POLL_SECONDS = 0.1
# Highest first: when several apply, the first one is the status.
STATUSES = ["invalid", "incomplete", "incomparable", "inconsistent", "complete"]
STATUS_NOTE = (
    "complete means that every required process finished and the consistency checks passed. "
    "It does not mean that before and after behave the same. That is the comparer's question."
)


class Refused(Exception):
    """An input was refused. Nothing has been started or written."""


# Checking the inputs. No process has started and nothing is written.


def read_input(path: Path, what: str):
    try:
        return read_json(path)
    except (OSError, ValueError) as error:
        raise Refused(f"cannot read the {what} file: {type(error).__name__}") from None


def positive_numbers(settings: dict, name: str, keys: list[str]) -> None:
    value = settings[name]
    if not isinstance(value, dict) or not all(
        isinstance(value.get(key), int | float) and not isinstance(value.get(key), bool) and value[key] > 0
        for key in keys
    ):
        raise Refused(f"'{name}' needs a positive number for each of: {', '.join(keys)}")


def check_settings(settings) -> dict:
    if not isinstance(settings, dict):
        raise Refused("the settings file does not hold an object")
    for key in [*SETTINGS_KEYS, *PLANNER_KEYS, "dataset", "time_limits", "output_limits"]:
        if key not in settings:
            raise Refused(f"the settings file has no '{key}'")
    identities = settings["identities"]
    if not isinstance(identities, list) or not identities or not all(isinstance(i, str) for i in identities):
        raise Refused("'identities' must be a list of identity names")
    if not isinstance(settings["dataset"], str):
        raise Refused("'dataset' must be a path inside the before folder")
    positive_numbers(settings, "time_limits", ["describe", "run"])
    positive_numbers(settings, "output_limits", ["stream_bytes", "result_bytes"])
    return settings


def check_credentials_for(settings: dict, credentials) -> dict:
    try:
        identities = check_credentials(credentials)
    except Stop as stop:
        raise Refused(stop.reason) from None
    for name in settings["identities"]:
        if name not in identities:
            raise Refused(f"identity '{name}' in the settings has no entry in the credentials file")
    return identities


def check_folders(given_before: Path, given_after: Path, given_output: Path) -> tuple[Path, Path, Path]:
    for name, folder in (("before", given_before), ("after", given_after)):
        if not folder.is_dir():
            raise Refused(f"the {name} folder does not exist")
    before, after, output = given_before.resolve(), given_after.resolve(), given_output.resolve()
    if before == after:
        raise Refused("before and after are the same folder")
    if before.is_relative_to(after) or after.is_relative_to(before):
        raise Refused("one version folder is inside the other")
    if output.is_relative_to(before) or output.is_relative_to(after):
        raise Refused("the output folder is inside a version folder")
    if output.exists():
        if not output.is_dir():
            raise Refused("the output folder is a file")
        if any(output.iterdir()):
            raise Refused("the output folder is not empty")
    return before, after, output


def check_dataset(before: Path, setting: str) -> Path:
    path = (before / setting).resolve()
    if not path.is_relative_to(before):
        raise Refused("the dataset setting must name a file inside the before folder")
    if not path.is_file():
        raise Refused("the dataset file named in the settings is not in the before folder")
    read_input(path, "dataset")
    return path


# Watching one process.


class Stream(threading.Thread):
    """Reads one output stream of a process. Counts every byte and holds only the last ones.

    Once the count passes the limit, it stops reading. The process then
    blocks as soon as the pipe is full, until the supervisor stops it.
    """

    def __init__(self, pipe, limit: int):
        super().__init__(daemon=True)
        self.pipe, self.limit = pipe, limit
        self.total = 0
        self.held = bytearray()
        self.start()

    def run(self) -> None:
        while self.total <= self.limit and (chunk := self.pipe.read1(HELD_BYTES)):
            self.total += len(chunk)
            self.held += chunk
            if len(self.held) > HELD_BYTES:
                del self.held[:-HELD_BYTES]


def kept_output(held: bytes, total: int, cleaner: Cleaner, redacted: set) -> dict:
    """What is stored of one stream: its end, redacted, and how much there was.

    When older output was dropped, the held bytes start at an arbitrary point,
    which may cut a secret or a known path in two. Redaction cannot recognize
    the part that remains, but it can only be at the very start. So the text
    is redacted first and then as many characters as the longest secret or
    path are dropped from its start. Dropping before redacting would make a
    new cut, which could split the next secret.
    """
    text = cleaner.clean_text(held.decode("utf-8", errors="replace"), redacted)
    cut = total > len(held)
    if cut:
        text = text[cleaner.longest:]
    return {"text": text[-STORED_CHARACTERS:], "bytes": total, "truncated": cut or len(text) > STORED_CHARACTERS}


def limit_problem(streams: dict, output_file: Path, limits: dict) -> str | None:
    for name, stream in streams.items():
        if stream.total > limits["stream_bytes"]:
            return f"its {name} passed {limits['stream_bytes']} bytes, the output limit"
    if output_file.exists() and output_file.stat().st_size > limits["result_bytes"]:
        return f"its output file passed {limits['result_bytes']} bytes, the output limit"
    return None


def cut_to_whole_lines(path: Path, limit: int) -> None:
    """Keep the longest start of the file that is whole lines and at most `limit` bytes."""
    with path.open("rb+") as file:
        position = min(limit, file.seek(0, os.SEEK_END))
        while position > 0:
            start = max(0, position - 65_536)
            file.seek(start)
            block = file.read(position - start)
            index = block.rfind(b"\n")
            if index >= 0:
                file.truncate(start + index + 1)
                return
            position = start
        file.truncate(0)


def read_records(path: Path) -> tuple[list[dict], bool]:
    """The records of a runner's output file, and whether a line was not JSON."""
    records = []
    if not path.exists():
        return records, False
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            record = json.loads(line)
        except ValueError:
            return records, True
        if not isinstance(record, dict):
            return records, True
        records.append(record)
    return records, False


def in_flight(records: list[dict]) -> str | None:
    """The request that was announced last and never observed."""
    pending = None
    for record in records:
        if record.get("type") == "request_started":
            pending = record.get("id")
        elif record.get("type") == "observation" and record.get("id") == pending:
            pending = None
    return pending


def finished_cleanly(mode: str, records: list[dict], requests: int | None) -> bool:
    if mode == "describe":
        return len(records) == 1 and records[0].get("type") == "description"
    observations = sum(record.get("type") == "observation" for record in records)
    return (
        len(records) >= 2
        and records[0].get("type") == "run_started"
        and records[-1] == {"type": "run_finished", "observations": requests}
        and observations == requests
    )


def classify(mode: str, exit_code: int, records: list[dict], corrupt: bool, requests: int | None) -> tuple[str, str | None]:
    """The outcome of a process that ended by itself, from its exit code and its output together."""
    if exit_code == 0 and not corrupt and finished_cleanly(mode, records, requests):
        return "finished", None
    last = records[-1] if records else {}
    if not corrupt and last.get("type") == "failed" and EXIT_CODES.get(last.get("stage")) == exit_code:
        expected = "could_not_start" if exit_code == 3 else "tool_error"
        if last.get("outcome") == expected:
            return expected, str(last.get("reason"))
    if corrupt:
        return "process_crash", f"the process exited with code {exit_code}, and its output file holds a line that is not JSON"
    if exit_code == 0:
        missing = "description" if mode == "describe" else "run_finished record"
        return "process_crash", f"the process exited with code 0, but its output has no {missing}"
    return "process_crash", f"the process exited with code {exit_code} without finishing its output"


# The investigation.


class Investigation:
    def __init__(self, options, settings: dict, identities: dict, before: Path, after: Path, output: Path, dataset: Path):
        self.settings, self.output, self.dataset_source = settings, output, dataset
        self.trees = {"before": before, "after": after}
        self.credentials_path = options.credentials.resolve()
        self.settings_path = options.settings.resolve()
        self.cleaner = Cleaner()
        self.cleaner.know_secrets(identities)
        locations = {
            "<before>": [options.before.absolute(), before],
            "<after>": [options.after.absolute(), after],
            "<output>": [options.output.absolute(), output],
            "<project>": [PROJECT],
            "<python>": [Path(sys.prefix), Path(sys.prefix).resolve(), Path(sys.base_prefix), Path(sys.base_prefix).resolve()],
            "<temp>": [Path(tempfile.gettempdir()), Path(tempfile.gettempdir()).resolve()],
            "<home>": [Path.home(), Path.home().resolve()],
        }
        for placeholder, paths in locations.items():
            self.cleaner.know_location(placeholder, *paths)
        self.environment = {name: os.environ[name] for name in ENVIRONMENT_ALLOWLIST if name in os.environ} | {
            "PYTHONHASHSEED": "0", "PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1",
        }
        self.processes: list[dict] = []
        self.reasons: list[tuple[str, str]] = []  # (status, reason)
        self.redacted: set = set()  # identities whose secrets were replaced in stored output
        self.current: subprocess.Popen | None = None

    def fail(self, status: str, reason: str) -> None:
        self.reasons.append((status, reason))

    def start(self, version: str, mode: str, order: str | None, extra: list[str], requests: int | None):
        """Start one runner process, watch it until it ends or is stopped, and record what happened."""
        name = "describe.json" if mode == "describe" else f"run-{order}.jsonl"
        relative = f"{version}/{name}"
        output_file = self.output / version / name
        arguments = [
            sys.executable, "-B", str(RUNNER), mode, "--tree", str(self.trees[version]), "--label", version,
            "--dataset", str(self.output / "dataset.json"), "--credentials", str(self.credentials_path),
            "--settings", str(self.settings_path), *extra, "--output", str(output_file),
        ]
        limits = self.settings["output_limits"]
        time_limit = self.settings["time_limits"][mode]
        stopped = None
        with tempfile.TemporaryDirectory(prefix="supervise-runs-", ignore_cleanup_errors=True) as work:
            process = self.current = subprocess.Popen(
                arguments, cwd=work, env=self.environment,
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            )
            streams = {name: Stream(getattr(process, name), limits["stream_bytes"]) for name in ("stdout", "stderr")}
            began = time.monotonic()
            while True:
                try:
                    process.wait(timeout=POLL_SECONDS)
                    break
                except subprocess.TimeoutExpired:
                    pass
                if limit_problem(streams, output_file, limits):
                    stopped = "output_limit"
                    break
                if time.monotonic() - began > time_limit:
                    stopped = "timeout"
                    break
            if process.poll() is None:
                process.kill()
                process.wait()
            for stream in streams.values():
                stream.join(timeout=10)
            process.stdout.close()
            process.stderr.close()
            self.current = None

        # The size limits are checked first, so the outcome does not depend on
        # whether the process was still running when a limit was passed.
        problem = limit_problem(streams, output_file, limits)
        file_truncated = partial_line_removed = False
        if output_file.exists():
            size = output_file.stat().st_size
            if size > limits["result_bytes"]:
                cut_to_whole_lines(output_file, limits["result_bytes"])
                file_truncated = True
            elif size and not output_file.read_bytes().endswith(b"\n"):
                cut_to_whole_lines(output_file, size)
                partial_line_removed = True
        records, corrupt = read_records(output_file)

        exit_code = None if stopped else process.returncode
        if problem:
            outcome, reason = "output_limit", (f"stopped because {problem}" if stopped else problem)
        elif stopped == "timeout":
            outcome, reason = "timeout", f"stopped after {time_limit:g} seconds, the time limit for {mode}"
        else:
            outcome, reason = classify(mode, process.returncode, records, corrupt, requests)

        entry = {
            "version": version, "mode": mode, "order": order, "file": relative,
            "exit_code": exit_code, "outcome": outcome, "reason": reason,
            "observations": None if mode == "describe" else sum(r.get("type") == "observation" for r in records),
            "in_flight": None if outcome == "finished" else in_flight(records),
            **{
                name: kept_output(bytes(stream.held), stream.total, self.cleaner, self.redacted)
                for name, stream in streams.items()
            },
            "file_truncated": file_truncated, "partial_line_removed": partial_line_removed,
        }
        self.processes.append(entry)
        if outcome != "finished":
            label = f"{version} {mode}" + (f" {order}" if order else "")
            self.fail("incomplete", f"{label} did not finish: {outcome}")
        return entry, records

    def describe(self, version: str) -> dict | None:
        entry, records = self.start(version, "describe", None, [], None)
        return records[0] if entry["outcome"] == "finished" else None

    def make_plan(self, descriptions: dict):
        try:
            plan = plan_from_config(
                descriptions["before"]["openapi"]["generated"], descriptions["after"]["openapi"]["generated"],
                read_json(self.output / "dataset.json"), self.settings,
            )
        except (PlanError, KeyError, TypeError, ValueError) as error:
            self.fail("incomplete", f"no plan was made, because the planner refused: {type(error).__name__}: {error}")
            return None
        (self.output / "plan.json").write_text(json.dumps(plan.to_dict(), indent=2) + "\n", encoding="utf-8", newline="\n")
        (self.output / "plan-summary.txt").write_text(summary(plan) + "\n", encoding="utf-8", newline="\n")
        return plan

    def order_check(self, version: str, runs: dict) -> dict:
        if any(entry["outcome"] != "finished" for entry, _ in runs.values()):
            return {"result": "not_checked", "reason": "not every order finished"}
        observed = [
            {record["id"]: record for record in records if record.get("type") == "observation"}
            for _, records in runs.values()
        ]
        ids = sorted(set().union(*observed))
        differ = [rid for rid in ids if not observed[0].get(rid) == observed[1].get(rid) == observed[2].get(rid)]
        if not differ:
            return {"result": "agree"}
        self.fail("inconsistent", f"the three orders disagree on {len(differ)} requests in {version}")
        return {"result": "differ", "count": len(differ), "first": differ[:20]}

    def secret_scan(self) -> dict:
        """Search every file for every secret. A file that holds one is removed."""
        scanned, removed = [], []
        for path in sorted(self.output.rglob("*")):
            if not path.is_file():
                continue
            relative = path.relative_to(self.output).as_posix()
            content = path.read_bytes()
            found = sorted({
                identity for secret, identity in self.cleaner.secrets
                if any(form.encode("utf-8") in content for form in written_forms(secret))
            })
            scanned.append(relative)
            if found:
                path.unlink()
                removed.append({"file": relative, "identities": found})
                held = " and ".join(f"'{identity}'" for identity in found)
                self.fail("invalid", f"{relative} held a secret of {held}, so the file was removed")
        return {"files": sorted(scanned), "removed": sorted(removed, key=lambda r: r["file"])}

    def run(self) -> dict:
        (self.output / "before").mkdir(parents=True)
        (self.output / "after").mkdir()
        # The copy is made before any version code runs. Every process gets it.
        shutil.copyfile(self.dataset_source, self.output / "dataset.json")
        dataset_sha256 = hashlib.sha256((self.output / "dataset.json").read_bytes()).hexdigest()

        descriptions = {version: self.describe(version) for version in VERSIONS}
        described = {version: d for version, d in descriptions.items() if d is not None}
        starting = {v: d["shared_dataset"]["starting_state_sha256"] for v, d in described.items()}
        own_seed = {v: d["own_seed"]["sha256"] for v, d in described.items()}
        for version, description in described.items():
            if description["shared_dataset"]["dataset_sha256"] != dataset_sha256:
                self.fail("invalid", f"{version} describe reported a different dataset than the shared copy")

        plan = None
        if len(described) < 2:
            for version in VERSIONS:
                if version not in described:
                    self.fail("incomplete", f"no plan was made, because {version} could not be described")
        elif starting["before"] != starting["after"]:
            self.fail(
                "incomparable",
                "before and after start from different states, so no request was sent: "
                "the same dataset loads differently into each version",
            )
        else:
            plan = self.make_plan(descriptions)

        order_checks = None
        if plan is not None:
            order_checks = {}
            plan_file = self.output / "plan.json"
            for version in VERSIONS:
                runs = {}
                for order in ORDERS:
                    extra = ["--plan", str(plan_file), "--order", order]
                    if order == "planned":
                        # Which source lines ran. The other orders send the same requests.
                        extra += ["--lines", str(self.output / version / "lines.json")]
                    entry, records = self.start(version, "run", order, extra, len(plan.requests))
                    runs[order] = (entry, records)
                    first = records[0] if records and records[0].get("type") == "run_started" else None
                    if first is None:
                        continue
                    label = f"{version} run {order}"
                    if first.get("dataset_sha256") != dataset_sha256:
                        self.fail("invalid", f"{label} reported a different dataset than the shared copy")
                    if first.get("starting_state_sha256") != starting[version]:
                        self.fail("incomplete", f"{label} started from a different state than {version}'s description")
                order_checks[version] = self.order_check(version, runs)

        scan = self.secret_scan()
        statuses = [status for status, _ in self.reasons]
        status = next((s for s in STATUSES if s in statuses), "complete")
        return {
            "type": "investigation", "format": FORMAT, "isolation": ISOLATION,
            "status": status, "status_note": STATUS_NOTE, "reasons": [reason for _, reason in self.reasons],
            "dataset": {
                "file": "dataset.json",
                "copied_from": {"version": "before", "path": self.settings["dataset"]},
                "sha256": dataset_sha256,
            },
            "starting_state": both(starting),
            "own_seed": both(own_seed),
            "openapi_matches_committed": {v: (d["openapi"]["equal"] if d else None) for v, d in descriptions.items()},
            "state_scope": state_scope(self.settings),
            "limits": {"time_limits": self.settings["time_limits"], "output_limits": self.settings["output_limits"]},
            "plan": None if plan is None else {
                "file": "plan.json", "summary": "plan-summary.txt",
                "requests": len(plan.requests), "not_examined": plan.not_examined,
            },
            "processes": self.processes,
            "order_check": order_checks,
            "secret_scan": scan,
        }

    def stop_current(self) -> None:
        if self.current is not None and self.current.poll() is None:
            self.current.kill()
            self.current.wait()


def both(values: dict) -> dict:
    """A fingerprint for each version, and whether the two are equal."""
    found = {version: values.get(version) for version in VERSIONS}
    equal = found["before"] == found["after"] if None not in found.values() else None
    return found | {"equal": equal}


def written_forms(secret: str) -> set[str]:
    """A secret as it is written raw, and as JSON escapes it with and without ensure_ascii."""
    return {secret, json.dumps(secret, ensure_ascii=False)[1:-1], json.dumps(secret)[1:-1]}


def write_investigation(path: Path, record: dict, secrets: list[tuple[str, str]]) -> dict:
    """Write the record, unless a secret is still in it. Then write only a short invalid record."""
    text = json.dumps(record, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    found = sorted({identity for secret, identity in secrets if any(form in text for form in written_forms(secret))})
    if found:
        held = " and ".join(f"'{identity}'" for identity in found)
        record = {
            "type": "investigation", "format": FORMAT, "isolation": ISOLATION, "status": "invalid",
            "status_note": STATUS_NOTE,
            "reasons": [f"the investigation record still held a secret of {held} after redaction, so only this short record was written"],
        }
        text = json.dumps(record, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    path.write_text(text, encoding="utf-8", newline="\n")
    return record


def main(arguments: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--before", type=Path, required=True, help="the version folder before the change")
    parser.add_argument("--after", type=Path, required=True, help="the version folder after the change")
    parser.add_argument("--credentials", type=Path, required=True, help="the credentials file")
    parser.add_argument("--output", type=Path, required=True, help="a new or empty folder for the evidence")
    parser.add_argument("--settings", type=Path, default=SETTINGS_PATH, help="defaults to our evals/observe.json")
    options = parser.parse_args(arguments)

    try:
        settings = check_settings(read_input(options.settings, "settings"))
        identities = check_credentials_for(settings, read_input(options.credentials, "credentials"))
        before, after, output = check_folders(options.before, options.after, options.output)
        dataset = check_dataset(before, settings["dataset"])
    except Refused as refused:
        failed = {"type": "failed", "outcome": "tool_error", "stage": "checking_inputs", "reason": str(refused)}
        print(json.dumps(failed, ensure_ascii=True))
        return 2

    investigation = Investigation(options, settings, identities, before, after, output, dataset)
    try:
        record = investigation.run()
    except Exception as error:  # a fault in the supervisor itself: our fault, so invalid
        record = {
            "type": "investigation", "format": FORMAT, "isolation": ISOLATION, "status": "invalid",
            "status_note": STATUS_NOTE,
            "reasons": [f"the supervisor failed: {type(error).__name__}: {error}"],
            "processes": investigation.processes,
        }
    finally:
        investigation.stop_current()
    redacted = set(investigation.redacted)
    cleaned = investigation.cleaner.clean(record, redacted)
    if redacted:
        cleaned["redacted"] = sorted(redacted)
    output.mkdir(parents=True, exist_ok=True)
    written = write_investigation(output / "investigation.json", cleaned, investigation.cleaner.secrets)
    printed = {"type": "investigation", "status": written["status"], "reasons": written["reasons"], "file": "investigation.json"}
    print(json.dumps(printed, ensure_ascii=True))
    return 0 if written["status"] == "complete" else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
