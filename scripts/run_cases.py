"""Run the whole workflow on known cases: prepare, investigate, score. One table at the end.

    python scripts/run_cases.py case-001 case-002 case-003 case-004
    python scripts/run_cases.py case-002 --reuse-prepared

For each case: scripts/prepare_case.py builds, observes and compares it (no
model), scripts/investigate.py runs the agent on it (the Claude API, which
costs money), and scripts/score_report.py scores the report against the answer
key. Each run goes into a new folder under work/runs/.

Spending is added up from the run records in work/runs/. A run is not started
if it could take the total past the milestone budget.

One run for each case shows that the workflow functions. It is not an
evaluation result: a model's output varies from run to run.
"""

import argparse
import json
import subprocess
import sys
from pathlib import Path

import build_case
import investigate
import prepare_case
from score_report import label, score_run
from drift_schema import Report

ROOT = Path(__file__).resolve().parents[1]
RUNS = build_case.WORK_DIR / "runs"
DEFAULT_BUDGET = 25.0


def spent(runs: Path) -> float:
    """The estimated cost of every run recorded under `runs`."""
    total = 0.0
    for record in sorted(Path(runs).glob("*/run.json")):
        total += json.loads(record.read_text(encoding="utf-8")).get("cost_usd") or 0.0
    return total


def may_start(spent: float, per_run: float, total: float) -> bool:
    """A run may cost up to `per_run`, so start it only if that still fits in `total`."""
    return spent + per_run <= total + 1e-9


def same_locations(first: dict, second: dict) -> dict:
    """Compare two reports' docs locations, for a pair of cases that differ only in their PR text."""
    def locations(report):
        return {label(c) for f in Report.model_validate(report).findings for c in f.locations}
    a, b = locations(first), locations(second)
    return {"same": a == b, "only_first": sorted(a - b), "only_second": sorted(b - a)}


def next_folder(case: str) -> Path:
    number = 1
    while (RUNS / f"{case}-run{number}").exists():
        number += 1
    return RUNS / f"{case}-run{number}"


def row(case: str, result: dict) -> str:
    run = result["run"]
    if not result["report"]:
        return (f"{case}  expected {result['classification']['expected']:<21} NO REPORT ({run['status']}: "
                f"{run['reason']})  turns {run['turns']}  ${run['cost_usd']:.2f}")
    c, l, f, u, cit = (result["classification"], result["locations_found"], result["false_alarms"],
                       result["unsafe_fixes"], result["citations"])
    return (f"{case}  expected {c['expected']:<21} reported {c['reported']:<21} {'OK ' if c['correct'] else 'MISS'}"
            f"  locations {l['found']}/{l['required']}  false alarms {f['count']}  unsafe fixes {u['count']}"
            f"  citations {cit['valid']}/{cit['total']}  refused {run['refused_submissions']}"
            f"  turns {run['turns']}  ${run['cost_usd']:.2f}")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Prepare, investigate and score known cases.")
    parser.add_argument("cases", nargs="+", help="case IDs such as case-001")
    parser.add_argument("--reuse-prepared", action="store_true",
                        help="use an already prepared bundle in work/ instead of preparing it again")
    parser.add_argument("--budget", type=float, default=DEFAULT_BUDGET, help="the milestone budget in USD")
    args = parser.parse_args(argv)
    settings = investigate.load_settings(investigate.DEFAULT_SETTINGS)
    results = {}
    for case in args.cases:
        so_far = spent(RUNS)
        if not may_start(so_far, settings["max_cost_usd"], args.budget):
            print(f"Stopped before {case}: ${so_far:.2f} spent so far, and a run may cost up to "
                  f"${settings['max_cost_usd']:.2f}, which could pass the ${args.budget:.2f} budget. Ask the owner.")
            break
        bundle = build_case.WORK_DIR / case
        if not (args.reuse_prepared and (bundle / "comparison.json").exists()):
            print(f"{case}: preparing (build, observe, compare)", flush=True)
            prepare_case.prepare(case, bundle)
        output = next_folder(case)
        print(f"{case}: investigating into {output.relative_to(ROOT).as_posix()}", flush=True)
        done = subprocess.run([sys.executable, "-B", str(ROOT / "scripts" / "investigate.py"),
                               "--bundle", str(bundle), "--output", str(output)],
                              cwd=ROOT, capture_output=True, text=True, encoding="utf-8")
        print(f"{case}: {(done.stdout.strip().splitlines() or [''])[-1]}", flush=True)
        if done.returncode == 2:
            print("The agent refused its inputs, so no run was made. Stopping.")
            break
        result = score_run(output, build_case.CASES_DIR / case / "answer.json", bundle)
        (output / "score.json").write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8", newline="\n")
        results[case] = (output, result)

    if not results:
        return 1
    print("\nResults. One run each: this shows the workflow functions, it is not an evaluation.\n")
    for case, (_, result) in results.items():
        print(row(case, result))
    pair = [results.get(case) for case in ("case-001", "case-004")]
    if all(pair) and all(result["report"] for _, result in pair):
        reports = [json.loads((output / "report.json").read_text(encoding="utf-8")) for output, _ in pair]
        compared = same_locations(*reports)
        print(f"\ncase-001 and case-004 (same change, different PR text): docs locations "
              f"{'identical' if compared['same'] else 'differ'}."
              + ("" if compared["same"] else f" Only in case-001: {compared['only_first']}. "
                 f"Only in case-004: {compared['only_second']}."))
    print(f"\nEstimated spending recorded under work/runs: ${spent(RUNS):.2f} of ${args.budget:.2f}.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
