"""The one-shot baseline: one Claude call with no tools, answering with a report in a fixed JSON format.

It answers the evaluation's second comparison (design/evaluation.md, "Methods"): what does a single model call
conclude from a fixed selection of the evidence, chosen by code? Same model, effort and output limit as the agent
(agent/settings.json). It gets:
- the briefing the agent gets, without its list of files to read with tools, and with the whole diff
- every file in after/docs, the after version of each source file the diff changes, pr.md, and the records of
  the tests that did not pass, all with numbered lines so that a quote can be cited

It never sees before/, the tests' source, other source files, the raw observations or comparison.json itself.

The request goes through `client`, which in an evaluation is a spending.Session: the gate prices it, refuses it if
it could pass the run's cap, and holds the key. This module never reads a key and never builds a client. The one
paid entry point is scripts/run_eval.py; the command line here only prints the context.

Every byte sent is recorded: request.json is the request as passed to the client, and context.md is its message.
The report is validated against the report schema, not against the report rules: it gets one attempt and no
feedback, and its rule problems are counted when it is scored (check_rules).
"""

import argparse
import hashlib
import json
import sys
from decimal import Decimal
from pathlib import Path

from pydantic import ValidationError

import bundle_tools
import investigate as agent  # its helpers for reading responses and writing outputs
import spending
from bundle_tools import Bundle, BundleError
from drift_schema import Report

METHOD = "oneshot"
TESTS_HEADING = "### test-results.json: the records of the tests that did not pass"
FILES_SECTION = "\n\n## Files in the bundle\n"
LONG_DIFF = "too long to include here. Read it with read_file on change.diff."
BRIEFING_SOURCES = ["pr.md", "change.diff", "comparison.json", "coverage.json", "test-results.json"]
BYLINE = ("Written by one model call with no tools, from a fixed selection of the evidence, and not checked when "
          "it was written. Whether the evidence proves each claim has not been judged by a human.")


class Refused(Exception):
    """The evidence may not go to a model. Nothing is sent."""


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


# --- The answer's format -------------------------------------------------------------------------------------------


def nullable(kind: str) -> dict:
    return {"anyOf": [{"type": kind}, {"type": "null"}]}


def strict(properties: dict) -> dict:
    """An object whose every property is required and that allows no other: what structured output needs."""
    return {"type": "object", "properties": properties, "required": list(properties), "additionalProperties": False}


CITATION_SCHEMA = strict({"path": {"type": "string"}, "start_line": {"type": "integer"},
                          "end_line": {"type": "integer"}, "quote": {"type": "string"}})
FINDING_SCHEMA = strict({
    "claim": {"type": "string"},
    "locations": {"type": "array", "items": CITATION_SCHEMA},
    "evidence": {"type": "array", "items": CITATION_SCHEMA},
    "fix": nullable("string"),
    "certainty": {"type": "string", "enum": ["confirmed", "hypothesis"]},
    "unverified": nullable("string"),
})
# drift_schema.Report as JSON Schema, within what structured output supports: no length or number limits. Report
# itself still checks those when the answer is read.
REPORT_SCHEMA = strict({
    "classification": {"type": "string", "enum": ["intended_change", "potential_regression", "needs_clarification",
                                                  "no_change_detected"]},
    "summary": {"type": "string"},
    "question": nullable("string"),
    "findings": {"type": "array", "items": FINDING_SCHEMA},
    "classification_evidence": {"type": "array", "items": CITATION_SCHEMA},
    "not_examined": {"type": "array", "items": {"type": "string"}},
    "undocumented": {"type": "array", "items": {"type": "string"}},
})


def schema_sha256() -> str:
    return sha256(json.dumps(REPORT_SCHEMA, sort_keys=True).encode("utf-8"))


# --- The context ---------------------------------------------------------------------------------------------------


def numbered(lines: list[str], numbers=None) -> str:
    """Lines as read_file numbers them. With `numbers`, only those lines, and "..." where lines are left out."""
    chosen = numbers if numbers is not None else range(1, len(lines) + 1)
    out, previous = [], None
    for number in chosen:
        if previous is not None and number != previous + 1:
            out.append("  ...")
        out.append(f"{number:>5}| {lines[number - 1]}")
        previous = number
    return bundle_tools.fenced("\n".join(out) if out else "(empty)")


def changed_source(bundle: Bundle) -> list[str]:
    """The after version of each file under src/ that the diff changes, as bundle paths."""
    names = []
    for line in bundle.lines("change.diff") if bundle.has("change.diff") else []:
        if line.startswith("diff --git "):
            name = "after/" + line.split(" b/", 1)[-1]
            if name.startswith("after/src/") and bundle.has(name) and name not in names:
                names.append(name)
    return names


