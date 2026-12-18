"""Prepare one case for the agent: build its bundle, observe both versions, compare them.

    python scripts/prepare_case.py case-002
    python scripts/prepare_case.py case-002 --output ../bundles/case-002 [--replace]

The default work/<case> is replaced each time, as before. Another folder that
already exists is replaced only with --replace. A path through a link or
junction, the drive, the project, the home folder, the folders holding them,
and anything in the project outside work/ are refused, with or without
--replace.

No model is involved. This runs the deterministic half of the workflow:

    build_case.py      pr.md, change.diff, before/, after/, test-results.json
    supervise_runs.py  observe/: both versions described and run in three orders
    compare_runs.py    comparison.json: what differs, and what was not examined
    changed_coverage.py  coverage.json: which changed lines ran while observed

The credentials the supervisor uses stay in evals/ and are passed to it by
path. They are not copied into the bundle, which holds nothing from evals/.
"""

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

import build_case

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
CREDENTIALS = ROOT / "evals" / "credentials.test-only.json"


class PrepareError(Exception):
    pass


def step(command: list, name: str, accepted: tuple[int, ...]) -> None:
    result = subprocess.run([sys.executable, "-B", *map(str, command)], cwd=ROOT, capture_output=True,
                            text=True, encoding="utf-8")
    if result.returncode not in accepted:
        last = (result.stdout.strip().splitlines() or [""])[-1]
        raise PrepareError(f"{name} exited with {result.returncode}: {last[:500]}")


def checked_destination(case_id: str, given: Path, replace: bool) -> Path:
    """The destination, resolved, if preparing may write there. The build deletes an existing one.

    Refused always: a path through a link or junction at any level, the drive, the project,
    the home folder or any folder holding them, and anything in the project outside work/,
    or work/ itself. An existing folder other than the default work/<case> is replaced only
    with `replace`.
    """
    # Every existing part of the path, the destination and the folders above it. abspath applies ".."
    # to the text, as Windows does, so these are the folders the path really passes through.
    spelled = Path(os.path.abspath(given))
    for part in (spelled, *spelled.parents):
        if part.is_symlink() or part.is_junction():
            raise PrepareError(f"{given} passes through a link or junction: refused. Give the real folder")
    target = given.resolve()
    work = build_case.WORK_DIR.resolve()
    home = Path.home().resolve()
    if target == Path(target.anchor) or target in (ROOT, *ROOT.parents) or target in (home, *home.parents):
        raise PrepareError(f"{given} is the drive, the project, the home folder or a folder holding them: refused")
    if target.is_relative_to(ROOT) and not (target.is_relative_to(work) and target != work):
        raise PrepareError(f"{given} is in the project but not in a folder under work/: refused")
    if target.exists():
        if not target.is_dir():
            raise PrepareError(f"{given} is a file, not a folder: refused")
        if target != work / case_id and not replace:
            raise PrepareError(f"{given} already exists and was left as it is. Give a new folder, "
                               "or add --replace to replace it")
    return target


def prepare(case_id: str, destination: Path, replace: bool = False, cases_dir: Path | None = None) -> dict:
    """Build, observe and compare `case_id` into `destination`.

    The default destination, work/<case>, is replaced. Any other existing folder only with `replace`.
    """
    destination = checked_destination(case_id, Path(destination), replace)
    try:
        tests = build_case.build(case_id, destination, *([cases_dir] if cases_dir else []))
    except build_case.CaseError as error:
        raise PrepareError(str(error)) from None
    # The supervisor exits 1 for an investigation that is not complete. That is
    # still evidence: the comparer records it as not compared, with the reason.
    step([SCRIPTS / "supervise_runs.py", "--before", destination / "before", "--after", destination / "after",
          "--credentials", CREDENTIALS, "--output", destination / "observe"], "the supervisor", (0, 1))
    step([SCRIPTS / "compare_runs.py", "--investigation", destination / "observe",
          "--output", destination / "comparison.json"], "the comparer", (0, 1))
    # Exit 1 is incomplete coverage: recorded in coverage.json, with the reasons.
    step([SCRIPTS / "changed_coverage.py", "--bundle", destination], "the coverage check", (0, 1))
    comparison = json.loads((destination / "comparison.json").read_text(encoding="utf-8"))
    coverage_file = destination / "coverage.json"
    coverage = json.loads(coverage_file.read_text(encoding="utf-8")) if coverage_file.is_file() else None
    return {
        "case": case_id,
        "tests": tests,
        "investigation": comparison["investigation"]["status"],
        "behavior": comparison["behavior"]["result"],
        "specification": comparison["specification"]["before_vs_after"]["result"],
        "coverage": coverage["status"] if coverage else "missing",
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Build, observe and compare one case.")
    parser.add_argument("case", help="a case ID such as case-002")
    parser.add_argument("--output", help="the bundle folder. Default: work/<case>, which is replaced if it exists")
    parser.add_argument("--replace", action="store_true",
                        help="replace an existing --output folder. Without it, an existing folder is refused")
    args = parser.parse_args(argv)
    destination = Path(args.output) if args.output else build_case.WORK_DIR / args.case
    try:
        summary = prepare(args.case, destination, replace=args.replace)
    except PrepareError as error:
        print(json.dumps({"type": "failed", "case": args.case, "reason": str(error)}))
        return 1
    print(json.dumps({"type": "prepared", **summary}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
