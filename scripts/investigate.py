"""Run the agent on one prepared case bundle.

    python scripts/investigate.py --bundle work/case-002 --output work/runs/case-002-run1

The agent is a loop between our code and the Claude API. Our code sends the
conversation, the model replies, and when it asks for a tool our code runs it
(scripts/bundle_tools.py) and sends the result back. The model ends the run by
handing in a report, which our code checks (scripts/report_rules.py) and either
accepts or refuses with its problems listed.

The model decides what to look at and what it means. This code decides what it
can look at, how much, for how long, and whether its report is acceptable.

Outputs, in the output folder:
    report.json, report.md   the accepted report (absent if none was accepted)
    trace.jsonl, trace.md    the briefing, every model message, tool call and
                             result, and the tokens and cost of each turn
    run.json                 the status, limits, usage, cost and what was examined

The model's thinking is neither requested in readable form nor stored.

Every request goes through scripts/spending.py, which refuses the run while paid
execution is off, writes the run's reservation to the spending ledger before the
first request, refuses any request that could take the run past its cap, and
settles the run in the ledger at the end. This file never reads the key.

Exit codes: 0 a report was accepted; 1 the run ended without one (run.json
says why), or its settlement could not be written; 2 the inputs were refused,
or the spending ledger refused the run, and nothing was sent to the API.
"""

import argparse
import hashlib
import json
import os
import re
import sys
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

import bundle_tools
import spending
from bundle_tools import Bundle, BundleError, ToolError
from report_rules import check_report

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_SETTINGS = ROOT / "agent" / "settings.json"
DEFAULT_PROMPT = ROOT / "agent" / "prompt.md"
SECRET_REMOVED = "[secret removed]"

SETTINGS_KEYS = {
    "model", "effort", "max_tokens_per_turn", "max_turns", "max_tool_calls_per_turn",
    "max_conversation_tokens", "max_cost_usd", "warn_at_fraction", "max_report_attempts",
    "request_timeout_seconds", "prices_usd_per_million_tokens",
}
PRICE_KEYS = {"input", "output", "cache_write", "cache_read"}

REMINDER = ("No report was submitted. The run ends only when you call submit_report. "
            "Call submit_report now with what you have found, and list what you did not examine.")
NOTICE = ("[Notice from the harness] This run is close to one of its limits ({which}). "
          "Finish now: call submit_report now with what you have, and list what you did not examine.")


class Refused(Exception):
    """The inputs cannot be used. Nothing is sent to the API."""


def get(item, name, default=None):
    """Read a field from an SDK object or from a plain dict (the tests' stand-in uses dicts)."""
    if isinstance(item, dict):
        return item.get(name, default)
    return getattr(item, name, default)


def load_settings(path) -> dict:
    settings = json.loads(Path(path).read_text(encoding="utf-8"))
    missing = SETTINGS_KEYS - settings.keys()
    if missing:
        raise ValueError(f"the settings file is missing {', '.join(sorted(missing))}")
    if PRICE_KEYS - settings["prices_usd_per_million_tokens"].keys():
        raise ValueError("the settings file needs prices for input, output, cache_write and cache_read")
    return settings


def count(value) -> int:
    return int(value or 0)


MICRO = Decimal("0.000001")


def dollars(value: Decimal) -> float:
    """An exact estimate, rounded to a millionth of a dollar for the records."""
    return float(value.quantize(MICRO))


def block_record(block) -> dict:
    """What the trace keeps of one content block. Thinking is recorded by type only."""
    kind = get(block, "type")
    if kind == "text":
        return {"type": "text", "text": get(block, "text")}
    if kind == "tool_use":
        return {"type": "tool_use", "id": get(block, "id"), "name": get(block, "name"), "input": get(block, "input")}
    return {"type": kind}


class Examined:
    """What the model looked at, taken from the tool calls our code ran, not from the model's words."""

    def __init__(self):
        self.files_read = {}
        self.searches = []
        self.groups = []
        self.observations = []

    def note(self, name: str, arguments: dict, result: str):
        first = result.split("\n", 1)[0]
        if name == "read_file":
            match = re.search(r", lines (\d+)-(\d+) of \d+$", first)
            path = first.split(", lines ")[0]
            if match:
                self.files_read.setdefault(path, []).append([int(match[1]), int(match[2])])
        elif name == "search_files":
            match = re.match(r"(\d+)(?: of (\d+))? match", first)
            self.searches.append({"query": arguments.get("query"), "path": arguments.get("path", ""),
                                  "matches": int(match[2] or match[1]) if match else None})
        elif name == "get_behavior_group" and arguments.get("group") not in self.groups:
            self.groups.append(arguments.get("group"))
        elif name == "get_observation" and arguments.get("request_id") not in self.observations:
            self.observations.append(arguments.get("request_id"))

    def record(self, bundle: Bundle) -> dict:
        docs = [name for name in bundle.files if name.startswith("after/docs/")]
        return {"files_read": self.files_read, "searches": self.searches, "groups": self.groups,
                "observations": self.observations,
                "docs_never_opened": [name for name in docs if name not in self.files_read]}


