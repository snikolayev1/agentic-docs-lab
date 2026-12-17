"""Tests for the request runner.

The runner is started as a separate process, the way the supervisor will
start it. These tests look only at what it writes and at its exit code.

Most tests use "the shop": a made-up API written into a temporary folder,
with one route for each behavior the runner has to handle. A few variants of
the shop fail to load, or load the same data differently. The last section
runs the real Skerry plan against this checkout.

Sections: the shape of a run, each request, credentials, starting data,
order and determinism, checks before anything runs, a version that cannot
load, failures during a run, describe, and the real API.
"""

import hashlib
import importlib.util
import itertools
import json
import os
import re
import shutil
import subprocess
import sys
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

import build_case
import plan_requests
import pytest
from skerry.auth import FAKE_TOKENS

ROOT = build_case.ROOT


# The shop: a made-up API. Its source is written into a version folder.

SHOP_INIT = '''\
"""A made-up API for the runner's tests."""

from pathlib import Path

# Lets a test prove that no code from the version folder ran.
(Path(__file__).resolve().parents[2] / "version-code-ran.txt").write_text("yes", encoding="utf-8")
'''

SHOP_STORE = '''\
import itertools
import json
from pathlib import Path

from pydantic import BaseModel, Field

_serials = itertools.count(1)


class Item(BaseModel):
    id: str
    name: str
    stock: int
# EXTRA FIELDS


_seed = json.loads((Path(__file__).parent / "data" / "seed.json").read_text(encoding="utf-8"))
items = {record["id"]: Item(**record) for record in _seed["items"]}

# Outside the configured collections: the runner neither resets nor captures it.
visits = 0
'''

SHOP_MAIN = '''\
import os

from fastapi import FastAPI, Header, HTTPException, Request, Response
from fastapi.responses import PlainTextResponse, RedirectResponse
from pydantic import BaseModel

from shop import store
from shop.store import Item

# BEFORE APP
app = FastAPI(
    title="Shop",
    version="1.0.0",
    description="A made-up shop. Its docs show the token shop-manager-secret, as Skerry's do.",
)


class StockUpdate(BaseModel):
    stock: int


def find(item_id: str) -> Item:
    if item_id not in store.items:
        raise HTTPException(status_code=404, detail="Item not found")
    return store.items[item_id]


@app.get("/items")
def list_items() -> list[Item]:
    return list(store.items.values())


@app.get("/items/{item_id}")
def get_item(item_id: str) -> Item:
    return find(item_id)


@app.patch("/items/{item_id}")
def update_stock(item_id: str, update: StockUpdate) -> Item:
    item = find(item_id)
    item.stock = update.stock
    return item


@app.post("/items", status_code=201)
def add_item(item: Item) -> Item:
    store.items[item.id] = item
    return item


@app.delete("/items/{item_id}", status_code=204)
def remove_item(item_id: str) -> None:
    store.items.pop(item_id, None)


@app.patch("/items/{item_id}/then-fail")
def update_then_fail(item_id: str, update: StockUpdate) -> Item:
    update_stock(item_id, update)
    raise ValueError("stock changed, then the receipt printer jammed")


@app.patch("/items/{item_id}/name-after-caller")
def name_after_caller(item_id: str, authorization: str = Header(default="")) -> Item:
    item = find(item_id)
    item.name = authorization
    return item


@app.get("/deliberate-500")
def deliberate_500():
    raise HTTPException(status_code=500, detail="Deliberate failure")


@app.get("/broken")
def broken():
    raise RuntimeError("the shelf fell over")


@app.get("/old-items")
def old_items():
    return RedirectResponse("/items", status_code=307)


@app.get("/text")
def text():
    return PlainTextResponse("plain words")


@app.get("/pretty")
def pretty():
    return Response('{\\n  "b": [1, 2],\\n  "a": "x"\\n}', media_type="application/json")


@app.get("/compact")
def compact():
    return Response('{"a":"x","b":[1,2]}', media_type="application/json")


@app.get("/problem")
def problem():
    return Response('{"title": "Out of stock"}', status_code=409, media_type="application/problem+json")


@app.get("/malformed")
def malformed():
    return Response('{"stock": ', media_type="application/json")


@app.get("/visits")
def count_visit():
    store.visits += 1
    return {"visits": store.visits}


@app.get("/cookies/set")
def set_cookie(response: Response):
    response.set_cookie("basket", "full")
    return {}


@app.get("/cookies/read")
def read_cookies(request: Request):
    return dict(request.cookies)


@app.get("/echo/body")
def echo_body(authorization: str = Header(default="")):
    return {"you sent": authorization}


@app.get("/echo/header")
def echo_header(authorization: str = Header(default="")):
    return Response("{}", media_type="application/json", headers={"x-echo": authorization})


@app.get("/echo/key")
def echo_key(authorization: str = Header(default="")):
    return {authorization: "as a key"}


@app.get("/echo/text")
def echo_text(authorization: str = Header(default="")):
    return PlainTextResponse(authorization)


@app.get("/echo/error")
def echo_error(authorization: str = Header(default="")):
    raise PermissionError(f"refused {authorization}")


@app.get("/where")
def where():
    raise RuntimeError(f"failed in {__file__} near {object()!r}")


@app.get("/exit")
def exit_now():
    os._exit(7)
'''

ITEMS = [
    {"id": "itm-1", "name": "kettle", "stock": 3},
    {"id": "itm-2", "name": "teapot", "stock": 0},
]

ITEM = "/items/{item_id}"

SHOP_SETTINGS = {
    "source_dir": "src",
    "app": "shop.main:app",
    "state_module": "shop.store",
    "state_collections": ["items"],
    "committed_openapi": "openapi.json",
    "allow_state_changing": [
        "PATCH /items/{item_id}",
        "POST /items",
        "DELETE /items/{item_id}",
        "PATCH /items/{item_id}/then-fail",
        "PATCH /items/{item_id}/name-after-caller",
    ],
}

