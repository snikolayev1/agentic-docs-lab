"""Compare what two versions of an API did, and what their OpenAPI documents say.

    python scripts/compare_runs.py --investigation work/case-002/observe --output work/case-002/comparison.json

The input is an investigation folder written by supervise_runs.py. The output
is one file, comparison.json, which belongs in the case bundle next to the
investigation. The design is in design/comparer.md.

The comparer answers one question: what is different between before and
after? It keeps three statements apart:

    behavior        differences_found, no_differences_found or not_compared
    specification   the same, and for each version how its committed OpenAPI
                    document compares with the one it generates
    scope           what was tested, and what was not examined

It never says that nothing changed, and it never judges a difference. Whether
a difference was intended, is a bug or needs a docs change is the agent's
question. Missing, malformed or inconsistent evidence is refused: it is never
read as the absence of a difference.

It reads only the investigation folder. It runs no version code, sends no
requests, calls no model and holds no credentials. Everything it reads was
redacted by the runner and scanned by the supervisor.

Exit codes: 0 everything was compared, 1 the comparison was written but
something was not compared, 2 the evidence was refused and nothing was written.
"""

import argparse
import json
import sys
from collections import Counter
from pathlib import Path

FORMAT = 1
VERSIONS = ["before", "after"]
STATUSES = {"invalid", "incomplete", "incomparable", "inconsistent", "complete"}
OUTCOMES = {"response", "application_exception"}
HTTP_METHODS = {"get", "head", "options", "post", "put", "patch", "delete", "trace"}
# The maps inside `components` whose entries are compared one by one.
COMPONENT_MAPS = {
    "schemas", "responses", "parameters", "examples", "requestBodies", "headers",
    "securitySchemes", "links", "callbacks", "pathItems",
}
# Where a difference inside an operation is sorted. Any other key: "endpoints".
OPERATION_CATEGORIES = {
    "parameters": "parameters", "requestBody": "request_body", "responses": "responses",
    "security": "security", "servers": "servers",
}
SCHEMA_REF = "#/components/schemas/"
REQUEST_FIELDS = ["method", "path", "query", "identity", "body"]
EXAMPLES = 3

AUTHORIZATION = (
    "Authorization coverage is limited to these identities. "
    "A role that is not listed here is not tested."
)
SPECIFICATION_NOTE = (
    "Every difference between two documents is listed exactly once. The categories only sort "
    "them by where they are. Which roles may call an endpoint is usually not part of an OpenAPI "
    "document, so a change to it may appear only in behavior."
)
COMPARER_LIMITS = [
    "Behavior was compared only for the requests in the plan, sent as the configured identities, "
    "in planned order. The other two orders count only through the supervisor's order check.",
    "Requests ran in process through a test client, without a server, so no server URL was used. "
    "A change to servers can only appear in the specification comparison.",
    "State was reset and captured only in the collections listed under behavior.tested.state_scope.",
    "Differences are found and grouped, not interpreted. Whether a difference is intended, "
    "a regression or documented is not judged here.",
    "The PR description, the diff, the source code, the tests and the documentation were not read.",
    "Each group shows its first three requests as examples. Every request in a group is listed "
    "with its line in each run file.",
]
NOT_COMPARED = {
    "invalid": "not compared: the investigation is invalid, because the tooling's own checks "
               "failed. Nothing from it is compared",
    "incomplete": "not compared: the investigation is incomplete, because a required process did "
                  "not finish. The outcomes are listed under investigation.processes",
    "incomparable": "not compared: before and after started from different states, so no "
                    "requests were sent",
    "inconsistent": "not compared: the three orders gave different results within a version, so a "
                    "difference between before and after could come from the order and not from the change",
}
NO_REQUESTS = "not compared: the plan holds no requests, so no behavior was observed"

# A key that one side does not have. Different from a key whose value is null.
ABSENT = object()


class Refused(Exception):
    """The evidence is missing, damaged or inconsistent. Nothing is written."""


