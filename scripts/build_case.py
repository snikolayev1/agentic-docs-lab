"""Build the input bundle for one evaluation case.

    python scripts/build_case.py case-001

A case is stored as a base commit, a patch and a pull request description.
This script turns it into a folder containing everything a drift detector is
allowed to see, and nothing else:

    work/case-001/
        pr.md               what the author says the change is for
        change.diff         the Git diff
        before/             code, tests, spec and docs before the change
        after/              the same files after the change
        test-results.json   the result of actually running the tests in after/

Every method we compare (baseline, single model call, agent) gets this same
folder. The implementation log, answer keys and Git history are never in it.
"""

import io
import json
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import xml.etree.ElementTree as ET
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CASES_DIR = ROOT / "evals" / "cases"
WORK_DIR = ROOT / "work"

# An allowlist: a file added to the repository later stays hidden unless it
# lives under one of these paths.
VISIBLE = ["docs", "openapi", "pytest.ini", "scripts", "src", "tests"]

# Every case starts from this commit of the product. At it, scripts/ and tests/
# hold only the product's own checks: a later commit would also hold this
# project's tooling, and a bundle would show it to the method being measured.
# Changing it is a deliberate, logged decision.
PRODUCT_BASE = "f14534f75247a94e10b6e1afcf35da2dbe7c7ef6"

# The longest any one command may take: a Git step, or a case's test run. A
# hanging test would otherwise stop the build, and the evaluation, forever.
COMMAND_SECONDS = 300

# Git for Windows converts line endings to CRLF by default. A bundle must not
# depend on the Git settings of the machine that builds it.
GIT = ["git", "-c", "core.autocrlf=false", "-c", "core.eol=lf"]


class CaseError(Exception):
    pass


def run(command: list[str], cwd: Path) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(command, cwd=cwd, capture_output=True, timeout=COMMAND_SECONDS)
    except subprocess.TimeoutExpired:
        # subprocess.run has already stopped the process.
        tool = "pytest" if "pytest" in command else "git"
        raise CaseError(f"{tool} in {cwd.name}/ did not finish within {COMMAND_SECONDS} seconds and was stopped") from None


def export_commit(commit: str, destination: Path) -> None:
    """Write the visible files, as they were at `commit`, into `destination`."""
    result = run([*GIT, "archive", "--format=tar", commit, "--", *VISIBLE], cwd=ROOT)
    if result.returncode != 0:
        raise CaseError(f"could not read commit {commit}:\n{result.stderr.decode()}")
    destination.mkdir()
    with tarfile.open(fileobj=io.BytesIO(result.stdout)) as archive:
        archive.extractall(destination, filter="data")


def run_tests(tree: Path, scratch: Path) -> list[dict[str, str]]:
    """Run the test suite of `tree` and return one record per test."""
    report = scratch / "junit.xml"
    command = [
        sys.executable, "-B", "-m", "pytest",
        "-p", "no:cacheprovider", f"--junitxml={report}",
    ]
    result = run(command, cwd=tree)
    # pytest exits with 0 if all tests passed and 1 if some failed. Anything
    # else means it could not run them, which is not a test result.
    if result.returncode not in (0, 1) or not report.exists():
        raise CaseError(f"pytest could not run in {tree.name}/:\n{result.stdout.decode()}")

    records = []
    for case in ET.parse(report).iter("testcase"):
        record = {"test": f"{case.get('classname')}::{case.get('name')}", "outcome": "passed"}
        for tag, outcome in [("failure", "failed"), ("error", "error"), ("skipped", "skipped")]:
            element = case.find(tag)
            if element is not None:
                record["outcome"] = outcome
                # The `message` attribute can be truncated. The full text is
                # in the body of the element.
                message = element.text or element.get("message", "")
                # Tracebacks contain memory addresses, which differ on every
                # run. Without this, a case would not build the same way twice.
                record["message"] = re.sub(r" at 0x[0-9A-Fa-f]+", " at 0x...", message)
                break
        records.append(record)
    report.unlink()
    return records


def summarize(records: list[dict[str, str]]) -> str:
    counts = Counter(record["outcome"] for record in records)
    return ", ".join(f"{count} {outcome}" for outcome, count in sorted(counts.items(), reverse=True))


def build(case_id: str, destination: Path, cases_dir: Path = CASES_DIR) -> dict[str, str]:
    """Build the bundle for `case_id` in `destination`, replacing what is there.

    `cases_dir` is evals/cases for development cases, evals/holdout for holdout cases.
    """
    case_dir = Path(cases_dir) / case_id
    if not re.fullmatch(r"(case|holdout)-\d{3}", case_id) or not case_dir.is_dir():
        raise CaseError(f"no case called {case_id!r} in {Path(cases_dir).name}")
    commit = json.loads((case_dir / "case.json").read_text(encoding="utf-8"))["base_commit"]
    if commit != PRODUCT_BASE:
        raise CaseError(f"{case_id} starts from {commit!r}, not from the pinned product commit {PRODUCT_BASE}")
    patch = case_dir / "change.patch"

    # Build in a temporary folder outside the repository. `git apply` behaves
    # differently inside a repository, and a failed build leaves nothing behind.
    with tempfile.TemporaryDirectory() as temporary:
        scratch = Path(temporary)
        bundle = scratch / "bundle"
        bundle.mkdir()
        export_commit(commit, bundle / "before")
        export_commit(commit, bundle / "after")

        result = run([*GIT, "apply", str(patch)], cwd=bundle / "after")
        if result.returncode != 0:
            raise CaseError(f"the patch does not apply to {commit}:\n{result.stderr.decode()}")

        # If the starting point is already broken, failures in after/ would
        # not tell us anything about the change.
        before = run_tests(bundle / "before", scratch)
        if any(record["outcome"] != "passed" for record in before):
            raise CaseError(f"tests do not pass before the change: {summarize(before)}")
        after = run_tests(bundle / "after", scratch)

        shutil.copyfile(case_dir / "pr.md", bundle / "pr.md")
        shutil.copyfile(patch, bundle / "change.diff")
        (bundle / "test-results.json").write_text(
            json.dumps(after, indent=2) + "\n", encoding="utf-8", newline="\n"
        )

        if destination.exists():
            shutil.rmtree(destination)
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copytree(bundle, destination)

    return {"before": summarize(before), "after": summarize(after)}


def main(arguments: list[str]) -> int:
    if len(arguments) != 1:
        print("usage: python scripts/build_case.py case-001")
        return 2
    case_id = arguments[0]
    try:
        summary = build(case_id, WORK_DIR / case_id)
    except CaseError as error:
        print(f"error: {error}")
        return 1
    print(f"Built work/{case_id}")
    print(f"  tests before the change: {summary['before']}")
    print(f"  tests after the change:  {summary['after']}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