def investigate(bundle: Bundle, output, settings: dict, prompt: str, client, secrets=()) -> dict:
    """Run the loop on `bundle` and write the outputs into `output`. Returns the run record.

    Refused, before anything is sent, when the evidence may not go to a model (an invalid investigation).
    """
    problems = bundle_tools.evidence_problems(bundle)
    if problems:
        raise Refused("the evidence may not go to a model: " + "; ".join(problems))
    output = Path(output)
    prices = spending.price_table(settings)["prices"]
    cap = spending.decimal(settings["max_cost_usd"])
    comparison = bundle.comparison()
    briefing = bundle_tools.briefing(bundle)
    trace = [{"event": "briefing", "text": briefing}]
    messages = [{"role": "user", "content": [{"type": "text", "text": briefing}]}]
    base = {
        "model": settings["model"],
        "max_tokens": settings["max_tokens_per_turn"],
        "system": [{"type": "text", "text": prompt, "cache_control": {"type": "ephemeral"}}],
        "tools": bundle_tools.TOOLS,
        "output_config": {"effort": settings["effort"]},
        "cache_control": {"type": "ephemeral"},
    }

    usage = dict.fromkeys(("input", "output", "cache_write", "cache_read"), 0)
    cost, turns, reminders, warned = Decimal(0), 0, 0, False
    status = reason = limit = report = served_by = None
    attempts, tool_calls, served_models = [], {}, []
    # Sent but not answered means the request may have been charged with no usage to show for it.
    requests = {"sent": 0, "answered": 0}
    examined = Examined()

    def stop(new_status, why, which=None):
        nonlocal status, reason, limit
        status, reason, limit = new_status, why, which

    while status is None:
        if turns >= settings["max_turns"]:
            stop("budget_exhausted", f"the run reached its limit of {settings['max_turns']} turns", "turns")
            break
        turns += 1
        requests["sent"] += 1
        try:
            response = client.messages.create(**base, messages=messages)
        except spending.NotSent as refused:  # refused before sending: this turn never happened
            turns -= 1
            requests["sent"] -= 1
            if isinstance(refused, spending.OverRunLimit):
                stop("budget_exhausted", str(refused), "cost")
            else:
                stop("invalid", str(refused))
            break
        except Exception as error:  # every API or network failure ends the run the same way
            stop("api_error", f"{type(error).__name__}: {error}")
            break
        requests["answered"] += 1
        predicted = getattr(client, "last_request", None)  # the spending gate's prediction for this request
        content = list(get(response, "content") or [])
        stop_reason = get(response, "stop_reason")
        model = get(response, "model")
        served_by = model or served_by
        if model and model not in served_models:
            served_models.append(model)
        reported = get(response, "usage")
        this_turn = {"input": count(get(reported, "input_tokens")), "output": count(get(reported, "output_tokens")),
                     "cache_write": count(get(reported, "cache_creation_input_tokens")),
                     "cache_read": count(get(reported, "cache_read_input_tokens"))}
        for kind in usage:
            usage[kind] += this_turn[kind]
        spent = spending.estimated_cost(this_turn, prices)
        cost += spent
        event = {"event": "response", "turn": turns, "model": model, "stop_reason": stop_reason,
                 "content": [block_record(block) for block in content],
                 "usage": this_turn, "cost_usd": dollars(spent), "total_cost_usd": dollars(cost)}
        if isinstance(predicted, dict):
            event["predicted"] = {key: predicted[key] for key in ("input_bound_tokens", "max_tokens", "predicted_max_usd")
                                  if key in predicted}
        trace.append(event)
        messages.append({"role": "assistant", "content": content})

        if stop_reason == "refusal":
            stop("refused", f"the model declined the request ({get(get(response, 'stop_details'), 'category')})")
            break
        if stop_reason == "max_tokens":
            stop("turn_too_long", f"a turn reached the limit of {settings['max_tokens_per_turn']} output tokens; "
                 "its tool calls were not run")
            break
        if stop_reason not in ("tool_use", "end_turn"):
            stop("api_error", f"unexpected stop reason {stop_reason!r}")
            break

        calls = [block for block in content if get(block, "type") == "tool_use"]
        if not calls:
            if reminders:
                stop("no_report", "the model stopped twice without submitting a report")
                break
            reminders += 1
            reply = [{"type": "text", "text": REMINDER}]
            trace.append({"event": "notice", "turn": turns, "text": REMINDER})
        else:
            reply = []
            too_many = len(calls) > settings["max_tool_calls_per_turn"]
            for call in calls:
                if status is not None:  # the run has ended: nothing after the last report is run or checked
                    break
                name, arguments, call_id = get(call, "name"), get(call, "input"), get(call, "id")
                tool_calls[name] = tool_calls.get(name, 0) + 1
                if too_many:
                    text, is_error = (f"Refused: more than {settings['max_tool_calls_per_turn']} tool calls in one "
                                      "turn, so none of them were run. Make fewer calls a turn."), True
                elif name == "submit_report" and len(attempts) >= settings["max_report_attempts"]:
                    # Unreachable while the run ends at the last refusal; kept so the limit holds if that changes.
                    stop("report_rejected", f"{len(attempts)} reports were refused")
                    break
                elif name == "submit_report":
                    accepted, problems = check_report(arguments, bundle, comparison)
                    attempts.append({"attempt": len(attempts) + 1, "accepted": accepted is not None,
                                     "problems": problems})
                    trace.append({"event": "report_check", "turn": turns, "attempt": len(attempts),
                                  "accepted": accepted is not None, "problems": problems})
                    if accepted is not None:
                        report = accepted
                        stop("report_accepted", None)
                        trace.append({"event": "tool", "turn": turns, "id": call_id, "name": name,
                                      "input": arguments, "result": "Accepted.", "is_error": False})
                        break
                    left = settings["max_report_attempts"] - len(attempts)
                    text = ("The report was refused. Problems:\n- " + "\n- ".join(problems)
                            + f"\nAttempts left: {left}.")
                    is_error = True
                    if left <= 0:
                        stop("report_rejected", f"{len(attempts)} reports were refused")
                else:
                    try:
                        text, is_error = bundle_tools.run_tool(bundle, name, arguments), False
                        examined.note(name, arguments, text)
                    except ToolError as error:
                        text, is_error = f"Refused: {error}", True
                    except Exception as error:  # a fault in our tool code must not end the run silently
                        text, is_error = f"The tool failed with {type(error).__name__}.", True
                reply.append({"type": "tool_result", "tool_use_id": call_id, "content": text, "is_error": is_error})
                trace.append({"event": "tool", "turn": turns, "id": call_id, "name": name, "input": arguments,
                              "result": text, "is_error": is_error})
            if status is not None:
                break

        size = sum(this_turn.values())
        if cost >= cap:
            stop("budget_exhausted", f"the estimated cost reached the limit of ${settings['max_cost_usd']:.2f}", "cost")
            break
        if size >= settings["max_conversation_tokens"]:
            stop("budget_exhausted", f"the conversation reached the limit of {settings['max_conversation_tokens']:,} "
                 "tokens", "conversation_tokens")
            break
        fraction = settings["warn_at_fraction"]
        close = [which for which, used, most in [("turns", turns, settings["max_turns"]),
                                                 ("cost", float(cost), settings["max_cost_usd"]),
                                                 ("conversation size", size, settings["max_conversation_tokens"])]
                 if used >= fraction * most]
        if close and not warned:
            warned = True
            notice = NOTICE.format(which=", ".join(close))
            reply.append({"type": "text", "text": notice})
            trace.append({"event": "notice", "turn": turns, "text": notice})
        messages.append({"role": "user", "content": reply})

    trace.append({"event": "end", "status": status, "reason": reason})
    record = {
        "type": "agent_run",
        "status": status,
        "reason": reason,
        "limit_reached": limit,
        "model": settings["model"],
        "served_by": served_by,
        "served_models": served_models,
        "api_requests": requests,
        "effort": settings["effort"],
        "bundle": bundle.root.name,
        "prompt_sha256": hashlib.sha256(prompt.encode("utf-8")).hexdigest(),
        "briefing_sha256": hashlib.sha256(briefing.encode("utf-8")).hexdigest(),
        "turns": turns,
        "tool_calls": tool_calls,
        "usage": usage,
        "cost_usd": dollars(cost),
        "cost_note": ("Estimated from the API's token counts and the prices in the settings. The bill can differ: "
                      "only the Console shows what was charged."),
        "report_attempts": attempts,
        "examined": examined.record(bundle),
        "settings": settings,
    }
    return write_outputs(output, record, trace, report, bundle, secrets)