def canonical(value) -> str:
    """The same text for the same JSON value. Unlike ==, it tells 1 and true apart."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def mapping(value) -> dict:
    return value if isinstance(value, dict) else {}


# Reading the investigation. Every check refuses: a gap in the evidence must
# never look like the absence of a difference.


def read_json(folder: Path, name: str):
    path = folder / name
    if not path.is_file():
        raise Refused(f"{name} is missing")
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError):
        raise Refused(f"{name} is not valid JSON") from None


def check_output(output: Path, folder: Path) -> None:
    if output.exists():
        raise Refused("the output file already exists. A comparison never replaces another")
    if output.resolve().is_relative_to(folder.resolve()):
        raise Refused("the output must not be inside the investigation folder, which the supervisor scanned")
    if not output.parent.is_dir():
        raise Refused("the folder for the output file does not exist")


def check_investigation(record) -> dict:
    if not isinstance(record, dict) or record.get("type") != "investigation":
        raise Refused("investigation.json is not an investigation record")
    if record.get("format") != FORMAT:
        raise Refused(f"investigation.json has format {record.get('format')!r}, and this comparer reads format {FORMAT}")
    if record.get("status") not in STATUSES:
        raise Refused(f"investigation.json has an unknown status: {record.get('status')!r}")
    if not isinstance(record.get("processes"), list) or not all(isinstance(p, dict) for p in record["processes"]):
        raise Refused("investigation.json lists no processes")
    if record["status"] == "complete":
        if any(p.get("outcome") != "finished" for p in record["processes"]):
            raise Refused("investigation.json says complete, but a process did not finish")
        if mapping(record.get("secret_scan")).get("removed"):
            raise Refused("investigation.json says complete, but its secret scan removed a file")
    return record


def process(record: dict, version: str, mode: str, order: str | None = None) -> dict | None:
    for entry in record["processes"]:
        if (entry.get("version"), entry.get("mode"), entry.get("order")) == (version, mode, order):
            return entry
    return None


def read_description(folder: Path, record: dict, version: str) -> tuple[dict | None, str | None]:
    """A version's OpenAPI documents, or None and the reason they are not known."""
    entry = process(record, version, "describe")
    outcome = entry.get("outcome") if entry else "no describe process"
    if outcome != "finished":
        return None, f"not compared: {version} was not described ({outcome}), so its OpenAPI documents are not known"
    name = f"{version}/describe.json"
    description = read_json(folder, name)
    if not isinstance(description, dict) or description.get("type") != "description":
        raise Refused(f"{name} is not a description")
    if description.get("label") != version:
        raise Refused(f"{name} has the label {description.get('label')!r}, not {version!r}")
    openapi = description.get("openapi")
    if not isinstance(openapi, dict) or not isinstance(openapi.get("generated"), dict):
        raise Refused(f"{name} holds no generated OpenAPI document")
    if openapi.get("committed") is not None and not isinstance(openapi["committed"], dict):
        raise Refused(f"{name} holds a committed OpenAPI document that is not an object")
    return openapi, None


def read_plan(folder: Path, record: dict) -> dict:
    plan = read_json(folder, "plan.json")
    requests = mapping(plan).get("requests")
    if not isinstance(requests, list) or not all(
        isinstance(r, dict) and all(isinstance(r.get(k), str) for k in ["id", "endpoint", "identity"])
        for r in requests
    ):
        raise Refused("plan.json holds no list of requests with IDs, endpoints and identities")
    if not isinstance(plan.get("identities"), list) or not isinstance(plan.get("coverage"), list):
        raise Refused("plan.json has no identities or no coverage")
    twice = [rid for rid, n in Counter(r["id"] for r in requests).items() if n > 1]
    if twice:
        raise Refused(f"plan.json lists the request '{twice[0]}' more than once")
    expected = mapping(record.get("plan")).get("requests")
    if expected != len(requests):
        raise Refused(f"plan.json holds {len(requests)} requests, and investigation.json says {expected}")
    return plan