SHOP_CREDENTIALS = {
    "note": "TEST ONLY. Made-up values for the made-up API in these tests.",
    "identities": {
        "anonymous": {"headers": {}, "secrets": []},
        "clerk": {
            "headers": {"Authorization": "Bearer shop-clerk-secret"},
            "secrets": ["shop-clerk-secret"],
        },
        "manager": {
            "headers": {"Authorization": "Bearer shop-manager-secret"},
            "secrets": ["shop-manager-secret"],
        },
    },
}

SECRETS = ["shop-clerk-secret", "shop-manager-secret"]


# Starting the runner.


def runner_script() -> Path:
    """scripts/run_requests.py, or a broken scratch copy that comes first on
    pytest's pythonpath. Before the runner exists, this names a missing file,
    and every run fails."""
    spec = importlib.util.find_spec("run_requests")
    if spec is None or spec.origin is None:
        return ROOT / "scripts" / "run_requests.py"
    return Path(spec.origin)


def child_environment(hash_seed: str) -> dict:
    # Without PYTHONPATH, nothing outside the version folder can supply its modules.
    environment = {name: value for name, value in os.environ.items() if name.upper() != "PYTHONPATH"}
    return environment | {"PYTHONHASHSEED": hash_seed}


@dataclass
class Result:
    process: subprocess.CompletedProcess
    output: Path

    @property
    def exit_code(self) -> int:
        return self.process.returncode

    @property
    def text(self) -> str:
        return self.output.read_text(encoding="utf-8") if self.output.exists() else ""

    @property
    def records(self) -> list[dict]:
        return [json.loads(line) for line in self.text.splitlines()]

    def of_type(self, kind: str) -> list[dict]:
        return [record for record in self.records if record["type"] == kind]

    def observation(self, request_id: str) -> dict:
        found = [record for record in self.of_type("observation") if record["id"] == request_id]
        assert len(found) == 1, f"{len(found)} observations of {request_id!r}\n{self.explain()}"
        return found[0]

    @property
    def failure(self) -> dict:
        failed = self.of_type("failed")
        assert len(failed) == 1, self.explain()
        return failed[0]

    @property
    def description(self) -> dict:
        return json.loads(self.text)

    @property
    def everything(self) -> str:
        """All the runner wrote: its output file and what it printed."""
        return self.text + self.process.stdout + self.process.stderr

    def explain(self) -> str:
        return (
            f"exit code {self.exit_code}\n--- stdout\n{self.process.stdout}"
            f"\n--- stderr\n{self.process.stderr}\n--- output\n{self.text[:3000]}"
        )


def start(mode: str, options: dict, cwd: Path, hash_seed: str = "0") -> Result:
    arguments = [part for name, value in options.items() for part in (f"--{name}", str(value))]
    process = subprocess.run(
        [sys.executable, "-B", str(runner_script()), mode, *arguments],
        cwd=cwd, capture_output=True, text=True, env=child_environment(hash_seed), timeout=600,
    )
    return Result(process, Path(options["output"]))


def write_json(path: Path, value) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2), encoding="utf-8")
    return path


def request(method, path, identity="clerk", *, template=None, endpoint=None, query=(), body=None):
    return plan_requests.Request(
        endpoint=endpoint or f"{method} {template or path}",
        method=method, path=path, query=tuple(query), identity=identity, body=body,
    )


def plan_of(requests) -> dict:
    identities = sorted({r.identity for r in requests})
    return plan_requests.Plan(identities=identities, endpoints=[], requests=list(requests)).to_dict()


def fingerprint(value) -> str:
    """The canonical form the runner is expected to hash."""
    text = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class Version:
    """The shop in a version folder of its own, and the runner's input files
    next to it, outside the folder, where the supervisor will put them."""

    def __init__(
        self, base: Path, name: str = "version", *, extra_fields: str = "", before_app: str = "",
        own_seed=None, dataset=None, settings=None, credentials=None, committed: str | None = None,
    ):
        self.tree = base / name
        self.inputs = base / f"{name}-inputs"
        self.outputs = base / f"{name}-outputs"
        package = self.tree / "src" / "shop"
        for folder in (package / "data", self.inputs, self.outputs):
            folder.mkdir(parents=True)
        (package / "__init__.py").write_text(SHOP_INIT, encoding="utf-8")
        (package / "store.py").write_text(SHOP_STORE.replace("# EXTRA FIELDS\n", extra_fields), encoding="utf-8")
        (package / "main.py").write_text(SHOP_MAIN.replace("# BEFORE APP\n", before_app), encoding="utf-8")
        write_json(package / "data" / "seed.json", {"items": ITEMS if own_seed is None else own_seed})
        if committed is not None:
            (self.tree / "openapi.json").write_text(committed, encoding="utf-8")
        self.dataset = write_json(self.inputs / "dataset.json", {"items": ITEMS} if dataset is None else dataset)
        self.settings = write_json(self.inputs / "settings.json", settings or SHOP_SETTINGS)
        self.credentials = write_json(self.inputs / "credentials.json", credentials or SHOP_CREDENTIALS)
        self.numbers = itertools.count(1)

    @property
    def code_ran(self) -> bool:
        return (self.tree / "version-code-ran.txt").exists()

    def options(self, output: Path) -> dict:
        return {
            "tree": self.tree, "label": "after", "dataset": self.dataset,
            "credentials": self.credentials, "settings": self.settings, "output": output,
        }

    def run(self, *requests, order="planned", hash_seed="0", **replace) -> Result:
        number = next(self.numbers)
        plan = write_json(self.inputs / f"plan-{number}.json", plan_of(requests))
        options = self.options(self.outputs / f"run-{number}.jsonl") | {"plan": plan, "order": order}
        return start("run", options | replace, cwd=self.outputs, hash_seed=hash_seed)

    def describe(self, **replace) -> Result:
        options = self.options(self.outputs / f"describe-{next(self.numbers)}.json")
        return start("describe", options | replace, cwd=self.outputs)