# --- Outputs ----------------------------------------------------------------------------


def render_trace(trace: list[dict]) -> str:
    out = ["# Agent trace", ""]
    for event in trace:
        kind = event["event"]
        if kind == "briefing":
            out += ["## Briefing sent to the model", "", event["text"]]
        elif kind == "response":
            u = event["usage"]
            out += [f"## Turn {event['turn']}: the model ({event['stop_reason']}; {u['input'] + u['cache_write'] + u['cache_read']:,} "
                    f"tokens in, {u['output']:,} out; ${event['cost_usd']:.4f}, ${event['total_cost_usd']:.4f} so far)", ""]
            for block in event["content"]:
                if block["type"] == "text" and block.get("text"):
                    out += [block["text"], ""]
                elif block["type"] == "tool_use":
                    out += [f"Calls `{block['name']}` with `{json.dumps(block['input'], ensure_ascii=False)[:2000]}`", ""]
                elif block["type"] in ("thinking", "redacted_thinking"):
                    out += ["_(the model's reasoning is not recorded)_", ""]
        elif kind == "tool":
            label = " (refused)" if event["is_error"] else ""
            out += [f"### Result of {event['name']}{label}", "", "````text", str(event["result"]), "````", ""]
        elif kind == "report_check":
            verdict = "accepted" if event["accepted"] else "refused"
            out += [f"### Report check, attempt {event['attempt']}: {verdict}", ""]
            out += [f"- {problem}" for problem in event["problems"]] + [""]
        elif kind == "notice":
            out += ["### Message from the harness", "", event["text"], ""]
        elif kind == "end":
            out += [f"## End: {event['status']}", "", str(event["reason"] or ""), ""]
    return "\n".join(out) + "\n"


