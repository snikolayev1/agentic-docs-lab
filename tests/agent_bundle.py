"""A small hand-made case bundle for the agent's tests.

It has the same layout as a bundle from scripts/prepare_case.py: pr.md,
change.diff, test-results.json, before/ and after/ trees, the supervisor's
observe/ folder and the comparer's comparison.json. Its product is a made-up
shop, not Skerry, so that nothing in these tests can lean on Skerry facts.
"""

import copy
import json
from pathlib import Path

PR = "# Limit item reads\n\nReading items now requires the Clerk role.\n"
DIFF = (
    "diff --git a/src/shop/app.py b/src/shop/app.py\n"
    "--- a/src/shop/app.py\n+++ b/src/shop/app.py\n"
    "@@ -1,3 +1,3 @@\n-ALLOWED = ['Reader', 'Clerk']\n+ALLOWED = ['Clerk']\n"
)
DOC = (
    "# Items\n\n"
    "List every item.\n\n"
    "**Access:** any reader.\n\n"
    "Returns 200 with the list.\n"
)
APP_BEFORE = "ALLOWED = ['Reader', 'Clerk']\n\ndef list_items(role):\n    return 200 if role in ALLOWED else 403\n"
APP_AFTER = "ALLOWED = ['Clerk']\n\ndef list_items(role):\n    return 200 if role in ALLOWED else 403\n"
TEST_RESULTS = [
    {"test": "tests.test_app::test_reader_lists", "outcome": "failed", "message": "assert 403 == 200"},
    {"test": "tests.test_app::test_clerk_lists", "outcome": "passed"},
]
NOT_EXAMINED = [
    "Only the planned order was compared.",
    "Differences are found and grouped, not interpreted.",
]
ITEMS = [{"id": "itm-1", "name": "kettle"}, {"id": "itm-2", "name": "lamp"}]


def request(identity, n=1):
    suffix = "" if n == 1 else f"?page={n}"
    return {
        "id": f"GET /items{suffix} as {identity}",
        "endpoint": "GET /items",
        "method": "GET",
        "path": "/items",
        "query": [] if n == 1 else [["page", str(n)]],
        "identity": identity,
        "body": None,
    }


REQUESTS = [request("Reader", 1), request("Reader", 2), request("Clerk", 1)]


def observation(req, status, body):
    return {
        "type": "observation",
        "id": req["id"],
        "outcome": "response",
        "status": status,
        "headers": {"content-type": "application/json"},
        "body": body,
        "state_changes": [],
    }


def run_lines(version):
    lines = [{"type": "run_started", "label": version, "order": "planned", "requests": 3}]
    for req in REQUESTS:
        lines.append({"type": "request_started", "id": req["id"]})
        reader_after = version == "after" and req["identity"] == "Reader"
        if reader_after:
            lines.append(observation(req, 403, {"detail": "Requires role: Clerk"}))
        else:
            lines.append(observation(req, 200, ITEMS))
    lines.append({"type": "run_finished", "observations": 3})
    return lines


def comparison(run_files):
    """A comparison shaped like the comparer's, for the runs above."""
    before = {r["id"]: i + 1 for i, r in enumerate(run_files["before"]) if r.get("type") == "observation"}
    after = {r["id"]: i + 1 for i, r in enumerate(run_files["after"]) if r.get("type") == "observation"}
    by_id = {r["id"]: r for r in run_files["after"] if r.get("type") == "observation"}
    by_id_before = {r["id"]: r for r in run_files["before"] if r.get("type") == "observation"}
    readers = [r for r in REQUESTS if r["identity"] == "Reader"]
    return {
        "type": "comparison",
        "format": 1,
        "investigation": {
            "file": "investigation.json",
            "isolation": "none",
            "order_check": {"after": {"result": "agree"}, "before": {"result": "agree"}},
            "processes": [],
            "reasons": [],
            "status": "complete",
        },
        "behavior": {
            "result": "differences_found",
            "reason": None,
            "runs": {"before": "before/run-planned.jsonl", "after": "after/run-planned.jsonl"},
            "totals": {"compared": 3, "different": 2, "same": 1},
            "tested": {
                "order": "planned",
                "requests": 3,
                "identities": ["Reader", "Clerk"],
                "authorization": "Authorization coverage is limited to these identities.",
                "endpoints": [
                    {"endpoint": "GET /items", "not_planned": [], "requests": 3, "status": "planned"},
                ],
                "state_scope": {"collections": ["items"], "outside_scope": "Other state is not captured."},
            },
            "access": [
                {"endpoint": "GET /items", "identity": "Clerk", "requests": 1, "different": 0,
                 "before": {"200": 1}, "after": {"200": 1}},
                {"endpoint": "GET /items", "identity": "Reader", "requests": 2, "different": 2,
                 "before": {"200": 2}, "after": {"403": 2}},
            ],
            "groups": [
                {
                    "endpoint": "GET /items",
                    "identity": "Reader",
                    "count": 2,
                    "before": {"outcome": "response", "state_effect": [], "status": 200},
                    "after": {"outcome": "response", "state_effect": [], "status": 403},
                    "differs_in": ["body", "status"],
                    "distinct_values": {"body": {"after": 1, "before": 1}, "status": {"after": 1, "before": 1}},
                    "requests": [
                        {"id": r["id"], "before_line": before[r["id"]], "after_line": after[r["id"]]}
                        for r in readers
                    ],
                    "examples": [
                        {"id": r["id"], "request": r,
                         "before": strip(by_id_before[r["id"]]), "after": strip(by_id[r["id"]])}
                        for r in readers
                    ],
                },
            ],
        },
        "specification": {
            "note": "Every difference between two documents is listed exactly once.",
            "before_vs_after": {
                "result": "differences_found",
                "reason": None,
                "from": "before",
                "to": "after",
                "differences": [
                    {"category": "responses", "change": "added", "endpoint": "GET /items",
                     "location": ["paths", "/items", "get", "responses", "403"],
                     "to": {"description": "Not allowed"}},
                ],
            },
            "committed": {
                "before": {"result": "matches", "reason": None, "from": "committed", "to": "generated", "differences": []},
                "after": {"result": "matches", "reason": None, "from": "committed", "to": "generated", "differences": []},
            },
        },
        "scope": {"isolation": "none", "not_examined": {"planner": [], "comparer": list(NOT_EXAMINED)}},
    }


