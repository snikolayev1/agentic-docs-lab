"""Tests for the comparer.

The comparer is started as a separate process, the way the pipeline starts it.
Most tests write an investigation folder by hand, in the shapes the supervisor
writes, so that each test controls exactly one difference. The last section
uses real investigations: the supervisor on two versions of the shop, and on a
real case.

Sections: behavior, specification, investigation statuses, refusals, integrity
and real investigations.
"""

import copy
import hashlib
import importlib.util
import json
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlencode

import build_case
import pytest
from shop_api import SHOP_CREDENTIALS, SHOP_SETTINGS, child_environment, write_json, write_shop

ROOT = build_case.ROOT

DATASET_SHA = "d" * 64
START_SHA = "5" * 64
STATE_SCOPE = {
    "collections": ["items"],
    "outside_scope": "Only these collections are reset before each request and captured after it.",
}
IDENTITIES = ["anonymous", "clerk", "manager"]
AUTHORIZATION = (
    "Authorization coverage is limited to these identities. "
    "A role that is not listed here is not tested."
)
VERSIONS = ["before", "after"]
ORDERS = ["planned", "reversed", "shuffled"]


# Requests and answers, in the shapes of the planner and the runner.


def request(method: str, path: str, identity: str, *, endpoint=None, query=(), body=None) -> dict:
    url = path + ("?" + urlencode(query) if query else "")
    return {
        "id": f"{method} {url} as {identity}" + ("" if body is None else f" body={body}"),
        "endpoint": endpoint or f"{method} {path}",
        "method": method, "path": path, "query": [list(pair) for pair in query],
        "identity": identity, "body": body,
    }


def default_requests() -> list[dict]:
    requests = []
    for identity in IDENTITIES:
        requests.append(request("GET", "/items", identity))
        requests.append(request("GET", "/items", identity, query=[("limit", "1")]))
        for item in ["itm-1", "itm-2", "does-not-exist"]:
            requests.append(request("GET", f"/items/{item}", identity, endpoint="GET /items/{item_id}"))
        for stock in [0, 5]:
            requests.append(request(
                "PATCH", "/items/itm-1", identity, endpoint="PATCH /items/{item_id}",
                body=json.dumps({"stock": stock}),
            ))
    return requests


ITEMS = {
    "itm-1": {"id": "itm-1", "name": "kettle", "stock": 3},
    "itm-2": {"id": "itm-2", "name": "teapot", "stock": 0},
}


def response(status: int, body, changes=()) -> dict:
    return {
        "outcome": "response", "status": status, "headers": {"content-type": "application/json"},
        "body": body, "state_changes": list(changes),
    }


def stock_change(stock: int) -> dict:
    return {"collection": "items", "id": "itm-1", "change": "modified", "fields": {"stock": {"from": 3, "to": stock}}}


def answer(r: dict) -> dict:
    """What the shop does: anonymous callers get 401, only a manager may update."""
    if r["identity"] == "anonymous":
        return response(401, {"detail": "Not authenticated"})
    if r["method"] == "PATCH":
        if r["identity"] != "manager":
            return response(403, {"detail": "Requires role: manager"})
        stock = json.loads(r["body"])["stock"]
        return response(200, ITEMS["itm-1"] | {"stock": stock}, [stock_change(stock)])
    if r["path"] == "/items":
        return response(200, list(ITEMS.values()))
    item = r["path"].rsplit("/", 1)[1]
    if item not in ITEMS:
        return response(404, {"detail": "Item not found"})
    return response(200, ITEMS[item])


# OpenAPI documents. GET /health has no security of its own, so the top-level
# security applies to it. Stock is reached from three endpoints through Item.


def parameter(name: str, where: str, required: bool = False) -> dict:
    return {"name": name, "in": where, "required": required, "schema": {"type": "integer" if where == "query" else "string"}}


def ref(name: str) -> dict:
    return {"$ref": f"#/components/schemas/{name}"}


def document() -> dict:
    item_id = parameter("item_id", "path", True)
    return {
        "openapi": "3.1.0",
        "info": {"title": "Shop", "version": "1.0.0"},
        "security": [{"Bearer": []}],
        "paths": {
            "/items": {"get": {
                "summary": "List items", "security": [{"Bearer": []}],
                "parameters": [parameter("limit", "query"), parameter("offset", "query")],
                "responses": {"200": {"description": "OK", "content": {"application/json": {"schema": {"type": "array", "items": ref("Item")}}}}},
            }},
            "/items/{item_id}": {
                "get": {
                    "summary": "Get an item", "security": [{"Bearer": []}], "parameters": [item_id],
                    "responses": {
                        "200": {"description": "OK", "content": {"application/json": {"schema": ref("Item")}}},
                        "404": {"description": "Not found"},
                    },
                },
                "patch": {
                    "summary": "Update the stock", "security": [{"Bearer": []}], "parameters": [item_id],
                    "requestBody": {"required": True, "content": {"application/json": {"schema": ref("StockUpdate")}}},
                    "responses": {"200": {"description": "OK", "content": {"application/json": {"schema": ref("Item")}}}},
                },
            },
            "/health": {"get": {"summary": "Health", "responses": {"200": {"description": "OK"}}}},
        },
        "components": {
            "schemas": {
                "Item": {"type": "object", "properties": {"id": {"type": "string"}, "stock": ref("Stock")}},
                "Stock": {"type": "integer"},
                "StockUpdate": {"type": "object", "properties": {"stock": {"type": "integer"}}},
            },
            "securitySchemes": {
                "Bearer": {"type": "http", "scheme": "bearer"},
                "Key": {"type": "apiKey", "in": "header", "name": "X-Key"},
            },
        },
    }


ALL_ENDPOINTS = ["GET /health", "GET /items", "GET /items/{item_id}", "PATCH /items/{item_id}"]
SAME = object()  # the committed document is the generated one


def canonical(value) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


# An investigation folder, written the way the supervisor writes one.