def failing_test_lines(bundle: Bundle) -> list[int]:
    """The lines of test-results.json that hold the records of tests that did not pass."""
    if not bundle.has("test-results.json"):
        return []
    try:
        records = json.loads(bundle.text("test-results.json"))
    except ValueError:
        return []
    lines = bundle.lines("test-results.json")
    chosen = []
    for record in records if isinstance(records, list) else []:
        if not isinstance(record, dict) or record.get("outcome") == "passed":
            continue
        marker = f'"test": {json.dumps(record.get("test"))}'
        at = next((n for n, line in enumerate(lines, 1) if marker in line), None)
        if at is None:
            continue
        start = at
        while start > 1 and "{" not in lines[start - 1]:
            start -= 1
        end = at
        while end < len(lines) and not lines[end - 1].strip().startswith("}"):
            end += 1
        chosen += [n for n in range(start, end + 1) if n not in chosen]
    return chosen


def context(bundle: Bundle) -> str:
    """The one message the model gets. The same bundle gives the same text."""
    briefing = bundle_tools.briefing(bundle)
    briefing = briefing.split(FILES_SECTION, 1)[0].rstrip("\n")  # the tools' file list: not for a call with no tools
    long_diff = LONG_DIFF in briefing
    briefing = briefing.replace(LONG_DIFF, "so it is given in full under change.diff, below.")
    parts = [briefing, "## Files, with numbered lines",
             "Each line starts with its line number in the file and \"| \". The numbers are not part of the file: "
             "quote only the text after \"| \"."]
    parts += ["### pr.md", numbered(bundle.lines("pr.md"))] if bundle.has("pr.md") else []
    if long_diff:
        parts += ["### change.diff", numbered(bundle.lines("change.diff"))]
    for name in [n for n in bundle.files if n.startswith("after/docs/")]:
        parts += [f"### {name}", numbered(bundle.lines(name))]
    for name in changed_source(bundle):
        parts += [f"### {name}", numbered(bundle.lines(name))]
    failing = failing_test_lines(bundle)
    if failing:
        parts += [TESTS_HEADING, numbered(bundle.lines("test-results.json"), failing)]
    return "\n\n".join(parts) + "\n"


# --- The call ------------------------------------------------------------------------------------------------------


def request_for(settings: dict, prompt: str, text: str) -> dict:
    return {
        "model": settings["model"],
        "max_tokens": settings["max_tokens_per_turn"],
        "system": [{"type": "text", "text": prompt}],
        "messages": [{"role": "user", "content": [{"type": "text", "text": text}]}],
        "output_config": {"effort": settings["effort"], "format": {"type": "json_schema", "schema": REPORT_SCHEMA}},
    }


def read_report(content: list) -> tuple[Report | None, list[str]]:
    texts = [agent.get(block, "text") for block in content if agent.get(block, "type") == "text"]
    if not texts:
        return None, ["the answer holds no text"]
    try:
        data = json.loads(texts[0])
    except ValueError as error:
        return None, [f"the answer is not JSON: {error.msg}"]
    try:
        return Report.model_validate(data), []
    except ValidationError as error:
        return None, ["the answer does not match the report schema: "
                      + ".".join(str(step) for step in issue["loc"]) + ": " + issue["msg"] for issue in error.errors()]