def read_run(folder: Path, version: str, plan: dict) -> tuple[dict, dict]:
    """The run_started record, and each observation by request ID with its line number."""
    name = f"{version}/run-planned.jsonl"
    path = folder / name
    if not path.is_file():
        raise Refused(f"{name} is missing")
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError):
        raise Refused(f"{name} cannot be read as text") from None
    records = []
    for number, line in enumerate(lines, 1):
        try:
            record = json.loads(line)
        except ValueError:
            raise Refused(f"{name} line {number} is not valid JSON") from None
        if not isinstance(record, dict):
            raise Refused(f"{name} line {number} is not a record")
        records.append(record)

    if not records or records[0].get("type") != "run_started":
        raise Refused(f"{name} does not start with run_started")
    started = records[0]
    if started.get("label") != version:
        raise Refused(f"{name} has the label {started.get('label')!r}, not {version!r}")
    if started.get("order") != "planned":
        raise Refused(f"{name} was run in the order {started.get('order')!r}, not planned")
    failed = [n for n, r in enumerate(records, 1) if r.get("type") == "failed"]
    if failed:
        raise Refused(f"{name} holds a failed record on line {failed[0]}")
    if records[-1].get("type") != "run_finished":
        raise Refused(f"{name} does not end with run_finished, so the run did not finish")

    known = {r["id"] for r in plan["requests"]}
    observed = {}
    for number, record in enumerate(records[1:-1], 2):
        kind = record.get("type")
        if kind == "request_started":
            continue
        if kind != "observation":
            raise Refused(f"{name} line {number} has the unexpected type {kind!r}")
        request_id = record.get("id")
        if request_id not in known:
            raise Refused(f"{name} line {number} observes a request that is not in the plan")
        if request_id in observed:
            raise Refused(f"{name} observes the request '{request_id}' more than once")
        if record.get("outcome") not in OUTCOMES or not isinstance(record.get("state_changes"), list):
            raise Refused(f"{name} line {number} is a malformed observation")
        observed[request_id] = (number, record)
    missing = [r["id"] for r in plan["requests"] if r["id"] not in observed]
    if missing:
        raise Refused(f"{name} is missing {len(missing)} planned requests, the first '{missing[0]}'")
    if records[-1].get("observations") != len(known):
        raise Refused(f"{name} ends with run_finished for {records[-1].get('observations')!r} observations, and the plan holds {len(known)}")
    return started, observed


def check_starting_points(record: dict, runs: dict) -> None:
    """Both runs used the investigation's dataset and started from the same state."""
    dataset = mapping(record.get("dataset")).get("sha256")
    starting = mapping(record.get("starting_state"))
    for version, (started, _) in runs.items():
        if started.get("dataset_sha256") != dataset:
            raise Refused(f"{version}/run-planned.jsonl used another dataset than the investigation records")
    if runs["before"][0].get("starting_state_sha256") != runs["after"][0].get("starting_state_sha256"):
        raise Refused("before and after started from different starting states, so their observations cannot be compared")
    for version, (started, _) in runs.items():
        if started.get("starting_state_sha256") != starting.get(version):
            raise Refused(f"{version}/run-planned.jsonl started from another starting state than its description")


# Behavior.


def parts(observation: dict) -> dict:
    return {key: value for key, value in observation.items() if key not in ("type", "id")}


def value_of(observation: dict, part: str) -> str | None:
    return canonical(observation[part]) if part in observation else None


def state_effect(changes: list) -> list[str]:
    """The kinds of state change, without IDs or values: "findings modified: status"."""
    effects = set()
    for change in changes:
        effect = f"{change.get('collection')} {change.get('change')}"
        if change.get("change") == "modified" and isinstance(change.get("fields"), dict):
            effect += ": " + ", ".join(sorted(change["fields"]))
        effects.add(effect)
    return sorted(effects)


def side(observation: dict) -> dict:
    return {
        "outcome": observation["outcome"],
        "status": observation.get("status"),
        "state_effect": state_effect(observation["state_changes"]),
    }


def status_key(observation: dict) -> str:
    if observation["outcome"] == "response":
        return str(observation.get("status"))
    return observation["outcome"]


def compare_behavior(plan: dict, runs: dict, record: dict) -> dict:
    before, after = runs["before"][1], runs["after"][1]
    groups: dict[str, dict] = {}
    cells: dict[tuple, dict] = {}
    same = 0
    for request in plan["requests"]:
        (before_line, b), (after_line, a) = before[request["id"]], after[request["id"]]
        b, a = parts(b), parts(a)
        differs = sorted(part for part in set(b) | set(a) if value_of(b, part) != value_of(a, part))

        cell = cells.setdefault((request["endpoint"], request["identity"]), {
            "requests": 0, "before": Counter(), "after": Counter(), "different": 0,
        })
        cell["requests"] += 1
        cell["before"][status_key(b)] += 1
        cell["after"][status_key(a)] += 1
        if not differs:
            same += 1
            continue
        cell["different"] += 1
        key = canonical([request["endpoint"], request["identity"], side(b), side(a), differs])
        group = groups.setdefault(key, {
            "endpoint": request["endpoint"], "identity": request["identity"],
            "before": side(b), "after": side(a), "differs_in": differs, "members": [],
        })
        group["members"].append((request, before_line, b, after_line, a))

    total = len(plan["requests"])
    return {
        "result": "differences_found" if groups else "no_differences_found",
        "reason": None,
        "runs": {version: f"{version}/run-planned.jsonl" for version in VERSIONS},
        "tested": {
            "order": "planned",
            "requests": total,
            "identities": plan["identities"],
            "authorization": AUTHORIZATION,
            "endpoints": [
                {key: mapping(row).get(key) for key in ["endpoint", "status", "requests", "not_planned"]}
                for row in plan["coverage"]
            ],
            "state_scope": record.get("state_scope"),
        },
        "totals": {"compared": total, "same": same, "different": total - same},
        "access": access_table(plan, cells),
        "groups": [finish_group(groups[key]) for key in sorted(groups)],
    }


