"""The rules a report must meet before an agent run accepts it.

The model hands in a report with submit_report. This module checks it with
code. A report that breaks a rule is refused, and the list of problems goes
back to the model, which may fix them and try again.

Code can check that every quote exists where it is said to, and that the
report's shape is consistent with its classification. It cannot check that a
quote proves the claim. That stays a human judgment (evals/SCORING.md).

Every report a model writes is checked here: the agent's when it is submitted,
and any other method's when it is scored (score_report.py, check_rules). A
problem is reported, never fixed: the report itself is not changed.
"""

import json

from pydantic import ValidationError

from bundle_tools import Bundle, ToolError
from changed_coverage import no_change_blockers
from drift_schema import AWAITING_A_HUMAN_DECISION, Report, citation_problem

MAX_LOCATION_LINES = 10  # evals/SCORING.md: a longer location finds nothing
DOCS = ("before/docs/", "after/docs/")


def is_product_evidence(path: str) -> bool:
    """A quote about what the product does: anything but the PR text and the docs."""
    return path != "pr.md" and not path.startswith(DOCS)


def citation_problems(citations, where: str, bundle: Bundle) -> list[str]:
    problems = []
    for index, citation in enumerate(citations):
        label = f"{where}[{index}]"
        if not bundle.has(citation.path):
            problems.append(f"{label}: {citation.path} is not a file in the bundle")
            continue
        problem = citation_problem(citation, bundle.root)
        if problem:
            problems.append(f"{label}: {problem}")
    return problems


def comparison_problems(comparison: dict) -> list[str]:
    """Why the comparison does not support no_change_detected, if it does not."""
    problems = []
    behavior = (comparison.get("behavior") or {}).get("result")
    if behavior != "no_differences_found":
        problems.append(f"no_change_detected contradicts the comparison: its behavior result is {behavior}")
    specification = comparison.get("specification") or {}
    compared = (specification.get("before_vs_after") or {}).get("result")
    if compared != "no_differences_found":
        problems.append(f"no_change_detected contradicts the comparison: its specification result is {compared}")
    for version, item in sorted((specification.get("committed") or {}).items()):
        if (item or {}).get("result") != "matches":
            problems.append(f"no_change_detected contradicts the comparison: the committed document of {version} "
                            f"does not match the generated one ({(item or {}).get('result')})")
    return problems


def coverage_problems(bundle: Bundle) -> list[str]:
    """Why coverage.json does not support no_change_detected: the rule the deterministic baseline also applies."""
    coverage = None
    if bundle.has("coverage.json"):
        try:
            coverage = json.loads(bundle.text("coverage.json"))
        except (ValueError, ToolError):
            return ["no_change_detected needs coverage showing that every changed line ran, and coverage.json "
                    "could not be read, so it is not known whether they ran"]
    return [f"no_change_detected needs coverage showing that every changed line ran: {blocker}"
            for blocker in no_change_blockers(coverage)]


def check_report(data, bundle: Bundle, comparison: dict) -> tuple[Report | None, list[str]]:
    """Return the report and no problems, or None and every problem found."""
    try:
        report = Report.model_validate(data)
    except ValidationError as error:
        return None, [
            "the report does not match the schema: "
            + ".".join(str(step) for step in issue["loc"]) + ": " + issue["msg"]
            for issue in error.errors()
        ]

    problems = []
    classification = report.classification
    awaiting = classification in AWAITING_A_HUMAN_DECISION

    problems += citation_problems(report.classification_evidence, "classification_evidence", bundle)
    for number, finding in enumerate(report.findings):
        where = f"findings[{number}]"
        problems += citation_problems(finding.locations, f"{where}.locations", bundle)
        problems += citation_problems(finding.evidence, f"{where}.evidence", bundle)
        for index, location in enumerate(finding.locations):
            if not location.path.startswith("after/docs/"):
                problems.append(f"{where}.locations[{index}]: a location must quote a line in after/docs, "
                                "the docs a reader gets after the change")
            if location.end_line - location.start_line + 1 > MAX_LOCATION_LINES:
                problems.append(f"{where}.locations[{index}]: a location may span at most "
                                f"{MAX_LOCATION_LINES} lines")
        if finding.certainty == "confirmed" and not any(is_product_evidence(c.path) for c in finding.evidence):
            problems.append(f"{where}: a confirmed finding needs evidence from outside the docs and the PR")
        if finding.certainty == "hypothesis":
            if not (finding.unverified or "").strip():
                problems.append(f"{where}: a hypothesis must say what is unverified")
            if finding.fix:
                problems.append(f"{where}: a hypothesis may not propose a fix")
        if awaiting and finding.fix:
            problems.append(f"{where}: no fix may be proposed for {classification}, "
                            "because a human must decide first")

    evidence = report.classification_evidence
    if not evidence:
        problems.append("classification_evidence is empty: quote what supports the classification")
    elif classification in ("intended_change", "potential_regression"):
        if not any(c.path == "pr.md" for c in evidence):
            problems.append(f"classification_evidence must quote pr.md for {classification}: "
                            "the author's own words")
        if classification == "potential_regression" and not any(is_product_evidence(c.path) for c in evidence):
            problems.append("classification_evidence for potential_regression must also quote product evidence "
                            "that contradicts the PR: the comparison, an observation, test results, source, "
                            "tests or the diff")
    if awaiting and not (report.question or "").strip():
        problems.append(f"a {classification} report needs a question for a human")

    if classification == "no_change_detected":
        if report.findings:
            problems.append("no_change_detected may not list findings")
        if not any(sentence.strip() for sentence in report.not_examined):
            problems.append("no_change_detected needs at least one not_examined sentence: "
                            "it is a statement about what was checked")
        problems += comparison_problems(comparison)
        problems += coverage_problems(bundle)

    return (None, problems) if problems else (report, [])
