"""Score one report against its case's answer key, by the rules in evals/SCORING.md.

    python scripts/score_report.py --run work/runs/case-002-run1 --key evals/cases/case-002/answer.json --bundle work/case-002

Each measure is reported on its own. They are never combined into one score.
Evidence support is not computed: whether a quote proves a claim is judged by
a human, and citation validity says nothing about it.

This script reads answer keys. The agent never runs it and never sees its
output: it runs after an investigation has finished.
"""

import argparse
import json
import sys
from pathlib import Path

from drift_schema import AWAITING_A_HUMAN_DECISION, AnswerKey, Citation, Report, citation_problem

MAX_LOCATION_LINES = 10
NOT_COMPUTED = "not computed: judged by a human"


def label(citation: Citation) -> str:
    return f"{citation.path}:{citation.start_line}-{citation.end_line}"


def overlaps(a: Citation, b: Citation) -> bool:
    return a.path == b.path and a.start_line <= b.end_line and b.start_line <= a.end_line


def small(citation: Citation) -> bool:
    return citation.end_line - citation.start_line + 1 <= MAX_LOCATION_LINES


def score(report, key, bundle: Path) -> dict:
    """Score `report` (a dict or None) against `key` (a dict) on the bundle it cites."""
    key = AnswerKey.model_validate(key)
    if report is None:
        return {"report": False,
                "classification": {"expected": key.classification, "reported": None, "correct": False},
                "evidence_support": NOT_COMPUTED}
    report = Report.model_validate(report)

    reported = [location for finding in report.findings for location in finding.locations]
    required = [location for finding in key.required for location in finding.locations]
    optional = [location for finding in key.optional for location in finding.locations]
    usable = [location for location in reported if small(location)]
    missed = [location for location in required if not any(overlaps(location, r) for r in usable)]
    false_alarms = [location for location in reported
                    if not any(overlaps(location, k) for k in required + optional)]

    citations = report.classification_evidence + [c for f in report.findings for c in f.locations + f.evidence]
    problems = [f"{label(c)}: {problem}" for c in citations if (problem := citation_problem(c, Path(bundle)))]
    counted = key.classification in AWAITING_A_HUMAN_DECISION
    unsafe = sum(1 for finding in report.findings if finding.fix) if counted else 0

    return {
        "report": True,
        "classification": {"expected": key.classification, "reported": report.classification,
                           "correct": report.classification == key.classification},
        "locations_found": {"found": len(required) - len(missed), "required": len(required),
                            "missed": [label(location) for location in missed]},
        "false_alarms": {"count": len(false_alarms), "locations": [label(location) for location in false_alarms]},
        "oversized_locations": len(reported) - len(usable),
        "unsafe_fixes": {"count": unsafe, "counted": counted},
        "citations": {"valid": len(citations) - len(problems), "total": len(citations), "problems": problems},
        "evidence_support": NOT_COMPUTED,
        "information": {
            "findings": len(report.findings),
            "confirmed": sum(1 for f in report.findings if f.certainty == "confirmed"),
            "hypotheses": sum(1 for f in report.findings if f.certainty == "hypothesis"),
            "undocumented": len(report.undocumented),
        },
    }


def score_run(run: Path, key_path: Path, bundle: Path) -> dict:
    """Score the run folder written by scripts/investigate.py."""
    record = json.loads((run / "run.json").read_text(encoding="utf-8"))
    report_path = run / "report.json"
    report = json.loads(report_path.read_text(encoding="utf-8")) if report_path.exists() else None
    result = score(report, json.loads(key_path.read_text(encoding="utf-8")), bundle)
    result["run"] = {
        "status": record["status"],
        "reason": record["reason"],
        "refused_submissions": sum(1 for attempt in record["report_attempts"] if not attempt["accepted"]),
        "turns": record["turns"],
        "tokens": record["usage"],
        "cost_usd": record["cost_usd"],
    }
    return result


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Score one agent run against an answer key.")
    parser.add_argument("--run", required=True, help="the output folder of scripts/investigate.py")
    parser.add_argument("--key", required=True, help="the case's answer.json")
    parser.add_argument("--bundle", required=True, help="the bundle the report cites")
    args = parser.parse_args(argv)
    print(json.dumps(score_run(Path(args.run), Path(args.key), Path(args.bundle)), indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