def finish_group(group: dict) -> dict:
    members = group.pop("members")
    return group | {
        "count": len(members),
        "distinct_values": {
            part: {
                "before": len({value_of(b, part) for _, _, b, _, _ in members}),
                "after": len({value_of(a, part) for _, _, _, _, a in members}),
            }
            for part in group["differs_in"]
        },
        "requests": [
            {"id": r["id"], "before_line": before_line, "after_line": after_line}
            for r, before_line, _, after_line, _ in members
        ],
        "examples": [
            {"id": r["id"], "request": {key: r.get(key) for key in REQUEST_FIELDS}, "before": b, "after": a}
            for r, _, b, _, a in members[:EXAMPLES]
        ],
    }


def access_table(plan: dict, cells: dict) -> list[dict]:
    """Every endpoint and identity, tested or not, unchanged rows included."""
    endpoints = [mapping(row).get("endpoint") for row in plan["coverage"]]
    endpoints += sorted({endpoint for endpoint, _ in cells} - set(endpoints))
    identities = list(plan["identities"])
    identities += sorted({identity for _, identity in cells} - set(identities))
    rows = []
    for endpoint in endpoints:
        for identity in identities:
            cell = cells.get((endpoint, identity), {"requests": 0, "before": {}, "after": {}, "different": 0})
            rows.append({
                "endpoint": endpoint, "identity": identity, "requests": cell["requests"],
                "before": dict(cell["before"]), "after": dict(cell["after"]), "different": cell["different"],
            })
    return rows


def behavior_not_compared(reason: str) -> dict:
    return {
        "result": "not_compared", "reason": reason, "runs": None, "tested": None,
        "totals": None, "access": [], "groups": [],
    }


# Specification. A structural diff: objects key by key, lists as whole values,
# except parameters, which are matched by where they go and their name.


def expands(location: list[str]) -> bool:
    """A map whose entries are compared one by one even when the map itself is
    added or removed, so that a new path lists each new endpoint."""
    return (
        location in (["paths"], ["components"])
        or (len(location) == 2 and location[0] == "paths" and location[1].startswith("/"))
        or (len(location) == 2 and location[0] == "components" and location[1] in COMPONENT_MAPS)
    )


def label(parameter: dict) -> str:
    return f"{parameter['in']} {parameter['name']}"


def keyed(parameters) -> bool:
    if not isinstance(parameters, list) or not all(
        isinstance(p, dict) and isinstance(p.get("in"), str) and isinstance(p.get("name"), str)
        for p in parameters
    ):
        return False
    labels = [label(p) for p in parameters]
    return len(labels) == len(set(labels))


def walk(old, new, location: list[str], found: list[dict]) -> None:
    if old is not ABSENT and new is not ABSENT and canonical(old) == canonical(new):
        return
    if expands(location):
        old_map = {} if old is ABSENT else old
        new_map = {} if new is ABSENT else new
        if isinstance(old_map, dict) and isinstance(new_map, dict):
            for key in sorted(set(old_map) | set(new_map)):
                walk(old_map.get(key, ABSENT), new_map.get(key, ABSENT), location + [key], found)
            return
    if old is ABSENT:
        found.append({"location": location, "change": "added", "to": new})
    elif new is ABSENT:
        found.append({"location": location, "change": "removed", "from": old})
    elif isinstance(old, dict) and isinstance(new, dict):
        for key in sorted(set(old) | set(new)):
            walk(old.get(key, ABSENT), new.get(key, ABSENT), location + [key], found)
    elif location[-1:] == ["parameters"] and keyed(old) and keyed(new):
        old_map, new_map = {label(p): p for p in old}, {label(p): p for p in new}
        for key in sorted(set(old_map) | set(new_map)):
            walk(old_map.get(key, ABSENT), new_map.get(key, ABSENT), location + [key], found)
        # Inserting one parameter is not a reordering. Moving two past each other is.
        if [label(p) for p in old if label(p) in new_map] != [label(p) for p in new if label(p) in old_map]:
            found.append({
                "location": location, "change": "reordered",
                "from": [label(p) for p in old], "to": [label(p) for p in new],
            })
    else:
        found.append({"location": location, "change": "changed", "from": old, "to": new})