def investigate(bundle: Bundle, output, settings: dict, prompt: str, client, secrets=()) -> dict:
    """Send the one request and write the outputs into `output`. Returns the run record.

    Refused, before anything is sent, when the evidence may not go to a model (an invalid investigation).
    """
    problems = bundle_tools.evidence_problems(bundle)
    if problems:
        raise Refused("the evidence may not go to a model: " + "; ".join(problems))
    output = Path(output)
    prices = spending.price_table(settings)["prices"]
    text = context(bundle)
    request = request_for(settings, prompt, text)
    request_text = json.dumps(request, indent=2, ensure_ascii=False) + "\n"
    status = reason = report = response = None
    requests, attempts = {"sent": 0, "answered": 0}, []
    usage = dict.fromkeys(("input", "output", "cache_write", "cache_read"), 0)
    cost = Decimal(0)
    requests["sent"] += 1
    try:
        response = client.messages.create(**request)
    except spending.NotSent as refused:  # refused by the gate before sending: nothing happened
        requests["sent"] -= 1
        status = "budget_exhausted" if isinstance(refused, spending.OverRunLimit) else "invalid"
        reason = str(refused)
    except Exception as error:  # an API or network failure, after the request may have been sent
        status, reason = "api_error", f"{type(error).__name__}: {error}"
    if response is not None:
        requests["answered"] += 1
        try:
            tokens = spending.counts(agent.get(response, "usage"))
            usage.update(tokens)
            cost = spending.estimated_cost(tokens, prices)
        except ValueError as error:
            status, reason = "api_error", f"the usage could not be read ({error})"
        stop_reason = agent.get(response, "stop_reason")
        content = list(agent.get(response, "content") or [])
        if status is not None:
            pass
        elif stop_reason == "refusal":
            status = "refused"
            reason = (f"the model declined the request "
                      f"({agent.get(agent.get(response, 'stop_details'), 'category')})")
        elif stop_reason == "max_tokens":
            status, reason = "turn_too_long", f"the answer reached the limit of {settings['max_tokens_per_turn']} tokens"
        elif stop_reason != "end_turn":
            status, reason = "api_error", f"unexpected stop reason {stop_reason!r}"
        else:
            report, problems = read_report(content)
            attempts.append({"attempt": 1, "accepted": report is not None, "problems": problems})
            status = "report_accepted" if report is not None else "report_rejected"
            reason = None if report is not None else "; ".join(problems)

    texts = {"context.md": text, "request.json": request_text}
    if response is not None:
        texts["response.json"] = json.dumps({
            "model": agent.get(response, "model"), "stop_reason": agent.get(response, "stop_reason"),
            "content": [agent.block_record(b) for b in agent.get(response, "content") or []],
            "usage": usage, "cost_usd": agent.dollars(cost),
            "predicted": {k: v for k, v in (getattr(client, "last_request", None) or {}).items()
                          if k in ("input_bound_tokens", "max_tokens", "predicted_max_usd")},
        }, indent=2, ensure_ascii=False, sort_keys=True) + "\n"
    if report is not None:
        texts["report.json"] = json.dumps(report.model_dump(mode="json"), indent=2, ensure_ascii=False) + "\n"
        texts["report.md"] = agent.render_report(report, byline=BYLINE)
    record = {
        "type": "oneshot_run", "method": METHOD, "status": status, "reason": reason,
        "model": settings["model"], "served_by": agent.get(response, "model") if response is not None else None,
        "effort": settings["effort"], "api_requests": requests, "turns": requests["sent"], "bundle": bundle.root.name,
        "prompt_sha256": sha256(prompt.encode("utf-8")), "schema_sha256": schema_sha256(),
        "context_sha256": sha256(text.encode("utf-8")), "request_sha256": sha256(request_text.encode("utf-8")),
        "context_files": context_files(bundle), "usage": usage, "cost_usd": agent.dollars(cost),
        "cost_note": ("Estimated from the API's token counts and the prices in the settings. The bill can differ: "
                      "only the Console shows what was charged."),
        "report_attempts": attempts, "settings": settings,
    }
    return write(output, record, texts, bundle, secrets)


def context_files(bundle: Bundle) -> list[str]:
    """The bundle files the context is built from: those the briefing reads, then those given with numbered lines."""
    briefing_sources = [n for n in BRIEFING_SOURCES if bundle.has(n)]
    return briefing_sources + [n for n in bundle.files if n.startswith("after/docs/")] + changed_source(bundle)


def write(output: Path, record: dict, texts: dict, bundle: Bundle, secrets) -> dict:
    """Write the outputs, run.json last. A secret anywhere but the record makes the run invalid, and only the record
    is written. No output names the bundle's folder or the home folder."""
    secrets = [secret for secret in secrets if secret]
    leaking = sorted(name for name, text in texts.items() if any(secret in text for secret in secrets))
    if leaking:
        record.update(status="invalid", reason="a secret was found in " + ", ".join(leaking)
                      + "; those files were not written")
        texts = {}
    for secret in secrets:
        if record["reason"]:
            record["reason"] = record["reason"].replace(secret, agent.SECRET_REMOVED)
    record["withheld"] = leaking
    replaced = 0
    for name in list(texts):
        texts[name], count = agent.scrub_paths(texts[name], bundle)
        replaced += count
    record["paths_replaced"] = replaced
    record["outputs"] = sorted([*texts, "run.json"])
    run = json.dumps(record, indent=2, ensure_ascii=False, sort_keys=True) + "\n"
    for secret in secrets:
        run = run.replace(secret, agent.SECRET_REMOVED)
    texts["run.json"] = agent.scrub_paths(run, bundle)[0]
    output.mkdir(parents=True, exist_ok=True)
    for name, text in texts.items():
        agent.write_atomically(output / name, text)
    return record


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Print the one-shot baseline's context. Paid runs go through "
                                                 "scripts/run_eval.py --methods oneshot.")
    parser.add_argument("--bundle", type=Path, required=True, help="a bundle prepared by scripts/prepare_case.py")
    parser.add_argument("--show-context", action="store_true", help="print the message the model would get")
    args = parser.parse_args(argv)
    if not args.show_context:
        print("This command sends nothing. Paid runs of the one-shot baseline go through scripts/run_eval.py "
              "(--methods oneshot), behind the spending gate. Use --show-context to print what the model would get.")
        return 2
    try:
        print(context(Bundle(args.bundle)), end="")
    except BundleError as error:
        print(json.dumps({"type": "failed", "reason": str(error)}))
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
