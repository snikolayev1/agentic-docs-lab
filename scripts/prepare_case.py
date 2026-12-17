"""Prepare one case for the agent: build its bundle, observe both versions, compare them.

    python scripts/prepare_case.py case-002
    python scripts/prepare_case.py case-002 --output work/case-002

No model is involved. This runs the deterministic half of the workflow:

    build_case.py      pr.md, change.diff, before/, after/, test-results.json
    supervise_runs.py  observe/: both versions described and run in three orders
    compare_runs.py    comparison.json: what differs, and what was not examined

The credentials the supervisor uses stay in evals/ and are passed to it by
path. They are not copied into the bundle, which holds nothing from evals/.
"""

import argparse
import json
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


def prepare(case_id: str, destination: Path) -> dict:
    """Build, observe and compare `case_id` into `destination`, replacing what is there."""
    destination = Path(destination)
    try:
        tests = build_case.build(case_id, destination)
    except build_case.CaseError as error:
        raise PrepareError(str(error)) from None
    # The supervisor exits 1 for an investigation that is not complete. That is
    # still evidence: the comparer records it as not compared, with the reason.
    step([SCRIPTS / "supervise_runs.py", "--before", destination / "before", "--after", destination / "after",
          "--credentials", CREDENTIALS, "--output", destination / "observe"], "the supervisor", (0, 1))
    step([SCRIPTS / "compare_runs.py", "--investigation", destination / "observe",
          "--output", destination / "comparison.json"], "the comparer", (0, 1))
    comparison = json.loads((destination / "comparison.json").read_text(encoding="utf-8"))
    return {
        "case": case_id,
        "tests": tests,
        "investigation": comparison["investigation"]["status"],
        "behavior": comparison["behavior"]["result"],
        "specification": comparison["specification"]["before_vs_after"]["result"],
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Build, observe and compare one case.")
    parser.add_argument("case", help="a case ID such as case-002")
    parser.add_argument("--output", help="the bundle folder. Default: work/<case>")
    args = parser.parse_args(argv)
    destination = Path(args.output) if args.output else build_case.WORK_DIR / args.case
    try:
        summary = prepare(args.case, destination)
    except PrepareError as error:
        print(json.dumps({"type": "failed", "case": args.case, "reason": str(error)}))
        return 1
    print(json.dumps({"type": "prepared", **summary}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