def render_citation(citation) -> str:
    return f"`{citation.path}` lines {citation.start_line}-{citation.end_line}: \"{citation.quote}\""


AGENT_BYLINE = ("Written by an agent and checked by code: every quote exists where it is cited. "
                "Whether the evidence proves each claim has not been judged by a human.")


def render_report(report, byline: str = AGENT_BYLINE) -> str:
    out = ["# Documentation investigation report", "", byline, "",
           f"**Classification:** `{report.classification}`", "", report.summary, ""]
    if report.question:
        out += [f"**Question for a human:** {report.question}", ""]
    out += ["## Why this classification", ""] + [f"- {render_citation(c)}" for c in report.classification_evidence] + [""]
    for number, finding in enumerate(report.findings, 1):
        out += [f"## Finding {number} ({finding.certainty})", "", finding.claim, "", "Docs locations:"]
        out += [f"- {render_citation(c)}" for c in finding.locations]
        out += ["", "Evidence:"] + [f"- {render_citation(c)}" for c in finding.evidence] + [""]
        if finding.unverified:
            out += [f"**Not verified:** {finding.unverified}", ""]
        if finding.fix:
            out += [f"**Proposed fix:** {finding.fix}", ""]
    if report.undocumented:
        out += ["## Not documented anywhere", ""] + [f"- {item}" for item in report.undocumented] + [""]
    out += ["## Not examined", ""] + [f"- {item}" for item in report.not_examined]
    return "\n".join(out) + "\n"


def scrub_paths(text: str, bundle: Bundle) -> tuple[str, int]:
    """Replace the machine's own paths, which say whose computer this ran on."""
    replaced = 0
    for path, placeholder in [(str(bundle.root), "<bundle>"), (str(Path.home()), "<home>")]:
        for spelling in {path, path.replace("\\", "/"), path.replace("\\", "\\\\")}:
            replaced += text.count(spelling)
            text = text.replace(spelling, placeholder)
    return text, replaced