def generate_openapi(tree: Path) -> dict:
    """The shop's OpenAPI document, generated without the runner."""
    code = "import json, sys; sys.path.insert(0, 'src'); from shop.main import app; print(json.dumps(app.openapi()))"
    result = subprocess.run(
        [sys.executable, "-B", "-c", code], cwd=tree, capture_output=True, text=True,
        env=child_environment("0"),
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def as_redacted(value):
    """What `value` looks like after the runner has redacted the manager's secret."""
    return json.loads(json.dumps(value).replace("shop-manager-secret", "[credential: manager]"))


# One plan with every behavior, run once and shared by many tests.

LIST = request("GET", "/items")
GET_ONE = request("GET", "/items/itm-1", template=ITEM)
SET_STOCK = request("PATCH", "/items/itm-1", template=ITEM, body='{"stock":0}')
GET_ONE_AFTER = request("GET", "/items/itm-1", "manager", template=ITEM)
ADD = request("POST", "/items", body='{"id":"itm-9","name":"whisk","stock":1}')
REMOVE = request("DELETE", "/items/itm-2", template=ITEM)
THEN_FAIL = request("PATCH", "/items/itm-1/then-fail", template=ITEM + "/then-fail", body='{"stock":9}')
DELIBERATE_500 = request("GET", "/deliberate-500")
BROKEN = request("GET", "/broken")
REDIRECT = request("GET", "/old-items")
TEXT = request("GET", "/text")
PRETTY = request("GET", "/pretty")
COMPACT = request("GET", "/compact")
PROBLEM = request("GET", "/problem")
MALFORMED = request("GET", "/malformed")
VISIT_1 = request("GET", "/visits", "clerk")
VISIT_2 = request("GET", "/visits", "manager")
SET_COOKIE = request("GET", "/cookies/set")
READ_COOKIES = request("GET", "/cookies/read")
ANONYMOUS_ECHO = request("GET", "/echo/body", "anonymous")
ECHO_BODY = request("GET", "/echo/body", "manager")
ECHO_HEADER = request("GET", "/echo/header", "manager")
ECHO_KEY = request("GET", "/echo/key", "manager")
ECHO_TEXT = request("GET", "/echo/text", "manager")
ECHO_ERROR = request("GET", "/echo/error", "manager")
NAME_AFTER_CALLER = request(
    "PATCH", "/items/itm-1/name-after-caller", "manager", template=ITEM + "/name-after-caller"
)
WHERE = request("GET", "/where")
EXIT = request("GET", "/exit")

SHARED = [
    LIST, GET_ONE, SET_STOCK, GET_ONE_AFTER, ADD, REMOVE, THEN_FAIL, DELIBERATE_500, BROKEN,
    REDIRECT, TEXT, PRETTY, COMPACT, PROBLEM, MALFORMED, VISIT_1, VISIT_2, SET_COOKIE, READ_COOKIES, ANONYMOUS_ECHO,
    ECHO_BODY, ECHO_HEADER, ECHO_KEY, ECHO_TEXT, ECHO_ERROR, NAME_AFTER_CALLER, WHERE,
]
RAISES = [THEN_FAIL, BROKEN, ECHO_ERROR, WHERE]


@pytest.fixture(scope="module")
def shop_openapi(tmp_path_factory) -> dict:
    return generate_openapi(Version(tmp_path_factory.mktemp("openapi")).tree)


@pytest.fixture(scope="module")
def shop(tmp_path_factory, shop_openapi) -> Version:
    # The committed copy is formatted differently and its keys are in another
    # order, which must not make it differ from the generated one.
    committed = json.dumps(dict(reversed(shop_openapi.items())), indent=1)
    return Version(tmp_path_factory.mktemp("shop"), committed=committed)


@pytest.fixture(scope="module")
def planned(shop) -> Result:
    return shop.run(*SHARED)


@pytest.fixture(scope="module")
def reversed_run(shop) -> Result:
    return shop.run(*SHARED, order="reversed")


@pytest.fixture(scope="module")
def shuffled(shop) -> Result:
    return shop.run(*SHARED, order="shuffled")


@pytest.fixture(scope="module")
def shop_description(shop) -> Result:
    return shop.describe()


@pytest.fixture
def version(tmp_path) -> Version:
    return Version(tmp_path)


# 1. The shape of a run.


def test_a_run_starts_records_each_request_and_finishes(planned):
    assert planned.exit_code == 0, planned.explain()
    assert planned.text.endswith("\n")
    records = planned.records
    first = records[0]
    assert first["type"] == "run_started"
    assert {key: first[key] for key in ("format", "label", "order", "requests", "isolation")} == {
        "format": 1, "label": "after", "order": "planned", "requests": len(SHARED), "isolation": "none",
    }
    # Each request is announced before it is sent, so a crash can be traced to it.
    assert [(r["type"], r["id"]) for r in records[1:-1]] == [
        (kind, request.id) for request in SHARED for kind in ("request_started", "observation")
    ]
    assert records[-1] == {"type": "run_finished", "observations": len(SHARED)}


def test_the_dataset_fingerprint_is_the_hash_of_the_file(shop, planned):
    expected = hashlib.sha256(shop.dataset.read_bytes()).hexdigest()
    assert planned.records[0]["dataset_sha256"] == expected


def assert_states_its_scope(record: dict):
    # Only the configured collections are reset and captured. The output must
    # say so, and must not imply that the whole application state is.
    scope = record["state_scope"]
    assert scope["collections"] == ["items"]
    assert "neither reset nor captured" in scope["outside_scope"]


def test_a_run_states_which_state_it_resets_and_captures(planned):
    assert_states_its_scope(planned.records[0])


# 2. Each request.


def test_a_response_is_recorded_with_its_status_headers_and_body(planned):
    observation = planned.observation(GET_ONE.id)
    assert observation["outcome"] == "response"
    assert observation["status"] == 200
    assert observation["headers"]["content-type"] == "application/json"
    assert observation["body"] == {"id": "itm-1", "name": "kettle", "stock": 3}
    assert observation["state_changes"] == []
    assert "redacted" not in observation


def test_content_length_is_not_recorded(planned):
    # It changes with formatting alone.
    responses = [r for r in planned.of_type("observation") if r["outcome"] == "response"]
    assert len(responses) == len(SHARED) - len(RAISES)
    for observation in responses:
        assert "content-length" not in observation["headers"]


def test_json_formatting_and_key_order_make_no_difference(planned):
    pretty, compact = planned.observation(PRETTY.id), planned.observation(COMPACT.id)
    assert pretty["body"] == compact["body"] == {"a": "x", "b": [1, 2]}
    assert pretty["headers"] == compact["headers"]


def test_a_body_that_is_not_json_is_kept_as_text(planned):
    observation = planned.observation(TEXT.id)
    assert observation["body_text"] == "plain words"
    assert "body" not in observation
    assert observation["headers"]["content-type"].startswith("text/plain")


def test_a_json_media_type_ending_in_plus_json_is_parsed(planned):
    observation = planned.observation(PROBLEM.id)
    assert observation["status"] == 409
    assert observation["headers"]["content-type"] == "application/problem+json"
    assert observation["body"] == {"title": "Out of stock"}


def test_malformed_json_is_kept_as_text_and_the_run_goes_on(planned):
    # Declared as JSON, but cut off. Requests after it are still sent.
    observation = planned.observation(MALFORMED.id)
    assert observation["outcome"] == "response"
    assert observation["headers"]["content-type"] == "application/json"
    assert observation["body_text"] == '{"stock": '
    assert "body" not in observation
    assert SHARED.index(MALFORMED) < len(SHARED) - 1
    assert planned.records[-1] == {"type": "run_finished", "observations": len(SHARED)}


def test_a_deliberate_500_is_a_response(planned):
    observation = planned.observation(DELIBERATE_500.id)
    assert (observation["outcome"], observation["status"]) == ("response", 500)
    assert observation["body"] == {"detail": "Deliberate failure"}


def test_an_unhandled_error_is_an_application_exception_without_a_traceback(planned):
    observation = planned.observation(BROKEN.id)
    assert observation["outcome"] == "application_exception"
    assert observation["exception"] == {"type": "RuntimeError", "message": "the shelf fell over"}
    assert "status" not in observation
    assert "Traceback" not in planned.text


def test_a_change_made_before_an_error_is_still_captured(planned):
    observation = planned.observation(THEN_FAIL.id)
    assert observation["outcome"] == "application_exception"
    assert observation["exception"]["type"] == "ValueError"
    assert observation["state_changes"] == [{
        "collection": "items", "id": "itm-1", "change": "modified",
        "fields": {"stock": {"from": 3, "to": 9}},
    }]


def test_a_modified_record_lists_only_the_fields_that_changed(planned):
    assert planned.observation(SET_STOCK.id)["state_changes"] == [{
        "collection": "items", "id": "itm-1", "change": "modified",
        "fields": {"stock": {"from": 3, "to": 0}},
    }]


def test_an_added_record_is_recorded_in_full(planned):
    observation = planned.observation(ADD.id)
    assert observation["status"] == 201
    assert observation["state_changes"] == [{
        "collection": "items", "id": "itm-9", "change": "added",
        "record": {"id": "itm-9", "name": "whisk", "stock": 1},
    }]


def test_a_removed_record_is_recorded(planned):
    observation = planned.observation(REMOVE.id)
    assert observation["status"] == 204
    assert observation["state_changes"] == [{"collection": "items", "id": "itm-2", "change": "removed"}]


def test_a_removed_record_can_be_matched_against_the_preserved_starting_state(shop_description, planned):
    # describe keeps the starting state in full; the run names the same state
    # by its fingerprint. So a record removed by its ID can be looked up.
    starting = shop_description.description["shared_dataset"]
    assert planned.records[0]["starting_state_sha256"] == starting["starting_state_sha256"]
    removed = [c for c in planned.observation(REMOVE.id)["state_changes"] if c["change"] == "removed"]
    assert [starting["state"][c["collection"]][c["id"]] for c in removed] == [ITEMS[1]]


def test_state_is_reset_before_every_request(planned):
    # The request just before this one set the stock of itm-1 to 0.
    assert planned.observation(GET_ONE_AFTER.id)["body"]["stock"] == 3


def test_a_redirect_is_recorded_and_not_followed(planned):
    observation = planned.observation(REDIRECT.id)
    assert observation["status"] == 307
    assert observation["headers"]["location"] == "/items"


def test_cookies_are_not_carried_from_one_request_to_the_next(planned):
    assert "basket=full" in planned.observation(SET_COOKIE.id)["headers"]["set-cookie"]
    assert planned.observation(READ_COOKIES.id)["body"] == {}


def test_anonymous_sends_no_credentials(planned):
    assert planned.observation(ANONYMOUS_ECHO.id)["body"] == {"you sent": ""}


def test_state_outside_the_configured_collections_is_neither_reset_nor_captured(planned, reversed_run):
    # A known limitation. The order check is what can reveal it: the same
    # request gets a different answer when the order changes.
    assert planned.observation(VISIT_1.id)["body"] == {"visits": 1}
    assert reversed_run.observation(VISIT_1.id)["body"] == {"visits": 2}
    assert planned.observation(VISIT_1.id)["state_changes"] == []


# 3. Credentials stay out of every output.


@pytest.mark.parametrize(
    ("echo", "where", "expected"),
    [
        (ECHO_BODY, ["body"], {"you sent": "Bearer [credential: manager]"}),
        (ECHO_HEADER, ["headers", "x-echo"], "Bearer [credential: manager]"),
        (ECHO_KEY, ["body"], {"Bearer [credential: manager]": "as a key"}),
        (ECHO_TEXT, ["body_text"], "Bearer [credential: manager]"),
        (ECHO_ERROR, ["exception", "message"], "refused Bearer [credential: manager]"),
        (NAME_AFTER_CALLER, ["state_changes"], [{
            "collection": "items", "id": "itm-1", "change": "modified",
            "fields": {"name": {"from": "kettle", "to": "Bearer [credential: manager]"}},
        }]),
    ],
    ids=["body", "response header", "key in a body", "text body", "exception message", "state change"],
)
def test_a_credential_the_api_echoes_is_redacted(planned, echo, where, expected):
    observation = planned.observation(echo.id)
    value = observation
    for key in where:
        value = value[key]
    assert value == expected
    assert observation["redacted"] == ["manager"]


def test_no_credential_appears_in_any_output(planned, reversed_run, shuffled):
    for result in (planned, reversed_run, shuffled):
        # Without this, an empty output would pass.
        assert result.exit_code == 0, result.explain()
        assert "[credential: manager]" in result.text
        for secret in SECRETS:
            assert secret not in result.everything


# 4. Starting data.


def test_describe_and_run_agree_on_the_starting_state(shop_description, planned):
    shared = shop_description.description["shared_dataset"]
    assert planned.records[0]["starting_state_sha256"] == shared["starting_state_sha256"]


def test_the_starting_fingerprint_is_of_what_the_version_holds_in_memory(shop_description):
    shared = shop_description.description["shared_dataset"]
    assert shared["state"] == {"items": {item["id"]: item for item in ITEMS}}
    assert shared["starting_state_sha256"] == fingerprint(shared["state"])


def test_a_data_model_that_loads_the_same_file_differently_changes_the_state_fingerprint(
    tmp_path, shop_description
):
    base = shop_description.description["shared_dataset"]
    changed = Version(tmp_path, extra_fields="    discontinued: bool = False\n").describe()
    assert changed.exit_code == 0, changed.explain()
    shared = changed.description["shared_dataset"]
    assert shared["dataset_sha256"] == base["dataset_sha256"]
    assert shared["starting_state_sha256"] != base["starting_state_sha256"]
    assert shared["state"]["items"]["itm-1"] == {
        "id": "itm-1", "name": "kettle", "stock": 3, "discontinued": False,
    }


# 5. Order and determinism.


def ids_in_order(result: Result) -> list[str]:
    return [record["id"] for record in result.of_type("observation")]


def test_reversed_runs_the_plan_backwards(reversed_run):
    assert reversed_run.exit_code == 0, reversed_run.explain()
    assert reversed_run.records[0]["order"] == "reversed"
    assert ids_in_order(reversed_run) == [request.id for request in reversed(SHARED)]


def test_shuffled_is_a_different_order_of_the_same_requests(shuffled):
    assert shuffled.exit_code == 0, shuffled.explain()
    assert shuffled.records[0]["order"] == "shuffled"
    order = ids_in_order(shuffled)
    assert sorted(order) == sorted(request.id for request in SHARED)
    assert order != [request.id for request in SHARED]
    assert order != [request.id for request in reversed(SHARED)]


def test_shuffled_depends_only_on_the_request_ids(shop, shuffled):
    # Another process, another hash seed, the plan written in another order.
    again = shop.run(*reversed(SHARED), order="shuffled", hash_seed="1")
    assert shuffled.exit_code == 0, shuffled.explain()
    assert again.text == shuffled.text


def test_every_order_gives_the_same_observations(planned, reversed_run, shuffled):
    hidden_state = {VISIT_1.id, VISIT_2.id}
    compared = [request for request in SHARED if request.id not in hidden_state]
    assert len(compared) == len(SHARED) - 2
    for request_ in compared:
        assert (
            planned.observation(request_.id)
            == reversed_run.observation(request_.id)
            == shuffled.observation(request_.id)
        )


def test_two_runs_write_byte_identical_output(shop, planned):
    again = shop.run(*SHARED, hash_seed="1")
    assert planned.exit_code == 0, planned.explain()
    assert again.text == planned.text


def test_the_same_version_in_another_folder_gives_identical_output(tmp_path):
    # The message names the file it came from and a memory address.
    first = Version(tmp_path, "first").run(WHERE, BROKEN)
    second = Version(tmp_path, "a-folder-with-another-name").run(WHERE, BROKEN)
    assert first.exit_code == 0, first.explain()
    assert first.text == second.text
    message = first.observation(WHERE.id)["exception"]["message"]
    assert message.startswith("failed in ")
    tree = tmp_path / "first"
    assert str(tree) not in message and tree.as_posix() not in message
    assert not re.search(r"0x[0-9a-fA-F]{4,}", message)


# 6. Checks before anything from the version folder runs: exit code 2.


def assert_refused_before_running(result: Result, version: Version, *reason_contains: str):
    assert result.exit_code == 2, result.explain()
    assert len(result.records) == 1, result.explain()
    failure = result.failure
    assert (failure["outcome"], failure["stage"]) == ("tool_error", "checking_inputs")
    for part in reason_contains:
        assert part in failure["reason"]
    assert not version.code_ran


@pytest.mark.parametrize(
    ("which", "named_as"),
    [("tree", "version folder"), ("plan", "plan"), ("dataset", "dataset"),
     ("credentials", "credentials"), ("settings", "settings")],
)
def test_a_missing_input_is_refused(version, which, named_as):
    result = version.run(LIST, **{which: version.inputs / "does-not-exist"})
    assert_refused_before_running(result, version, named_as)


def test_a_plan_that_is_not_json_is_refused(version):
    broken = version.inputs / "broken-plan.json"
    broken.write_text("{", encoding="utf-8")
    assert_refused_before_running(version.run(LIST, plan=broken), version, "plan")


def test_an_identity_without_credentials_stops_the_run(version):
    result = version.run(LIST, request("GET", "/items", "auditor"))
    assert_refused_before_running(result, version, "'auditor'")


def test_a_header_that_does_not_contain_its_secret_is_refused(tmp_path):
    credentials = json.loads(json.dumps(SHOP_CREDENTIALS))
    credentials["identities"]["clerk"]["secrets"] = ["a-different-secret"]
    version = Version(tmp_path, credentials=credentials)
    result = version.run(LIST)
    assert_refused_before_running(result, version, "'clerk'")
    # The header value is the real secret here, so the reason must not quote it.
    assert "shop-clerk-secret" not in result.everything


def test_a_short_secret_is_refused(tmp_path):
    credentials = json.loads(json.dumps(SHOP_CREDENTIALS))
    credentials["identities"]["clerk"] = {"headers": {"Authorization": "Bearer tiny7ch"}, "secrets": ["tiny7ch"]}
    version = Version(tmp_path, credentials=credentials)
    result = version.run(LIST)
    assert_refused_before_running(result, version, "'clerk'")
    assert "tiny7ch" not in result.everything


def test_a_duplicate_request_id_is_refused(version):
    assert_refused_before_running(version.run(LIST, LIST), version, LIST.id)


def test_a_state_changing_request_must_be_allowed_by_name(version):
    result = version.run(request("PUT", "/items/itm-1", template=ITEM, body='{"stock":1}'))
    assert_refused_before_running(result, version, "PUT /items/{item_id}")


def test_a_request_cannot_borrow_the_allowance_of_another_method(version):
    # PATCH on this endpoint is allowed. A PUT that claims to be for it is not.
    disguised = request("PUT", "/items/itm-1", endpoint="PATCH /items/{item_id}", body='{"stock":1}')
    assert_refused_before_running(version.run(disguised), version, disguised.id)


@pytest.mark.parametrize(
    ("path", "endpoint"),
    [
        ("//evil.example/items", "GET /items"),
        ("http://evil.example/items", "GET /items"),
        ("/items?stock=0", "GET /items"),
        ("/items#top", "GET /items"),
        ("/items/itm 1", "GET /items/{item_id}"),
        ("/items/itm-1\x7f", "GET /items/{item_id}"),
        ("/items\\itm-1", "GET /items/{item_id}"),
        ("/items/itm-1/extra", "GET /items/{item_id}"),
        ("/items/", "GET /items/{item_id}"),
        ("/items/..", "GET /items/{item_id}"),
        ("/stock", "GET /items"),
        ("/items/%2e%2e", "GET /items/{item_id}"),
        ("/items/%2E%2e", "GET /items/{item_id}"),
        ("/items/.%2e", "GET /items/{item_id}"),
        ("/items/%252e%252e", "GET /items/{item_id}"),
        ("/items/itm-1%2Fextra", "GET /items/{item_id}"),
        ("/items/itm-1%5cextra", "GET /items/{item_id}"),
        ("/items/itm-1%00", "GET /items/{item_id}"),
        ("/items/itm-1%", "GET /items/{item_id}"),
    ],
    ids=[
        "two leading slashes name a host", "a full URL", "a query in the path", "a fragment",
        "whitespace", "a control character", "a backslash", "an extra segment",
        "an empty placeholder", "a dot segment", "a different path",
        "an encoded dot segment", "an encoded dot segment in mixed case",
        "a half-encoded dot segment", "a double-encoded dot segment", "an encoded slash",
        "an encoded backslash", "an encoded control character", "a broken encoding",
    ],
)
def test_a_path_must_fit_its_endpoint_exactly(version, path, endpoint):
    bad = request("GET", path, endpoint=endpoint)
    assert_refused_before_running(version.run(bad), version, bad.id)


def test_an_encoded_value_that_is_not_a_separator_is_still_sent(version):
    # %2D is "-". Refusing every encoded character would be too broad.
    encoded = request("GET", "/items/itm%2D1", template=ITEM)
    result = version.run(encoded)
    assert result.exit_code == 0, result.explain()
    assert result.observation(encoded.id)["body"]["id"] == "itm-1"


def test_a_plan_that_contains_a_secret_is_refused(version):
    leaky = request("GET", "/items", query=[("note", "shop-manager-secret")])
    result = version.run(leaky)
    assert_refused_before_running(result, version, "'manager'")
    assert "shop-manager-secret" not in result.everything


# 7. A version that cannot load: exit code 3, and no request is sent.

LOAD_FAILURES = {
    "import error": (
        {"before_app": 'raise RuntimeError("cannot open the shop without shop-clerk-secret")\n'},
        "loading_version", ["RuntimeError", "cannot open the shop", "[credential: clerk]"],
    ),
    "no such app": (
        {"settings": SHOP_SETTINGS | {"app": "shop.main:no_such_app"}},
        "loading_version", ["no_such_app"],
    ),
    "no such collection": (
        {"settings": SHOP_SETTINGS | {"state_collections": ["items", "baskets"]}},
        "loading_version", ["baskets"],
    ),
    # A limitation of the runner, and the reason must say so: the app is not at fault.
    "empty collection": ({"own_seed": []}, "loading_version", ["'items'", "runner limitation"]),
    "app from outside the folder": (
        {"settings": SHOP_SETTINGS | {"app": "string:Template"}},
        "loading_version", ["'string'", "outside the version folder"],
    ),
    "state from outside the folder": (
        {"settings": SHOP_SETTINGS | {"state_module": "json"}},
        "loading_version", ["'json'", "outside the version folder"],
    ),
    "dataset the models reject": (
        {"dataset": {"items": [{"id": "itm-1", "name": "kettle"}]}},
        "loading_dataset", ["stock"],
    ),
    "dataset without the collection": ({"dataset": {"things": []}}, "loading_dataset", ["items"]),
}


@pytest.mark.parametrize(("variant", "stage", "reason_contains"), LOAD_FAILURES.values(), ids=LOAD_FAILURES.keys())
def test_a_version_that_cannot_load_sends_nothing(tmp_path, variant, stage, reason_contains):
    result = Version(tmp_path, **variant).run(LIST)
    assert result.exit_code == 3, result.explain()
    assert len(result.records) == 1, result.explain()
    failure = result.failure
    assert (failure["outcome"], failure["stage"]) == ("could_not_start", stage)
    for part in reason_contains:
        assert part in failure["reason"]
    for secret in SECRETS:
        assert secret not in result.everything


def test_a_module_must_come_from_the_source_folder_not_just_the_version_folder(tmp_path):
    # The shop puts its whole version folder on the path, so a module lying
    # next to `src` can be imported. It is inside the version folder, but not
    # in the source folder the settings name.
    settings = SHOP_SETTINGS | {"state_module": "loose_store"}
    version = Version(tmp_path, settings=settings)
    init = version.tree / "src" / "shop" / "__init__.py"
    init.write_text(
        init.read_text(encoding="utf-8")
        + "import sys\nsys.path.append(str(Path(__file__).resolve().parents[2]))\n",
        encoding="utf-8",
    )
    (version.tree / "loose_store.py").write_text("items = {}\n", encoding="utf-8")
    result = version.run(LIST)
    assert result.exit_code == 3, result.explain()
    assert result.failure["stage"] == "loading_version"
    assert "'loose_store'" in result.failure["reason"]
    assert "outside the version folder's 'src' directory" in result.failure["reason"]


def test_describe_reports_a_version_that_cannot_load(tmp_path):
    variant, stage, _ = LOAD_FAILURES["import error"]
    result = Version(tmp_path, **variant).describe()
    assert result.exit_code == 3, result.explain()
    assert (result.failure["outcome"], result.failure["stage"]) == ("could_not_start", stage)


# 8. Failures during a run.


def test_a_reset_that_does_not_restore_the_starting_state_stops_the_run(tmp_path):
    # Each record takes the next number from a counter when it is created, so
    # the same data never loads into the same state twice.
    serial = "    serial: int = Field(default_factory=lambda: next(_serials))\n"
    result = Version(tmp_path, extra_fields=serial).run(LIST, GET_ONE)
    assert result.exit_code == 4, result.explain()
    assert [record["type"] for record in result.records] == ["run_started", "failed"]
    assert (result.failure["outcome"], result.failure["stage"]) == ("tool_error", "running")
    assert "starting state" in result.failure["reason"]


def test_a_process_that_dies_leaves_the_request_in_flight_as_its_last_line(tmp_path):
    result = Version(tmp_path).run(LIST, EXIT, TEXT)
    assert result.exit_code == 7, result.explain()
    assert [(r["type"], r.get("id")) for r in result.records] == [
        ("run_started", None),
        ("request_started", LIST.id),
        ("observation", LIST.id),
        ("request_started", EXIT.id),
    ]


# 9. describe: sends nothing, and records what each version is.


def test_describe_records_both_documents_and_whether_they_are_equal(shop_description, shop_openapi):
    assert shop_description.exit_code == 0, shop_description.explain()
    description = shop_description.description
    assert {key: description[key] for key in ("type", "format", "label", "isolation")} == {
        "type": "description", "format": 1, "label": "after", "isolation": "none",
    }
    expected = as_redacted(shop_openapi)
    assert description["openapi"] == {"generated": expected, "committed": expected, "equal": True}
    assert_states_its_scope(description)


def test_describe_records_a_committed_document_that_differs(tmp_path, shop_openapi):
    old = shop_openapi | {"info": shop_openapi["info"] | {"title": "Old shop"}}
    result = Version(tmp_path, committed=json.dumps(old)).describe()
    assert result.exit_code == 0, result.explain()
    openapi = result.description["openapi"]
    assert (openapi["generated"]["info"]["title"], openapi["committed"]["info"]["title"]) == ("Shop", "Old shop")
    assert openapi["equal"] is False


def test_describe_records_a_missing_committed_document(tmp_path):
    result = Version(tmp_path).describe()
    assert result.exit_code == 0, result.explain()
    openapi = result.description["openapi"]
    assert (openapi["committed"], openapi["equal"]) == (None, False)
    assert openapi["generated"]["info"]["title"] == "Shop"


def test_the_versions_own_seed_is_kept_apart_from_the_shared_dataset(tmp_path):
    own = ITEMS + [{"id": "itm-3", "name": "sieve", "stock": 5}]
    version = Version(tmp_path, own_seed=own)
    result = version.describe()
    assert result.exit_code == 0, result.explain()
    own_seed, shared = result.description["own_seed"], result.description["shared_dataset"]
    assert sorted(own_seed["state"]["items"]) == ["itm-1", "itm-2", "itm-3"]
    assert sorted(shared["state"]["items"]) == ["itm-1", "itm-2"]
    assert own_seed["sha256"] == fingerprint(own_seed["state"])
    assert own_seed["sha256"] != shared["starting_state_sha256"]
    assert shared["dataset_sha256"] == hashlib.sha256(version.dataset.read_bytes()).hexdigest()


def test_describe_redacts_credentials_too(shop_description):
    # The shop's docs, like Skerry's, show a token.
    assert shop_description.exit_code == 0, shop_description.explain()
    assert "[credential: manager]" in shop_description.text
    assert shop_description.description["redacted"] == ["manager"]
    for secret in SECRETS:
        assert secret not in shop_description.everything


# 10. The real API.

CREDENTIALS = ROOT / "evals" / "credentials.test-only.json"
SEED = ROOT / "src" / "skerry" / "data" / "seed.json"
INVALID_TOKEN = "lab-token-that-was-never-issued"


def test_the_runner_settings_for_skerry():
    config = plan_requests.load_config()
    keys = ["source_dir", "app", "state_module", "state_collections", "committed_openapi"]
    assert {key: config.get(key) for key in keys} == {
        "source_dir": "src",
        "app": "skerry.main:app",
        "state_module": "skerry.store",
        "state_collections": ["assets", "findings"],
        "committed_openapi": "openapi/openapi.json",
    }


def test_the_credentials_file_is_labelled_test_only():
    assert "TEST ONLY" in plan_requests.read_json(CREDENTIALS)["note"]


def test_every_configured_identity_has_credentials():
    identities = plan_requests.read_json(CREDENTIALS)["identities"]
    assert sorted(identities) == sorted(plan_requests.load_config()["identities"])


def test_the_skerry_credentials_are_its_synthetic_tokens():
    identities = plan_requests.read_json(CREDENTIALS)["identities"]
    assert identities["anonymous"] == {"headers": {}, "secrets": []}
    for token, role in FAKE_TOKENS.items():
        assert identities[role] == {"headers": {"Authorization": f"Bearer {token}"}, "secrets": [token]}
    assert INVALID_TOKEN not in FAKE_TOKENS
    assert identities["invalid-token"] == {
        "headers": {"Authorization": f"Bearer {INVALID_TOKEN}"}, "secrets": [INVALID_TOKEN],
    }


@pytest.fixture(scope="module")
def skerry_plan():
    spec = plan_requests.read_json(ROOT / "openapi" / "openapi.json")
    return plan_requests.plan_from_config(spec, spec, plan_requests.read_json(SEED), plan_requests.load_config())


@pytest.fixture(scope="module")
def skerry_run(tmp_path_factory, skerry_plan) -> Result:
    # This checkout is the version folder. No --settings: our evals/observe.json.
    folder = tmp_path_factory.mktemp("skerry")
    plan = write_json(folder / "plan.json", skerry_plan.to_dict())
    options = {
        "tree": ROOT, "label": "checkout", "plan": plan, "dataset": SEED,
        "credentials": CREDENTIALS, "order": "planned", "output": folder / "run.jsonl",
    }
    return start("run", options, cwd=folder)


def test_skerry_every_planned_request_is_observed(skerry_plan, skerry_run):
    assert skerry_run.exit_code == 0, skerry_run.explain()
    observations = skerry_run.of_type("observation")
    assert [r["id"] for r in observations] == [r.id for r in skerry_plan.requests]
    assert len(observations) == 2125
    assert Counter(r["outcome"] for r in observations) == {"response": 2125}
    assert skerry_run.records[-1] == {"type": "run_finished", "observations": 2125}


def test_skerry_output_contains_no_credential(skerry_run):
    assert skerry_run.exit_code == 0, skerry_run.explain()
    for secret in [*FAKE_TOKENS, INVALID_TOKEN]:
        assert secret not in skerry_run.everything


def test_skerry_identities_and_query_values_are_sent(skerry_run):
    anonymous = skerry_run.observation("GET /v1/assets as anonymous")
    assert anonymous["status"] == 401
    assert anonymous["headers"]["www-authenticate"] == "Bearer"
    assert skerry_run.observation("GET /v1/assets as invalid-token")["status"] == 401
    assert skerry_run.observation("GET /v1/assets as Viewer")["status"] == 200
    invalid_value = "GET /v1/findings?severity=not-an-allowed-value as SecurityAdmin"
    assert skerry_run.observation(invalid_value)["status"] == 422


def test_skerry_case_002_escalation_is_refused_by_this_checkout(skerry_run):
    reader = skerry_run.observation('PATCH /v1/findings/fnd-001 as SecurityReader body={"status":"suppressed"}')
    assert (reader["status"], reader["body"]) == (403, {"detail": "Requires role: SecurityAdmin"})
    assert reader["state_changes"] == []
    admin = skerry_run.observation('PATCH /v1/findings/fnd-001 as SecurityAdmin body={"status":"suppressed"}')
    assert admin["status"] == 200
    assert admin["state_changes"] == [{
        "collection": "findings", "id": "fnd-001", "change": "modified",
        "fields": {"status": {"from": "open", "to": "suppressed"}},
    }]


def test_skerry_describe(tmp_path):
    options = {
        "tree": ROOT, "label": "checkout", "dataset": SEED, "credentials": CREDENTIALS,
        "output": tmp_path / "describe.json",
    }
    result = start("describe", options, cwd=tmp_path)
    assert result.exit_code == 0, result.explain()
    description = result.description
    assert description["openapi"]["equal"] is True
    # The dataset here is this checkout's own seed, so both load the same.
    assert description["own_seed"]["sha256"] == description["shared_dataset"]["starting_state_sha256"]
    for secret in [*FAKE_TOKENS, INVALID_TOKEN]:
        assert secret not in result.everything


def test_settings_never_come_from_the_version_folder(tmp_path):
    # This version folder carries its own settings, which allow a DELETE.
    tree = tmp_path / "version"
    shutil.copytree(ROOT / "src", tree / "src", ignore=shutil.ignore_patterns("__pycache__"))
    shutil.copytree(ROOT / "openapi", tree / "openapi")
    permissive = plan_requests.load_config()
    permissive["allow_state_changing"] = [*permissive["allow_state_changing"], "DELETE /v1/findings/{finding_id}"]
    write_json(tree / "evals" / "observe.json", permissive)
    delete = request("DELETE", "/v1/findings/fnd-001", "SecurityAdmin", template="/v1/findings/{finding_id}")
    plan = write_json(tmp_path / "plan.json", plan_of([delete]))
    options = {
        "tree": tree, "label": "after", "plan": plan, "dataset": SEED, "credentials": CREDENTIALS,
        "order": "planned", "output": tmp_path / "run.jsonl",
    }
    result = start("run", options, cwd=tmp_path)
    assert result.exit_code == 2, result.explain()
    assert (result.failure["outcome"], result.failure["stage"]) == ("tool_error", "checking_inputs")
    assert "DELETE /v1/findings/{finding_id}" in result.failure["reason"]