def strip(record):
    return {k: v for k, v in record.items() if k not in ("type", "id")}


def dump(value):
    return json.dumps(value, indent=2, sort_keys=True, ensure_ascii=False) + "\n"


def write(path: Path, text: str):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")


def make_bundle(root: Path, edit_comparison=None) -> Path:
    """Write the bundle into `root` and return it. `edit_comparison` may change the comparison."""
    write(root / "pr.md", PR)
    write(root / "change.diff", DIFF)
    write(root / "test-results.json", json.dumps(TEST_RESULTS, indent=2) + "\n")
    for version, app in [("before", APP_BEFORE), ("after", APP_AFTER)]:
        write(root / version / "docs" / "items.md", DOC)
        write(root / version / "src" / "shop" / "app.py", app)
    runs = {version: run_lines(version) for version in ("before", "after")}
    for version, lines in runs.items():
        write(root / "observe" / version / "run-planned.jsonl",
              "".join(json.dumps(line, sort_keys=True) + "\n" for line in lines))
    write(root / "observe" / "plan.json", dump({"requests": REQUESTS, "identities": ["Reader", "Clerk"],
                                                 "coverage": [], "not_examined": []}))
    write(root / "observe" / "investigation.json", dump({"type": "investigation", "status": "complete"}))
    data = comparison(runs)
    if edit_comparison:
        draft = copy.deepcopy(data)
        data = edit_comparison(draft) or draft
    write(root / "comparison.json", dump(data))
    return root


def diff_shown(briefing: str) -> list[tuple[int, str]]:
    """The numbered lines of change.diff as the briefing shows them: (number, text after "| ")."""
    section = briefing.split("## The diff: change.diff\n", 1)[1].split("\n## ", 1)[0]
    body = section.split("````text\n", 1)[1].split("\n````", 1)[0]
    shown = []
    for line in body.split("\n"):
        number, separator, text = line.partition("| ")
        assert separator and number.strip().isdigit(), f"not a numbered line: {line!r}"
        shown.append((int(number), text))
    return shown


def citation(path, start, end, quote):
    return {"path": path, "start_line": start, "end_line": end, "quote": quote}


# A report that every rule accepts, on the bundle above.
def good_report(**overrides):
    report = {
        "classification": "intended_change",
        "summary": "Reading items now needs the Clerk role, as the PR says. The docs still say any reader.",
        "question": None,
        "classification_evidence": [
            citation("pr.md", 3, 3, "Reading items now requires the Clerk role."),
            citation("observe/after/run-planned.jsonl", 3, 3, '"status": 403'),
        ],
        "findings": [
            {
                "claim": "The docs say any reader can list items.",
                "certainty": "confirmed",
                "unverified": None,
                "locations": [citation("after/docs/items.md", 5, 5, "**Access:** any reader.")],
                "evidence": [citation("after/src/shop/app.py", 1, 1, "ALLOWED = ['Clerk']")],
                "fix": "**Access:** `Clerk` only.",
            }
        ],
        "not_examined": ["Only the planned order was compared."],
        "undocumented": [],
    }
    report.update(overrides)
    return report