def write_outputs(output: Path, record: dict, trace: list, report, bundle: Bundle, secrets) -> dict:
    secrets = [secret for secret in secrets if secret]
    for secret in secrets:  # our own error messages may quote one: those are cleaned, not refused
        if record["reason"]:
            record["reason"] = record["reason"].replace(secret, SECRET_REMOVED)
        for event in trace:
            if event["event"] == "end" and event["reason"]:
                event["reason"] = event["reason"].replace(secret, SECRET_REMOVED)
    texts = {
        "trace.jsonl": "".join(json.dumps(event, ensure_ascii=False, sort_keys=True) + "\n" for event in trace),
        "trace.md": render_trace(trace),
    }
    if report is not None:
        texts["report.json"] = json.dumps(report.model_dump(mode="json"), indent=2, ensure_ascii=False) + "\n"
        texts["report.md"] = render_report(report)
    leaking = sorted(name for name, text in texts.items() if any(secret in text for secret in secrets))
    if leaking:
        # A secret in what the model wrote or was shown: keep nothing but the record.
        record.update(status="invalid", reason="a secret was found in " + ", ".join(leaking)
                      + "; those files were not written", limit_reached=None)
        texts = {}
    record["withheld"] = leaking
    replaced = 0
    for name in list(texts):
        texts[name], count_here = scrub_paths(texts[name], bundle)
        replaced += count_here
    record["paths_replaced"] = replaced
    record["outputs"] = sorted([*texts, "run.json"])
    run = json.dumps(record, indent=2, ensure_ascii=False, sort_keys=True) + "\n"
    for secret in secrets:
        run = run.replace(secret, SECRET_REMOVED)
    texts["run.json"] = scrub_paths(run, bundle)[0]
    output.mkdir(parents=True, exist_ok=True)
    for name, text in texts.items():  # run.json last: a reader that finds it finds the rest whole
        write_atomically(output / name, text)
    return record


def write_atomically(path: Path, text: str) -> None:
    """Write `text` to a temporary file beside `path`, then put it in place: a reader sees all of it or none."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.writing")
    try:
        temporary.write_text(text, encoding="utf-8", newline="\n")
        os.replace(temporary, path)
    finally:
        if temporary.exists():
            temporary.unlink()


# --- Command line --------------------------------------------------------------------------


def check_output(output: Path, bundle: Bundle) -> Path:
    resolved = output.resolve()
    if resolved == bundle.root or resolved.is_relative_to(bundle.root):
        raise Refused("the output folder is inside the bundle")
    if resolved.exists() and (not resolved.is_dir() or any(resolved.iterdir())):
        raise Refused("the output folder already exists and is not empty")
    return resolved


def run_key(output: Path) -> str:
    """The run's key in the spending ledger: the output folder's name and the time, so it is never reused."""
    name = re.sub(r"[^A-Za-z0-9._-]", "-", output.name)[:80] or "run"
    return f"investigate/{name}/{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ')}"


def failed(stage: str, reason: str) -> None:
    print(json.dumps({"type": "failed", "stage": stage, "reason": reason}))


def main(argv=None, root=ROOT, client=None) -> int:
    """`root` holds the spending ledger and the key. `client` replaces the API client, in tests only."""
    parser = argparse.ArgumentParser(description="Run the agent on one prepared case bundle.")
    parser.add_argument("--bundle", required=True, help="a bundle prepared by scripts/prepare_case.py")
    parser.add_argument("--output", required=True, help="a new or empty folder outside the bundle")
    parser.add_argument("--settings", default=str(DEFAULT_SETTINGS))
    parser.add_argument("--prompt", default=str(DEFAULT_PROMPT))
    parser.add_argument("--show-briefing", action="store_true",
                        help="print the model's first message and stop, without calling the API")
    args = parser.parse_args(argv)
    try:
        bundle = Bundle(args.bundle)
        problems = bundle_tools.evidence_problems(bundle)
        if problems:
            raise Refused("the evidence may not go to a model: " + "; ".join(problems))
        settings = load_settings(args.settings)
        prompt = Path(args.prompt).read_text(encoding="utf-8")
        if args.show_briefing:
            sys.stdout.write(bundle_tools.briefing(bundle))
            return 0
        spending.gate()  # before the key, the lock or the output folder is touched
        output = check_output(Path(args.output), bundle)
    except (Refused, spending.Refused, BundleError, ToolError, OSError, ValueError) as error:
        known = (Refused, spending.Refused, BundleError, ToolError)
        failed("checking_inputs", str(error) if isinstance(error, known) else type(error).__name__)
        return 2
    try:
        with spending.paid_run(root, run=run_key(output), split="demo", purpose="scripts/investigate.py",
                               settings=settings, client=client) as session:
            record = investigate(bundle, output, settings, prompt, session, secrets=session.secrets)
    except spending.Refused as error:  # raised before the run could send anything
        failed("checking_inputs", str(error))
        return 2
    except spending.SettleFailed as error:
        failed("settling", str(error))
        return 1
    print(json.dumps({"type": "agent_run", "status": record["status"], "reason": record["reason"],
                      "turns": record["turns"], "cost_usd": record["cost_usd"], "output": output.name}))
    return 0 if record["status"] == "report_accepted" else 1


if __name__ == "__main__":
    sys.exit(main())
