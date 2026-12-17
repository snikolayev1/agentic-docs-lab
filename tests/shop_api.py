"""The shop: a made-up API for the tests of the runner and the supervisor.

A test writes the shop into a version folder of its own, with the extra routes
it needs, and starts the runner or the supervisor on that folder. The base
shop has a list of items, one item, and changes to items. Each test file adds
routes for the behavior it checks: an error, a crash, a slow answer, a
credential echoed back.

Not a test module: pytest collects only files whose names start with test_.
"""

import json
import os
from pathlib import Path

SHOP_INIT = '''\
"""A made-up API for the tests."""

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

# The base app. A test appends its own routes to it.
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
'''

ITEMS = [
    {"id": "itm-1", "name": "kettle", "stock": 3},
    {"id": "itm-2", "name": "teapot", "stock": 0},
]

ITEM = "/items/{item_id}"

# The settings the runner needs. The supervisor's tests add the planner's and
# its own.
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


def write_json(path: Path, value) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2), encoding="utf-8")
    return path


def write_shop(
    tree: Path, *, routes: str = "", extra_fields: str = "", before_app: str = "",
    own_seed=None, committed: str | None = None,
) -> Path:
    """Write the shop into `tree`: its package under src/shop, and its seed data."""
    package = tree / "src" / "shop"
    (package / "data").mkdir(parents=True)
    (package / "__init__.py").write_text(SHOP_INIT, encoding="utf-8")
    (package / "store.py").write_text(SHOP_STORE.replace("# EXTRA FIELDS\n", extra_fields), encoding="utf-8")
    (package / "main.py").write_text(SHOP_MAIN.replace("# BEFORE APP\n", before_app) + routes, encoding="utf-8")
    write_json(package / "data" / "seed.json", {"items": ITEMS if own_seed is None else own_seed})
    if committed is not None:
        (tree / "openapi.json").write_text(committed, encoding="utf-8")
    return tree


def code_ran(tree: Path) -> bool:
    return (tree / "version-code-ran.txt").exists()


def child_environment(hash_seed: str = "0") -> dict:
    # Without PYTHONPATH, nothing outside the version folder can supply its modules.
    environment = {name: value for name, value in os.environ.items() if name.upper() != "PYTHONPATH"}
    return environment | {"PYTHONHASHSEED": hash_seed}