@dataclass
class Evidence:
    requests: list = field(default_factory=default_requests)
    before_doc: dict = field(default_factory=document)
    after_doc: dict = field(default_factory=document)
    committed: dict = field(default_factory=lambda: {"before": SAME, "after": SAME})
    status: str = "complete"
    reasons: list = field(default_factory=list)
    not_examined: list = field(default_factory=list)
    extra_coverage: list = field(default_factory=list)
    # (version, mode, order) -> (outcome, in_flight), for a process that did not finish
    unfinished: dict = field(default_factory=dict)

    def __post_init__(self):
        self.before = {r["id"]: answer(r) for r in self.requests}
        self.after = {r["id"]: answer(r) for r in self.requests}

    def change(self, version: str, keep=lambda r: True, **fields) -> list[str]:
        """Change the observations of the requests `keep` selects. Returns their IDs."""
        changed = []
        for r in self.requests:
            if keep(r):
                getattr(self, version)[r["id"]] |= fields
                changed.append(r["id"])
        return changed

    def coverage(self) -> list[dict]:
        rows = {}
        for r in self.requests:
            rows.setdefault(r["endpoint"], 0)
            rows[r["endpoint"]] += 1
        return sorted(
            [
                {"endpoint": endpoint, "found_in": VERSIONS, "requests": n, "not_planned": [], "status": "planned"}
                for endpoint, n in rows.items()
            ] + self.extra_coverage,
            key=lambda row: row["endpoint"],
        )

    def processes(self) -> list[dict]:
        entries = []
        for version, mode, order in [(v, "describe", None) for v in VERSIONS] + [(v, "run", o) for v in VERSIONS for o in ORDERS]:
            outcome, in_flight = self.unfinished.get((version, mode, order), ("finished", None))
            entries.append({
                "version": version, "mode": mode, "order": order,
                "file": f"{version}/describe.json" if mode == "describe" else f"{version}/run-{order}.jsonl",
                "exit_code": 0 if outcome == "finished" else 1, "outcome": outcome,
                "reason": None if outcome == "finished" else f"it did not finish: {outcome}",
                "observations": None, "in_flight": in_flight,
                "stdout": {"text": "", "bytes": 0, "truncated": False},
                "stderr": {"text": "", "bytes": 0, "truncated": False},
                "file_truncated": False, "partial_line_removed": False,
            })
        return entries

    def write(self, folder: Path) -> Path:
        documents = {"before": self.before_doc, "after": self.after_doc}
        committed = {v: documents[v] if self.committed[v] is SAME else self.committed[v] for v in VERSIONS}
        write_json(folder / "investigation.json", {
            "type": "investigation", "format": 1, "isolation": "none", "status": self.status,
            "status_note": "complete means that every required process finished.", "reasons": self.reasons,
            "dataset": {"file": "dataset.json", "copied_from": {"version": "before", "path": "seed.json"}, "sha256": DATASET_SHA},
            "starting_state": {"before": START_SHA, "after": START_SHA, "equal": True},
            "own_seed": {"before": START_SHA, "after": START_SHA, "equal": True},
            "openapi_matches_committed": {v: committed[v] == documents[v] for v in VERSIONS},
            "state_scope": STATE_SCOPE,
            "limits": {},
            "plan": {"file": "plan.json", "summary": "plan-summary.txt", "requests": len(self.requests), "not_examined": self.not_examined},
            "processes": self.processes(),
            "order_check": {v: {"result": "agree"} for v in VERSIONS},
            "secret_scan": {"files": [], "removed": []},
        })
        write_json(folder / "plan.json", {
            "identities": IDENTITIES, "coverage": self.coverage(),
            "not_examined": self.not_examined, "requests": self.requests,
        })
        for version in VERSIONS:
            (folder / version).mkdir(parents=True, exist_ok=True)
            (folder / version / "describe.json").write_text(canonical({
                "type": "description", "format": 1, "label": version, "isolation": "none",
                "state_scope": STATE_SCOPE,
                "openapi": {"generated": documents[version], "committed": committed[version], "equal": committed[version] == documents[version]},
                "own_seed": {"state": {}, "sha256": START_SHA},
                "shared_dataset": {"dataset_sha256": DATASET_SHA, "state": {}, "starting_state_sha256": START_SHA},
            }) + "\n", encoding="utf-8")
            observations = getattr(self, version)
            for order in ORDERS:
                records = [{
                    "type": "run_started", "format": 1, "label": version, "order": order,
                    "requests": len(self.requests), "dataset_sha256": DATASET_SHA,
                    "starting_state_sha256": START_SHA, "isolation": "none", "state_scope": STATE_SCOPE,
                }]
                for r in self.requests:
                    records.append({"type": "request_started", "id": r["id"]})
                    records.append({"type": "observation", "id": r["id"]} | observations[r["id"]])
                records.append({"type": "run_finished", "observations": len(self.requests)})
                text = "".join(canonical(record) + "\n" for record in records)
                (folder / version / f"run-{order}.jsonl").write_text(text, encoding="utf-8")
        return folder


# Starting the comparer.


def comparer_script() -> Path:
    """scripts/compare_runs.py, or a broken scratch copy that comes first on
    pytest's pythonpath. Before the comparer exists, this names a missing file."""
    spec = importlib.util.find_spec("compare_runs")
    if spec is None or spec.origin is None:
        return ROOT / "scripts" / "compare_runs.py"
    return Path(spec.origin)


@dataclass
class Comparison:
    process: subprocess.CompletedProcess
    output: Path

    @property
    def exit_code(self) -> int:
        return self.process.returncode

    @property
    def printed(self) -> dict:
        lines = self.process.stdout.splitlines()
        assert len(lines) == 1, self.explain()
        return json.loads(lines[0])

    @property
    def record(self) -> dict:
        assert self.output.exists(), self.explain()
        return json.loads(self.output.read_text(encoding="utf-8"))

    @property
    def behavior(self) -> dict:
        return self.record["behavior"]

    @property
    def differences(self) -> list[dict]:
        return self.record["specification"]["before_vs_after"]["differences"]

    def groups(self, **match) -> list[dict]:
        return [g for g in self.behavior["groups"] if all(g[k] == v for k, v in match.items())]

    def explain(self) -> str:
        text = self.output.read_text(encoding="utf-8")[:4000] if self.output.exists() else "(no output)"
        return (
            f"exit code {self.exit_code}\n--- stdout\n{self.process.stdout[:3000]}"
            f"\n--- stderr\n{self.process.stderr[:3000]}\n--- comparison\n{text}"
        )