def classify(location: list[str]) -> tuple[str, str | None]:
    """The category of a difference, and the endpoint it is in, if any."""
    head = location[0] if location else None
    if head == "paths" and len(location) >= 2 and location[1].startswith("/"):
        if len(location) == 2:
            return "endpoints", None
        path, key = location[1], location[2]
        if key in HTTP_METHODS:
            endpoint = f"{key.upper()} {path}"
            if len(location) == 3:
                return "endpoints", endpoint
            return OPERATION_CATEGORIES.get(location[3], "endpoints"), endpoint
        if key in ("parameters", "servers"):
            return key, None
        return "other", None
    if head in ("servers", "security", "info"):
        return head, None
    if head == "components" and len(location) >= 2:
        if location[1] == "schemas":
            return "schemas", None
        if location[1] == "securitySchemes":
            return "security", None
    return "other", None


def operations(document: dict):
    for path, item in mapping(document.get("paths")).items():
        if not path.startswith("/") or not isinstance(item, dict):
            continue
        for method, operation in item.items():
            if method in HTTP_METHODS and isinstance(operation, dict):
                yield f"{method.upper()} {path}", path, item, operation


def references(value):
    if isinstance(value, dict):
        for key, item in value.items():
            if key == "$ref" and isinstance(item, str):
                yield item
            else:
                yield from references(item)
    elif isinstance(value, list):
        for item in value:
            yield from references(item)


def schemas_reached(document: dict, item: dict, operation: dict) -> set[str]:
    """The schemas an endpoint refers to, directly or through other schemas."""
    schemas = mapping(mapping(document.get("components")).get("schemas"))

    def names(value):
        return {
            ref[len(SCHEMA_REF):].replace("~1", "/").replace("~0", "~")
            for ref in references(value) if ref.startswith(SCHEMA_REF)
        }

    reached, waiting = set(), names(operation) | names(item.get("parameters"))
    while waiting:
        name = waiting.pop()
        if name not in reached:
            reached.add(name)
            waiting |= names(schemas.get(name))
    return reached


def schemes_used(document: dict, operation: dict) -> set[str]:
    requirements = operation["security"] if "security" in operation else document.get("security")
    return {name for requirement in (requirements if isinstance(requirements, list) else []) for name in mapping(requirement)}


def affects(location: list[str], documents: list[dict]) -> list[str] | None:
    """The endpoints a difference in a shared place reaches, in either document.
    None for a difference that is not in a shared place."""
    at_path = len(location) >= 3 and location[0] == "paths" and location[1].startswith("/")
    if location[:1] == ["security"]:
        def reaches(document, path, item, operation):
            return "security" not in operation
    elif location[:1] == ["servers"]:
        def reaches(document, path, item, operation):
            return "servers" not in item and "servers" not in operation
    elif at_path and location[2] == "servers":
        def reaches(document, path, item, operation):
            return path == location[1] and "servers" not in operation
    elif at_path and location[2] == "parameters":
        def reaches(document, path, item, operation):
            return path == location[1]
    elif len(location) >= 3 and location[:2] == ["components", "schemas"]:
        def reaches(document, path, item, operation):
            return location[2] in schemas_reached(document, item, operation)
    elif len(location) >= 3 and location[:2] == ["components", "securitySchemes"]:
        def reaches(document, path, item, operation):
            return location[2] in schemes_used(document, operation)
    else:
        return None
    return sorted({
        endpoint
        for document in documents
        for endpoint, path, item, operation in operations(document)
        if reaches(document, path, item, operation)
    })


def differences(old: dict, new: dict) -> list[dict]:
    found: list[dict] = []
    walk(old, new, [], found)
    for difference in found:
        difference["category"], difference["endpoint"] = classify(difference["location"])
        reached = affects(difference["location"], [old, new])
        if reached is not None:
            difference["affects"] = reached
    return sorted(found, key=lambda d: (d["location"], d["change"]))


def spec_result(result: str, reason: str | None, labels: tuple[str, str], found: list[dict]) -> dict:
    return {"result": result, "reason": reason, "from": labels[0], "to": labels[1], "differences": found}


