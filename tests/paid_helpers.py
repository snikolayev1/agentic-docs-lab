"""Shared by the tests of paid runs: a folder that paid runs accept, and stand-ins for the API.

Nothing here reaches the network or the project's own ledger: every root is a test's own folder.
"""

import json
from decimal import Decimal
from pathlib import Path

import spending

KEY = "sk-ant-paid-test-key-never-written"
SETTINGS = json.loads((Path(__file__).resolve().parents[1] / "agent" / "settings.json").read_text(encoding="utf-8"))


def enable(monkeypatch) -> None:
    """Turn paid execution on for one test. The committed values stay off; a test checks them."""
    monkeypatch.setattr(spending, "PAID_EXECUTION", True)
    monkeypatch.setattr(spending, "PROVIDER_LIMIT_DECISION", "tests: no provider limit")


def attest(root, settings=SETTINGS, checked_on=None) -> dict:
    table = spending.price_table(settings)
    return spending.check_prices(root, settings, spending.table_sha256(table), source="a test",
                                 checked_on=checked_on or spending.today().isoformat(), note="a test")


def make_paid_root(root: Path, *, allowance="0", key=KEY, prices_checked=True) -> Path:
    """A folder paid runs accept: .git, .env, agent/settings.json, a ledger, and a price check dated today."""
    root = Path(root)
    (root / ".git").mkdir(parents=True, exist_ok=True)
    if key is not None:
        (root / ".env").write_text(f"# test only\n{spending.KEY_NAME}={key}\n", encoding="utf-8")
    settings = root / "agent" / "settings.json"
    if not settings.exists():
        settings.parent.mkdir(parents=True, exist_ok=True)
        settings.write_text(json.dumps(SETTINGS, indent=2) + "\n", encoding="utf-8")
    spending.init(root, note="a test ledger", allowance=Decimal(allowance))
    if prices_checked:
        attest(root)
    return root


def answer(tokens_in=1000, tokens_out=200, model="claude-opus-5-5", stop="end_turn", **usage) -> dict:
    """A response as the tests' stand-in client gives it."""
    return {"model": model, "stop_reason": stop, "content": [{"type": "text", "text": "done"}],
            "usage": {"input_tokens": tokens_in, "output_tokens": tokens_out, "cache_creation_input_tokens": 0,
                      "cache_read_input_tokens": 0, **usage}}


class Scripted:
    """Stands in for the SDK client. Each step is a response, an exception, or a function of the request."""

    def __init__(self, *script):
        self.script = list(script)
        self.calls = []
        self.messages = self

    def create(self, **request):
        self.calls.append(request)
        if not self.script:
            raise AssertionError("more requests than the script has")
        step = self.script.pop(0)
        if callable(step):
            step = step(request)
        if isinstance(step, BaseException):
            raise step
        return step


class Meter(Scripted):
    """Answers every request with as many input tokens as its last message has characters, and no output."""

    def create(self, **request):
        self.calls.append(request)
        return answer(len(request["messages"][-1]["content"][0]["text"]), 0)


def request(text="hello", max_tokens=100, **extra) -> dict:
    return {"model": SETTINGS["model"], "max_tokens": max_tokens, "system": [{"type": "text", "text": "a test"}],
            "tools": [], "messages": [{"role": "user", "content": [{"type": "text", "text": text}]}], **extra}


def spend(session, cost) -> None:
    """Send one request whose estimate is exactly `cost` dollars: input tokens at $4 a million, through a Meter."""
    session.messages.create(**request("x" * int(Decimal(str(cost)) * 250_000), max_tokens=1))