def compare(investigation: Path, output: Path, cwd: Path) -> Comparison:
    process = subprocess.run(
        [sys.executable, "-B", str(comparer_script()), "--investigation", str(investigation), "--output", str(output)],
        cwd=cwd, capture_output=True, text=True, encoding="utf-8", errors="replace",
        env=child_environment(), timeout=300,
    )
    return Comparison(process, output)


@pytest.fixture
def investigate(tmp_path):
    def run(evidence: Evidence, damage=None) -> Comparison:
        folder = evidence.write(tmp_path / "observe")
        if damage is not None:
            damage(folder)
        return compare(folder, tmp_path / "comparison.json", tmp_path)
    return run


def keys_and_strings(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for key, item in value.items():
            yield key
            yield from keys_and_strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from keys_and_strings(item)


def run_lines(folder: Path, version: str) -> list[dict]:
    return [json.loads(line) for line in (folder / version / "run-planned.jsonl").read_text(encoding="utf-8").splitlines()]


def by(endpoint: str = None, identity: str = None, method: str = None):
    return lambda r: (
        (endpoint is None or r["endpoint"] == endpoint)
        and (identity is None or r["identity"] == identity)
        and (method is None or r["method"] == method)
    )


# 1. Behavior.


def test_identical_versions_report_no_differences_with_their_scope(investigate):
    comparison = investigate(Evidence())
    assert comparison.exit_code == 0, comparison.explain()
    behavior = comparison.behavior
    assert behavior["result"] == "no_differences_found"
    assert behavior["reason"] is None
    assert behavior["totals"] == {"compared": 21, "same": 21, "different": 0}
    assert behavior["groups"] == []
    tested = behavior["tested"]
    assert tested["order"] == "planned"
    assert tested["requests"] == 21
    assert tested["identities"] == IDENTITIES
    assert tested["authorization"] == AUTHORIZATION
    assert tested["state_scope"] == STATE_SCOPE
    assert [row["endpoint"] for row in tested["endpoints"]] == ["GET /items", "GET /items/{item_id}", "PATCH /items/{item_id}"]
    assert behavior["runs"] == {"before": "before/run-planned.jsonl", "after": "after/run-planned.jsonl"}
    assert comparison.record["specification"]["before_vs_after"]["result"] == "no_differences_found"
    assert comparison.record["scope"]["not_examined"]["comparer"]
    assert comparison.record["scope"]["isolation"] == "none"
    assert comparison.printed == {
        "type": "comparison", "behavior": "no_differences_found",
        "specification": "no_differences_found", "file": "comparison.json",
    }


def test_no_field_claims_that_nothing_changed(investigate):
    comparison = investigate(Evidence())
    found = set(keys_and_strings(comparison.record))
    assert not {s for s in found if "unchanged" in s.lower() or "no_change" in s.lower()}


def test_a_status_change_is_grouped_and_every_request_can_be_traced(investigate, tmp_path):
    evidence = Evidence()
    clerk_updates = by("PATCH /items/{item_id}", "clerk")
    ids = []
    for r in evidence.requests:
        if clerk_updates(r):
            stock = json.loads(r["body"])["stock"]
            evidence.after[r["id"]] = response(200, ITEMS["itm-1"] | {"stock": stock}, [stock_change(stock)])
            ids.append(r["id"])
    comparison = investigate(evidence)
    assert comparison.exit_code == 0, comparison.explain()
    assert comparison.behavior["result"] == "differences_found"
    [group] = comparison.behavior["groups"]
    assert group["endpoint"] == "PATCH /items/{item_id}"
    assert group["identity"] == "clerk"
    assert group["before"] == {"outcome": "response", "status": 403, "state_effect": []}
    assert group["after"] == {"outcome": "response", "status": 200, "state_effect": ["items modified: stock"]}
    assert group["differs_in"] == ["body", "state_changes", "status"]
    assert group["count"] == 2
    assert [entry["id"] for entry in group["requests"]] == ids
    for version in VERSIONS:
        lines = run_lines(tmp_path / "observe", version)
        for entry in group["requests"]:
            record = lines[entry[f"{version}_line"] - 1]
            assert (record["type"], record["id"]) == ("observation", entry["id"])
    example = group["examples"][0]
    first = next(r for r in evidence.requests if r["id"] == ids[0])
    assert example["id"] == ids[0]
    assert example["request"] == {k: first[k] for k in ["method", "path", "query", "identity", "body"]}
    assert example["before"] == evidence.before[ids[0]]
    assert example["after"] == evidence.after[ids[0]]


def test_a_body_change_with_the_same_status_is_reported(investigate):
    evidence = Evidence()
    evidence.change("after", by(identity="anonymous"), body={"detail": "Sign in first"})
    comparison = investigate(evidence)
    groups = comparison.groups(identity="anonymous")
    assert {g["endpoint"]: g["count"] for g in groups} == {"GET /items": 2, "GET /items/{item_id}": 3, "PATCH /items/{item_id}": 2}
    for group in groups:
        assert group["differs_in"] == ["body"]
        assert group["before"]["status"] == group["after"]["status"] == 401
    [row] = [r for r in comparison.behavior["access"] if (r["endpoint"], r["identity"]) == ("GET /items", "anonymous")]
    assert row == {"endpoint": "GET /items", "identity": "anonymous", "requests": 2, "before": {"401": 2}, "after": {"401": 2}, "different": 2}


def test_requests_with_different_state_effects_are_in_different_groups(investigate):
    evidence = Evidence()
    for r in evidence.requests:
        if by("PATCH /items/{item_id}", "clerk")(r):
            stock = json.loads(r["body"])["stock"]
            changes = [stock_change(stock)] if stock == 0 else [{"collection": "items", "id": "itm-9", "change": "added", "record": {"id": "itm-9"}}]
            evidence.after[r["id"]] = response(200, {"stock": stock}, changes)
    groups = investigate(evidence).groups(identity="clerk")
    assert sorted(g["after"]["state_effect"] for g in groups) == [["items added"], ["items modified: stock"]]
    assert all(g["count"] == 1 for g in groups)


def test_an_application_exception_is_compared_as_an_outcome(investigate):
    evidence = Evidence()
    [rid] = [r["id"] for r in evidence.requests if r["path"] == "/items/does-not-exist" and r["identity"] == "manager"]
    evidence.after[rid] = {"outcome": "application_exception", "exception": {"type": "KeyError", "message": "'does-not-exist'"}, "state_changes": []}
    [group] = investigate(evidence).behavior["groups"]
    assert group["before"] == {"outcome": "response", "status": 404, "state_effect": []}
    assert group["after"] == {"outcome": "application_exception", "status": None, "state_effect": []}
    assert group["differs_in"] == ["body", "exception", "headers", "outcome", "status"]


def test_a_header_change_is_reported(investigate):
    evidence = Evidence()
    evidence.change("after", by("GET /items", "manager"), headers={"content-type": "application/json", "x-total": "2"})
    [group] = investigate(evidence).behavior["groups"]
    assert (group["differs_in"], group["count"]) == (["headers"], 2)


def test_a_body_that_is_no_longer_json_is_reported(investigate):
    evidence = Evidence()
    for rid in evidence.change("after", by("GET /items", "clerk")):
        del evidence.after[rid]["body"]
        evidence.after[rid]["body_text"] = "kettle, teapot"
    [group] = investigate(evidence).behavior["groups"]
    assert group["differs_in"] == ["body", "body_text"]


def test_a_value_that_python_calls_equal_is_still_a_difference(investigate):
    # In Python, True == 1. In JSON they are different values.
    evidence = Evidence()
    evidence.change("before", by("GET /items", "clerk"), body={"total": 1})
    evidence.change("after", by("GET /items", "clerk"), body={"total": True})
    [group] = investigate(evidence).behavior["groups"]
    assert group["differs_in"] == ["body"]


def test_every_differing_request_is_in_exactly_one_group(investigate):
    evidence = Evidence()
    changed = set(evidence.change("after", by(identity="anonymous"), body={"detail": "Sign in first"}))
    changed |= set(evidence.change("after", by("GET /items", "manager"), headers={"x-total": "2"}))
    changed |= set(evidence.change("after", by("PATCH /items/{item_id}", "clerk"), status=401))
    behavior = investigate(evidence).behavior
    listed = [entry["id"] for g in behavior["groups"] for entry in g["requests"]]
    assert sorted(listed) == sorted(changed)
    assert sum(g["count"] for g in behavior["groups"]) == len(changed)
    assert behavior["totals"] == {"compared": 21, "same": 21 - len(changed), "different": len(changed)}


def test_examples_are_the_first_three_and_distinct_values_are_counted(investigate):
    # Planned in an order that is not the order of their IDs.
    limits = [3, 1, 4, 0, 2]
    requests = [request("GET", "/items", "clerk", query=[("limit", str(n))]) for n in limits]
    evidence = Evidence(requests=requests)
    for n, r in zip(limits, requests):
        evidence.before[r["id"]]["body"] = list(ITEMS.values())[:n]
        evidence.after[r["id"]]["body"] = [] if n else ["changed"]  # limit 0 gave [] before
    [group] = investigate(evidence).behavior["groups"]
    assert group["count"] == 5
    assert [e["id"] for e in group["examples"]] == [r["id"] for r in requests[:3]]
    assert [e["id"] for e in group["requests"]] == [r["id"] for r in requests]
    assert group["distinct_values"] == {"body": {"before": 3, "after": 2}}


def test_the_access_table_has_every_endpoint_and_identity(investigate):
    evidence = Evidence(extra_coverage=[{
        "endpoint": "DELETE /items/{item_id}", "found_in": ["after"], "requests": 0,
        "not_planned": ["DELETE is not in allow_state_changing"], "status": "not planned",
    }])
    evidence.change("after", by("GET /items/{item_id}", "clerk"), status=403, body={"detail": "Requires role: manager"})
    comparison = investigate(evidence)
    access = comparison.behavior["access"]
    assert [(r["endpoint"], r["identity"]) for r in access] == [
        (endpoint, identity)
        for endpoint in ["DELETE /items/{item_id}", "GET /items", "GET /items/{item_id}", "PATCH /items/{item_id}"]
        for identity in IDENTITIES
    ]
    rows = {(r["endpoint"], r["identity"]): r for r in access}
    assert rows[("DELETE /items/{item_id}", "clerk")] == {
        "endpoint": "DELETE /items/{item_id}", "identity": "clerk", "requests": 0, "before": {}, "after": {}, "different": 0,
    }
    assert rows[("GET /items/{item_id}", "clerk")] == {
        "endpoint": "GET /items/{item_id}", "identity": "clerk", "requests": 3,
        "before": {"200": 2, "404": 1}, "after": {"403": 3}, "different": 3,
    }
    assert rows[("GET /items/{item_id}", "manager")]["different"] == 0
    [gap] = [row for row in comparison.behavior["tested"]["endpoints"] if row["endpoint"] == "DELETE /items/{item_id}"]
    assert (gap["status"], gap["not_planned"]) == ("not planned", ["DELETE is not in allow_state_changing"])


def test_a_plan_without_requests_is_never_no_differences(investigate):
    comparison = investigate(Evidence(requests=[]))
    assert comparison.exit_code == 1, comparison.explain()
    assert comparison.behavior["result"] == "not_compared"
    assert "no requests" in comparison.behavior["reason"]
    assert comparison.printed["behavior"] == "not_compared"


def test_coverage_limits_travel_with_the_result(investigate):
    gaps = ["the top level of the document uses 'servers', which the planner does not interpret (in before and after)"]
    comparison = investigate(Evidence(not_examined=gaps))
    assert comparison.record["scope"]["not_examined"]["planner"] == gaps


# 2. Specification.


def compare_documents(investigate, change, *, version="after") -> Comparison:
    evidence = Evidence()
    change(getattr(evidence, f"{version}_doc"))
    return investigate(evidence)


def test_an_added_response_is_itemized(investigate):
    forbidden = {"description": "Forbidden"}
    comparison = compare_documents(investigate, lambda d: d["paths"]["/items"]["get"]["responses"].update({"403": forbidden}))
    assert comparison.differences == [{
        "category": "responses", "endpoint": "GET /items", "change": "added",
        "location": ["paths", "/items", "get", "responses", "403"], "to": forbidden,
    }]
    assert comparison.record["specification"]["before_vs_after"]["result"] == "differences_found"
    assert comparison.printed["specification"] == "differences_found"


def test_endpoints_added_and_removed_are_itemized_one_by_one(investigate):
    def change(d):
        del d["paths"]["/health"]
        d["paths"]["/orders"] = {"get": {"summary": "List orders"}, "post": {"summary": "Add an order"}}
    found = {(x["change"], x["endpoint"], x["category"]) for x in compare_documents(investigate, change).differences}
    assert found == {
        ("removed", "GET /health", "endpoints"),
        ("added", "GET /orders", "endpoints"),
        ("added", "POST /orders", "endpoints"),
    }


def test_parameters_are_matched_by_location_and_name(investigate):
    comparison = compare_documents(investigate, lambda d: d["paths"]["/items"]["get"]["parameters"].insert(0, parameter("sort", "query")))
    assert [(x["change"], x["location"]) for x in comparison.differences] == [
        ("added", ["paths", "/items", "get", "parameters", "query sort"]),
    ]


def test_a_changed_parameter_is_itemized(investigate):
    comparison = compare_documents(investigate, lambda d: d["paths"]["/items"]["get"]["parameters"][0].update(required=True))
    assert comparison.differences == [{
        "category": "parameters", "endpoint": "GET /items", "change": "changed",
        "location": ["paths", "/items", "get", "parameters", "query limit", "required"], "from": False, "to": True,
    }]


def test_reordered_parameters_are_a_difference(investigate):
    comparison = compare_documents(investigate, lambda d: d["paths"]["/items"]["get"]["parameters"].reverse())
    assert comparison.differences == [{
        "category": "parameters", "endpoint": "GET /items", "change": "reordered",
        "location": ["paths", "/items", "get", "parameters"],
        "from": ["query limit", "query offset"], "to": ["query offset", "query limit"],
    }]


def test_a_request_body_change_is_itemized(investigate):
    comparison = compare_documents(investigate, lambda d: d["paths"]["/items/{item_id}"]["patch"]["requestBody"].update(required=False))
    [difference] = comparison.differences
    assert (difference["category"], difference["endpoint"]) == ("request_body", "PATCH /items/{item_id}")


def test_operation_security_is_itemized(investigate):
    comparison = compare_documents(investigate, lambda d: d["paths"]["/items"]["get"].update(security=[]))
    assert comparison.differences == [{
        "category": "security", "endpoint": "GET /items", "change": "changed",
        "location": ["paths", "/items", "get", "security"], "from": [{"Bearer": []}], "to": [],
    }]


def test_top_level_security_affects_endpoints_without_their_own(investigate):
    comparison = compare_documents(investigate, lambda d: d.update(security=[{"Key": []}]))
    [difference] = comparison.differences
    assert (difference["category"], difference["endpoint"], difference["location"]) == ("security", None, ["security"])
    assert difference["affects"] == ["GET /health"]


def test_affects_includes_endpoints_that_only_the_old_document_has(investigate):
    def change(d):
        d["security"] = [{"Key": []}]
        del d["paths"]["/health"]
    [security] = [x for x in compare_documents(investigate, change).differences if x["category"] == "security"]
    assert security["affects"] == ["GET /health"]


def test_documents_are_compared_as_json_not_as_python_values(investigate):
    # In Python, 1 == True. In a document they are different values.
    evidence = Evidence()
    evidence.before_doc["info"]["x-count"] = 1
    evidence.after_doc["info"]["x-count"] = True
    assert [(x["change"], x["from"], x["to"]) for x in investigate(evidence).differences] == [("changed", 1, True)]


@pytest.mark.parametrize("scheme, affects", [("Bearer", ALL_ENDPOINTS), ("Key", [])])
def test_a_security_scheme_change_affects_the_endpoints_that_use_it(investigate, scheme, affects):
    comparison = compare_documents(investigate, lambda d: d["components"]["securitySchemes"][scheme].update(description="changed"))
    [difference] = comparison.differences
    assert difference["category"] == "security"
    assert difference["location"] == ["components", "securitySchemes", scheme, "description"]
    assert difference["affects"] == affects


@pytest.mark.parametrize("where, location, endpoint, affects", [
    ([], ["servers"], None, ALL_ENDPOINTS),
    (["paths", "/items"], ["paths", "/items", "servers"], None, ["GET /items"]),
    (["paths", "/items", "get"], ["paths", "/items", "get", "servers"], "GET /items", None),
])
def test_servers_are_itemized_at_every_level(investigate, where, location, endpoint, affects):
    def change(d):
        target = d
        for key in where:
            target = target[key]
        target["servers"] = [{"url": "/api/v2"}]
    [difference] = compare_documents(investigate, change).differences
    assert (difference["category"], difference["change"], difference["location"], difference["endpoint"]) == (
        "servers", "added", location, endpoint,
    )
    assert difference.get("affects") == affects


@pytest.mark.parametrize("schema, affects", [
    ("Stock", ["GET /items", "GET /items/{item_id}", "PATCH /items/{item_id}"]),
    ("StockUpdate", ["PATCH /items/{item_id}"]),
])
def test_a_schema_change_affects_endpoints_through_references(investigate, schema, affects):
    comparison = compare_documents(investigate, lambda d: d["components"]["schemas"][schema].update(description="changed"))
    [difference] = comparison.differences
    assert (difference["category"], difference["affects"]) == ("schemas", affects)


@pytest.mark.parametrize("change, category, endpoint", [
    (lambda d: d["info"].update(version="2.0.0"), "info", None),
    (lambda d: d["paths"]["/items"]["get"].update(summary="List every item"), "endpoints", "GET /items"),
    (lambda d: d.update({"x-logo": "shop.png"}), "other", None),
])
def test_other_differences_have_a_category_too(investigate, change, category, endpoint):
    [difference] = compare_documents(investigate, change).differences
    assert (difference["category"], difference["endpoint"]) == (category, endpoint)


LEVELS = [
    ([], "other"),
    (["info"], "info"),
    (["paths"], "other"),
    (["paths", "/items"], "other"),
    (["paths", "/items", "get"], "endpoints"),
    (["paths", "/items", "get", "parameters", "query limit"], "parameters"),
    (["paths", "/items", "get", "parameters", "query limit", "schema"], "parameters"),
    (["paths", "/items/{item_id}", "patch", "requestBody"], "request_body"),
    (["paths", "/items/{item_id}", "patch", "requestBody", "content", "application/json"], "request_body"),
    (["paths", "/items", "get", "responses", "200"], "responses"),
    (["components"], "other"),
    (["components", "schemas", "Item"], "schemas"),
    (["components", "securitySchemes", "Bearer"], "security"),
]


def resolve(document: dict, location: list[str]):
    target = document
    for key in location:
        if isinstance(target, list):  # parameters, by "in name"
            target = next(p for p in target if f"{p['in']} {p['name']}" == key)
        else:
            target = target[key]
    return target


@pytest.mark.parametrize("location, category", LEVELS)
def test_a_made_up_key_at_any_level_is_reported_exactly_once(investigate, location, category):
    made_up = {"nested": [1, 2]}
    comparison = compare_documents(investigate, lambda d: resolve(d, location).update({"made-up": made_up}))
    assert [(x["change"], x["location"], x["category"], x["to"]) for x in comparison.differences] == [
        ("added", location + ["made-up"], category, made_up),
    ]


def test_committed_documents_that_match(investigate):
    committed = investigate(Evidence()).record["specification"]["committed"]
    for version in VERSIONS:
        assert committed[version]["result"] == "matches"
        assert committed[version]["differences"] == []
        assert (committed[version]["from"], committed[version]["to"]) == ("committed", "generated")


def test_a_stale_committed_document_is_itemized(investigate):
    evidence = Evidence()
    evidence.committed["after"] = document()
    evidence.after_doc["paths"]["/items"]["get"]["responses"]["403"] = {"description": "Forbidden"}
    comparison = investigate(evidence)
    after = comparison.record["specification"]["committed"]["after"]
    assert after["result"] == "differs"
    assert [(x["change"], x["location"]) for x in after["differences"]] == [
        ("added", ["paths", "/items", "get", "responses", "403"]),
    ]
    assert comparison.record["specification"]["committed"]["before"]["result"] == "matches"


def test_a_missing_committed_document_is_not_a_match(investigate):
    evidence = Evidence()
    evidence.committed["before"] = None
    before = investigate(evidence).record["specification"]["committed"]["before"]
    assert before["result"] == "no_committed_document"
    assert before["differences"] == []


# 3. Investigation statuses.


def test_an_inconsistent_investigation_compares_no_behavior(investigate):
    evidence = Evidence(status="inconsistent", reasons=["the three orders disagree on 2 requests in after"])
    evidence.change("after", by("GET /items", "clerk"), status=500)
    comparison = investigate(evidence)
    assert comparison.exit_code == 1, comparison.explain()
    behavior = comparison.behavior
    assert behavior["result"] == "not_compared"
    assert "order" in behavior["reason"]
    assert behavior["groups"] == [] and behavior["access"] == []
    assert behavior["totals"] is None and behavior["tested"] is None
    assert comparison.record["specification"]["before_vs_after"]["result"] == "no_differences_found"
    assert comparison.record["investigation"]["status"] == "inconsistent"
    assert comparison.record["investigation"]["reasons"] == evidence.reasons


def test_an_incomparable_investigation_compares_only_the_specification(investigate):
    evidence = Evidence(status="incomparable", reasons=["before and after start from different states"])
    evidence.after_doc["info"]["version"] = "2.0.0"

    def no_plan_or_runs(folder):
        for path in [folder / "plan.json", *folder.glob("*/run-*.jsonl")]:
            path.unlink()
        record = json.loads((folder / "investigation.json").read_text(encoding="utf-8"))
        write_json(folder / "investigation.json", record | {"plan": None, "order_check": None})

    comparison = investigate(evidence, no_plan_or_runs)
    assert comparison.exit_code == 1, comparison.explain()
    assert comparison.behavior["result"] == "not_compared"
    assert "different states" in comparison.behavior["reason"]
    assert comparison.record["specification"]["before_vs_after"]["result"] == "differences_found"
    assert comparison.record["scope"]["not_examined"]["planner"] is None


def test_an_incomplete_investigation_keeps_what_did_not_finish(investigate):
    stuck = "GET /items as clerk"
    evidence = Evidence(status="incomplete", reasons=["after run reversed did not finish: timeout"],
                        unfinished={("after", "run", "reversed"): ("timeout", stuck)})
    comparison = investigate(evidence)
    assert comparison.exit_code == 1, comparison.explain()
    assert comparison.behavior["result"] == "not_compared"
    assert "incomplete" in comparison.behavior["reason"]
    [entry] = [p for p in comparison.record["investigation"]["processes"] if p["outcome"] != "finished"]
    assert entry == {
        "version": "after", "mode": "run", "order": "reversed", "outcome": "timeout",
        "exit_code": 1, "reason": "it did not finish: timeout", "in_flight": stuck,
    }
    assert comparison.record["specification"]["before_vs_after"]["result"] == "no_differences_found"


def test_a_version_that_was_not_described_has_no_specification_result(investigate):
    evidence = Evidence(status="incomplete", reasons=["before describe did not finish: could_not_start"],
                        unfinished={("before", "describe", None): ("could_not_start", None)})

    def remove(folder):
        (folder / "before" / "describe.json").unlink()

    comparison = investigate(evidence, remove)
    specification = comparison.record["specification"]
    assert specification["before_vs_after"]["result"] == "not_compared"
    assert "before" in specification["before_vs_after"]["reason"]
    assert specification["committed"]["before"]["result"] == "not_compared"
    assert specification["committed"]["after"]["result"] == "matches"
    assert comparison.printed["specification"] == "not_compared"


def test_an_invalid_investigation_compares_nothing(investigate):
    evidence = Evidence(status="invalid", reasons=["dataset.json held a secret of 'clerk', so the file was removed"])
    evidence.after_doc["info"]["version"] = "2.0.0"
    evidence.change("after", by("GET /items"), status=500)
    comparison = investigate(evidence)
    assert comparison.exit_code == 1, comparison.explain()
    specification = comparison.record["specification"]
    results = [comparison.behavior["result"], specification["before_vs_after"]["result"],
               specification["committed"]["before"]["result"], specification["committed"]["after"]["result"]]
    assert results == ["not_compared"] * 4
    assert "invalid" in comparison.behavior["reason"]
    assert specification["before_vs_after"]["differences"] == []


# 4. Refusals. Nothing is written, one `failed` record is printed, exit code 2.


def edit_json(relative: str, change):
    def damage(folder: Path):
        path = folder / relative
        value = json.loads(path.read_text(encoding="utf-8"))
        change(value)
        path.write_text(json.dumps(value), encoding="utf-8")
    return damage


def edit_run(version: str, change):
    def damage(folder: Path):
        path = folder / version / "run-planned.jsonl"
        lines = path.read_text(encoding="utf-8").splitlines()
        records = [json.loads(line) for line in lines]
        records = change(records)
        path.write_text("".join(canonical(r) + "\n" for r in records), encoding="utf-8")
    return damage


def first_observation(records):
    return next(r for r in records if r["type"] == "observation")


def delete(relative: str):
    return lambda folder: (folder / relative).unlink()


REFUSALS = {
    "no investigation.json": (delete("investigation.json"), "investigation.json is missing"),
    "investigation.json is not JSON": (lambda f: (f / "investigation.json").write_text("{", encoding="utf-8"), "investigation.json is not valid JSON"),
    "another type": (edit_json("investigation.json", lambda r: r.update(type="description")), "not an investigation"),
    "another format": (edit_json("investigation.json", lambda r: r.update(format=2)), "format"),
    "an unknown status": (edit_json("investigation.json", lambda r: r.update(status="done")), "status"),
    "complete with a process that did not finish": (
        edit_json("investigation.json", lambda r: r["processes"][3].update(outcome="timeout")), "did not finish"),
    "complete with a removed file": (
        edit_json("investigation.json", lambda r: r["secret_scan"].update(removed=[{"file": "plan.json", "identities": ["clerk"]}])),
        "secret scan"),
    "no plan": (delete("plan.json"), "plan.json is missing"),
    "a request ID twice in the plan": (
        edit_json("plan.json", lambda p: p["requests"].append(copy.deepcopy(p["requests"][0]))), "more than once"),
    "a plan of another size": (edit_json("investigation.json", lambda r: r["plan"].update(requests=99)), "requests"),
    "no planned run": (delete("after/run-planned.jsonl"), "after/run-planned.jsonl is missing"),
    "a line that is not JSON": (
        lambda f: (f / "before" / "run-planned.jsonl").write_text("{\n", encoding="utf-8"), "line 1"),
    "a request missing from a run": (
        edit_run("after", lambda rs: [r for r in rs if r is not first_observation(rs)]), "missing"),
    "a request observed twice": (
        edit_run("after", lambda rs: rs[:-1] + [first_observation(rs), rs[-1]]), "more than once"),
    "a request that is not in the plan": (
        edit_run("before", lambda rs: [r | {"id": "GET /elsewhere as clerk"} if r is first_observation(rs) else r for r in rs]),
        "not in the plan"),
    "a run that did not finish": (edit_run("after", lambda rs: rs[:-1]), "run_finished"),
    "a run that counts wrong": (edit_run("after", lambda rs: rs[:-1] + [{"type": "run_finished", "observations": 3}]), "run_finished"),
    "a run with a failed record": (
        edit_run("after", lambda rs: rs[:-1] + [{"type": "failed", "outcome": "tool_error", "stage": "running", "reason": "x"}, rs[-1]]),
        "holds a failed record"),
    "a run of the other version": (edit_run("before", lambda rs: [rs[0] | {"label": "after"}] + rs[1:]), "label"),
    "a run in another order": (edit_run("before", lambda rs: [rs[0] | {"order": "reversed"}] + rs[1:]), "order"),
    "runs from different starting states": (
        edit_run("after", lambda rs: [rs[0] | {"starting_state_sha256": "0" * 64}] + rs[1:]), "starting state"),
    "a run from another dataset": (edit_run("after", lambda rs: [rs[0] | {"dataset_sha256": "0" * 64}] + rs[1:]), "dataset"),
    "an observation without state changes": (
        edit_run("after", lambda rs: [{k: v for k, v in r.items() if k != "state_changes"} if r is first_observation(rs) else r for r in rs]),
        "malformed"),
    "an observation with an unknown outcome": (
        edit_run("after", lambda rs: [r | {"outcome": "teleported"} if r is first_observation(rs) else r for r in rs]),
        "malformed"),
    "no description": (delete("after/describe.json"), "after/describe.json is missing"),
    "a description of the other version": (
        edit_json("before/describe.json", lambda d: d.update(label="after")), "label"),
    "a description without a generated document": (
        edit_json("after/describe.json", lambda d: d["openapi"].update(generated=None)), "generated"),
}


@pytest.mark.parametrize("name", REFUSALS)
def test_damaged_evidence_is_refused_and_nothing_is_written(investigate, name):
    damage, reason = REFUSALS[name]
    comparison = investigate(Evidence(), damage)
    assert_refused(comparison, reason)


def assert_refused(comparison: Comparison, reason: str):
    assert comparison.exit_code == 2, comparison.explain()
    failed = comparison.printed
    assert (failed["type"], failed["outcome"]) == ("failed", "tool_error"), comparison.explain()
    assert reason in failed["reason"], comparison.explain()
    assert not comparison.output.exists()


def test_a_described_version_whose_description_is_missing_is_refused(investigate):
    # The process finished, so the file should be there. Its absence is damage, not a gap.
    evidence = Evidence(status="incomplete", reasons=["after run planned did not finish: timeout"],
                        unfinished={("after", "run", "planned"): ("timeout", None)})
    assert_refused(investigate(evidence, delete("before/describe.json")), "before/describe.json is missing")


def test_a_missing_investigation_folder_is_refused(tmp_path):
    assert_refused(compare(tmp_path / "nowhere", tmp_path / "comparison.json", tmp_path), "does not exist")


def test_an_existing_output_is_refused_and_kept(tmp_path):
    folder = Evidence().write(tmp_path / "observe")
    output = tmp_path / "comparison.json"
    output.write_text("earlier", encoding="utf-8")
    comparison = compare(folder, output, tmp_path)
    assert comparison.exit_code == 2, comparison.explain()
    assert "already exists" in comparison.printed["reason"]
    assert output.read_text(encoding="utf-8") == "earlier"


def test_an_output_inside_the_investigation_is_refused(tmp_path):
    folder = Evidence().write(tmp_path / "observe")
    assert_refused(compare(folder, folder / "comparison.json", tmp_path), "inside the investigation folder")


def test_an_output_in_a_missing_folder_is_refused(tmp_path):
    folder = Evidence().write(tmp_path / "observe")
    assert_refused(compare(folder, tmp_path / "missing" / "comparison.json", tmp_path), "folder")


# 5. Integrity.


def digest(folder: Path) -> dict:
    return {p.relative_to(folder).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted(folder.rglob("*")) if p.is_file()}


def mixed_evidence() -> Evidence:
    evidence = Evidence()
    evidence.change("after", by(identity="anonymous"), body={"detail": "Sign in first"})
    evidence.change("after", by("PATCH /items/{item_id}", "clerk"), status=200, body={"stock": 0})
    evidence.after_doc["paths"]["/items"]["get"]["responses"]["403"] = {"description": "Forbidden"}
    evidence.after_doc["servers"] = [{"url": "/api/v2"}]
    return evidence


def test_the_same_investigation_gives_identical_bytes(tmp_path):
    folder = mixed_evidence().write(tmp_path / "observe")
    first = compare(folder, tmp_path / "first.json", tmp_path)
    second = compare(folder, tmp_path / "second.json", tmp_path)
    assert first.exit_code == second.exit_code == 0, first.explain()
    assert first.output.read_bytes() == second.output.read_bytes()


def test_the_investigation_folder_is_left_as_it_was(tmp_path):
    folder = mixed_evidence().write(tmp_path / "observe")
    before = digest(folder)
    assert compare(folder, tmp_path / "comparison.json", tmp_path).exit_code == 0
    assert digest(folder) == before


def test_the_output_is_sorted_indented_and_names_no_absolute_path(investigate, tmp_path):
    comparison = investigate(mixed_evidence())
    assert comparison.exit_code == 0, comparison.explain()
    raw = comparison.output.read_bytes()
    assert b"\r" not in raw
    text = raw.decode("utf-8")
    assert text == json.dumps(json.loads(text), indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    for form in {str(tmp_path), tmp_path.as_posix(), str(tmp_path.resolve()), tmp_path.resolve().as_posix()}:
        assert form not in text
        assert json.dumps(form)[1:-1] not in text


# 6. Real investigations.

SUPERVISOR_SETTINGS = SHOP_SETTINGS | {
    "identities": ["anonymous", "clerk", "manager"],
    "id_sources": {"item_id": "items"},
    "max_requests": 1000,
    "dataset": "src/shop/data/seed.json",
    "time_limits": {"describe": 60, "run": 120},
    "output_limits": {"stream_bytes": 1_000_000, "result_bytes": 10_000_000},
}

NEW = '''

@app.get("/new")
def new_route():
    return {"new": True}
'''


def supervise(before: Path, after: Path, output: Path, cwd: Path, settings: Path, credentials: Path) -> None:
    process = subprocess.run(
        [sys.executable, "-B", str(ROOT / "scripts" / "supervise_runs.py"),
         "--before", str(before), "--after", str(after), "--credentials", str(credentials),
         "--settings", str(settings), "--output", str(output)],
        cwd=cwd, capture_output=True, text=True, encoding="utf-8", errors="replace",
        env=child_environment(), timeout=900,
    )
    assert process.returncode == 0, process.stdout + process.stderr


def test_a_real_investigation_from_the_supervisor(tmp_path):
    before = write_shop(tmp_path / "before")
    after = write_shop(tmp_path / "after", routes=NEW)
    settings = write_json(tmp_path / "inputs" / "settings.json", SUPERVISOR_SETTINGS)
    credentials = write_json(tmp_path / "inputs" / "credentials.json", SHOP_CREDENTIALS)
    supervise(before, after, tmp_path / "observe", tmp_path, settings, credentials)
    comparison = compare(tmp_path / "observe", tmp_path / "comparison.json", tmp_path)
    assert comparison.exit_code == 0, comparison.explain()
    assert [(x["change"], x["endpoint"]) for x in comparison.differences] == [("added", "GET /new")]
    groups = comparison.behavior["groups"]
    assert {g["endpoint"] for g in groups} == {"GET /new"}
    assert sorted(g["identity"] for g in groups) == ["anonymous", "clerk", "manager"]
    assert all((g["before"]["status"], g["after"]["status"]) == (404, 200) for g in groups)
    for version in VERSIONS:
        assert comparison.record["specification"]["committed"][version]["result"] == "no_committed_document"


def test_a_real_case_with_its_answer_key_kept_apart(tmp_path):
    bundle = tmp_path / "case-002"
    build_case.build("case-002", bundle)
    supervise(bundle / "before", bundle / "after", bundle / "observe", tmp_path,
              ROOT / "evals" / "observe.json", ROOT / "evals" / "credentials.test-only.json")
    comparison = compare(bundle / "observe", bundle / "comparison.json", tmp_path)
    assert comparison.exit_code == 0, comparison.explain()
    assert comparison.differences == []
    assert comparison.behavior["totals"]["different"] == 176
    groups = {
        (g["identity"], g["before"]["status"], g["after"]["status"], tuple(g["after"]["state_effect"])): g["count"]
        for g in comparison.behavior["groups"]
    }
    assert groups == {
        ("SecurityReader", 403, 200, ("findings modified: status",)): 60,
        ("SecurityReader", 403, 200, ()): 20,
        ("SecurityReader", 403, 404, ()): 4,
        ("SecurityReader", 403, 422, ()): 4,
        ("Viewer", 403, 403, ()): 88,
    }
    # Nothing the agent can read holds the answer key or the scoring rules.
    key = json.loads((ROOT / "evals" / "cases" / "case-002" / "answer.json").read_text(encoding="utf-8"))
    secret_answers = [key["summary"], key["question"]] + [finding["claim"] for finding in key["required"] + key["optional"]]
    names = {p.name for p in bundle.rglob("*") if p.is_file()}
    assert not names & {"answer.json", "SCORING.md", "case.json"}
    for path in [bundle / "comparison.json", bundle / "pr.md", bundle / "test-results.json"]:
        text = path.read_text(encoding="utf-8")
        assert not [answer for answer in secret_answers if answer in text]