def compare_specification(status: str, openapi: dict, reasons: dict) -> dict:
    if status == "invalid":
        reason = NOT_COMPARED["invalid"]
        return {
            "note": SPECIFICATION_NOTE,
            "before_vs_after": spec_result("not_compared", reason, ("before", "after"), []),
            "committed": {v: spec_result("not_compared", reason, ("committed", "generated"), []) for v in VERSIONS},
        }
    if openapi["before"] is None or openapi["after"] is None:
        missing = "; ".join(reasons[v] for v in VERSIONS if openapi[v] is None)
        before_vs_after = spec_result("not_compared", missing, ("before", "after"), [])
    else:
        found = differences(openapi["before"]["generated"], openapi["after"]["generated"])
        before_vs_after = spec_result(
            "differences_found" if found else "no_differences_found", None, ("before", "after"), found,
        )
    committed = {}
    for version in VERSIONS:
        labels = ("committed", "generated")
        if openapi[version] is None:
            committed[version] = spec_result("not_compared", reasons[version], labels, [])
        elif openapi[version].get("committed") is None:
            committed[version] = spec_result(
                "no_committed_document", "the version has no committed OpenAPI document at the configured path", labels, [],
            )
        else:
            found = differences(openapi[version]["committed"], openapi[version]["generated"])
            committed[version] = spec_result("differs" if found else "matches", None, labels, found)
    return {"note": SPECIFICATION_NOTE, "before_vs_after": before_vs_after, "committed": committed}


# The comparison.


def build(folder: Path, output: Path) -> dict:
    if not folder.is_dir():
        raise Refused("the investigation folder does not exist")
    check_output(output, folder)
    record = check_investigation(read_json(folder, "investigation.json"))
    status = record["status"]

    openapi, reasons = {v: None for v in VERSIONS}, {v: NOT_COMPARED["invalid"] for v in VERSIONS}
    if status != "invalid":
        for version in VERSIONS:
            openapi[version], reasons[version] = read_description(folder, record, version)

    if status != "complete":
        behavior = behavior_not_compared(NOT_COMPARED[status])
    else:
        plan = read_plan(folder, record)
        if not plan["requests"]:
            behavior = behavior_not_compared(NO_REQUESTS)
        else:
            runs = {version: read_run(folder, version, plan) for version in VERSIONS}
            check_starting_points(record, runs)
            behavior = compare_behavior(plan, runs, record)

    plan_summary = record.get("plan")
    return {
        "type": "comparison",
        "format": FORMAT,
        "investigation": {
            "file": "investigation.json",
            "status": status,
            "reasons": record.get("reasons"),
            "isolation": record.get("isolation"),
            "processes": [
                {key: entry.get(key) for key in ["version", "mode", "order", "outcome", "exit_code", "reason", "in_flight"]}
                for entry in record["processes"]
            ],
            "order_check": record.get("order_check"),
        },
        "behavior": behavior,
        "specification": compare_specification(status, openapi, reasons),
        "scope": {
            "isolation": record.get("isolation"),
            "not_examined": {
                "planner": mapping(plan_summary).get("not_examined") if isinstance(plan_summary, dict) else None,
                "comparer": COMPARER_LIMITS,
            },
        },
    }


def everything_compared(comparison: dict) -> bool:
    specification = comparison["specification"]
    results = [comparison["behavior"]["result"], specification["before_vs_after"]["result"]]
    results += [specification["committed"][v]["result"] for v in VERSIONS]
    return "not_compared" not in results


def fail(stage: str, reason: str) -> int:
    print(json.dumps({"type": "failed", "outcome": "tool_error", "stage": stage, "reason": reason}))
    return 2


def main(arguments: list[str]) -> int:
    parser = argparse.ArgumentParser(description="Compare the two versions in an investigation folder.")
    parser.add_argument("--investigation", type=Path, required=True, help="a folder written by supervise_runs.py")
    parser.add_argument("--output", type=Path, required=True, help="the comparison file to write; it must not exist")
    options = parser.parse_args(arguments)
    try:
        comparison = build(options.investigation, options.output)
    except Refused as refusal:
        return fail("checking_inputs", str(refusal))
    except Exception as error:  # evidence in a shape this comparer does not expect, or a fault in it
        return fail("comparing", f"{type(error).__name__}: {error}")
    text = json.dumps(comparison, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    options.output.write_text(text, encoding="utf-8", newline="\n")
    print(json.dumps({
        "type": "comparison",
        "behavior": comparison["behavior"]["result"],
        "specification": comparison["specification"]["before_vs_after"]["result"],
        "file": options.output.name,
    }))
    return 0 if everything_compared(comparison) else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
