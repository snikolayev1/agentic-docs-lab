"""Paid API calls: the switch, the lock, the spending ledger and the limit per run.

Every request to the Claude API goes through this module. Nothing else reads the
API key or makes an API client: a test checks both. A paid run happens only
inside `paid_run`, which

1. refuses unless paid execution is on: PAID_EXECUTION, and PROVIDER_LIMIT_DECISION,
   the owner's recorded decision about a spend limit on Anthropic's side. The owner
   changes both, in a commit of their own;
2. takes the project's spending lock, which the operating system releases when the
   process ends, however it ends;
3. admits the run only if its cap fits the project budget, the ledger is whole, every
   exported copy of the ledger agrees with it, no flagged run waits for a review, and
   the price table was checked against its source within 30 days;
4. before the first request, writes the run's reservation to the ledger and makes it
   durable; before every request, predicts the most it can cost and refuses to send
   it if that could take the run's estimate past its cap;
5. settles the run when it ends: the cost the API's usage gives, plus the predicted
   maximum of any request that was sent and never answered.

Three amounts are kept apart, as Decimal, never float:
    predicted maximum   before a request: the most it can cost by the price table, from
                        sizes this code measured itself
    estimated cost      after a response: the tokens the API reported, times the price table
    provider-billed     what Anthropic charges. Only the Console shows it; this code never knows it
The $2 limit per run is a limit on the estimate, enforced before each request. It is
not a limit on the bill. When a response shows that a prediction or the price table
was wrong, the run sends nothing more, and no paid run starts until the owner has
compared it with the Console and recorded a review.

The ledger, <root>/.git/agentic-docs-lab/spending/ledger.jsonl, holds one JSON entry a
line and is only ever appended to; `restore` alone replaces it, whole, after moving the
old one into archive/. A missing ledger never means nothing was spent: paid runs are
refused until `init` (once, at activation) or `restore`, and initialized.json beside the
ledger keeps init from starting again if the file goes missing. The $40 project
budget governs the paid runs made from activation on; Phase 3's spending is reported
apart and never entered in the ledger.

    python scripts/spending.py status
    python scripts/spending.py init --note TEXT [--unrecorded-allowance-usd X] [--replaces-missing-ledger ID]
    python scripts/spending.py check-prices
    python scripts/spending.py check-prices --table-sha256 H --source TEXT --checked-on YYYY-MM-DD --note TEXT
    python scripts/spending.py review --seq N --note TEXT
    python scripts/spending.py restore --from PATH --unrecorded-allowance-usd X --note TEXT
    python scripts/spending.py reconcile --copy PATH [--unrecorded-allowance-usd X] --note TEXT
    python scripts/spending.py repair-tail --note TEXT
    python scripts/spending.py set-aside --note TEXT

Every command takes the lock without waiting. `status`, and `check-prices` without
arguments, write nothing. Exit codes: 0 done; 1 the lock is held by another process;
2 refused.
"""

import argparse
import contextlib
import hashlib
import json
import os
import re
import secrets
import sys
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from decimal import Decimal
from importlib import metadata
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

# --- Policy. Each value changes only in a commit of the owner's, with a log entry that says why. ---

# The switch. Turned on by the owner on 2026-12-19 (IMPLEMENTATION_LOG.md, "paid execution turned on").
PAID_EXECUTION = True
# The owner's decision about a spend limit on Anthropic's side: which limit was set in the Console, or why none
# was. The project's ledger does not replace that limit, so paid execution needs the decision recorded here.
PROVIDER_LIMIT_DECISION = (
    "2026-12-19: the Anthropic organization has a $45 monthly spend limit, which the agentic-docs-lab workspace "
    "that holds this project's key inherits, and that workspace has a $30 spend notification. The project ledger's "
    "$40 budget, $16 holdout reserve and $2 run cap are separate, and apply to every run before a request is sent."
)
PROJECT_BUDGET_USD = Decimal("40.00")    # every paid run governed from activation: both splits and direct runs
HOLDOUT_RESERVE_USD = Decimal("16.00")   # provisional; only holdout runs may use it
RUN_LIMIT_USD = Decimal("2.00")          # the most a run's estimate may reach
PRICE_CHECK_MAX_AGE_DAYS = 30
MAX_OUTPUT_TOKENS = 16000                # the most max_tokens a request may set
ALLOWANCE_TOKENS = 1000                  # added to every input bound, for the API's own formatting
# Spent in Phase 3, before the ledger existed. Reported apart; never entered in the ledger.
HISTORICAL_PHASE_3_USD = Decimal("0.678424")

KEY_NAME = "ANTHROPIC_API_KEY"
FORMAT = 1
SPLITS = ("development", "holdout", "demo")  # demo: scripts/investigate.py run directly, or by run_cases.py
PRICE_KINDS = ("input", "output", "cache_write", "cache_read")
MILLION = Decimal(1_000_000)
# What a request may set. Anything else (another speed or service tier, thinking settings, a beta) is refused,
# because the price table or the bound would not cover it.
REQUEST_KEYS = {"model", "max_tokens", "system", "tools", "messages", "output_config", "cache_control"}
UNPRICED_BLOCKS = {"image", "document", "search_result", "container_upload"}
# Usage the price table covers. Any other value is a pricing problem.
STANDARD_USAGE = {"service_tier": (None, "standard"), "speed": (None, "standard"), "inference_geo": (None, "global")}
MARKER = b"\t#damaged"  # ends a damaged line before a repair: a valid entry always ends with "}"


class Refused(Exception):
    """Refused before anything was sent or written."""


class Busy(Refused):
    """Another process holds the spending lock."""


class NotAdmitted(Refused):
    """A paid run may not start now. `budget` is True when the reason is money."""

    def __init__(self, message: str, budget: bool = False):
        super().__init__(message)
        self.budget = budget


class NotSent(Exception):
    """The limiter refused a request. It was not sent, so it cost nothing."""


class OverRunLimit(NotSent):
    """The request could take the run's estimate past its cap."""


class GateFault(NotSent):
    """The request cannot be bounded, priced or recorded, so it was not sent."""


class SettleFailed(Exception):
    """The settlement could not be written. The ledger keeps the run open, counted at its cap."""


# --- Amounts -------------------------------------------------------------------------------------

AMOUNT = re.compile(r"\d{1,6}(\.\d{1,18})?")


def usd(value: Decimal) -> str:
    """An amount as the ledger writes it: plain digits, exact."""
    return format(value, "f")


def shown(value: Decimal) -> str:
    """An amount for a message: cents at least, and every digit it has."""
    exact = value.normalize()
    return format(exact, "f") if exact.as_tuple().exponent < -2 else f"{value:.2f}"


def amount(text) -> Decimal:
    if not isinstance(text, str) or not AMOUNT.fullmatch(text):
        raise ValueError(f"not an amount in dollars: {text!r}")
    return Decimal(text)


def decimal(value) -> Decimal:
    """A number from a settings file, exactly: 0.2 becomes 0.2, not the float nearest to it."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise Refused(f"not a number: {value!r}")
    number = Decimal(repr(value) if isinstance(value, float) else value)
    if not number.is_finite():
        raise Refused(f"not a finite number: {value!r}")
    return number


def run_cap(value) -> Decimal:
    message = f"a paid run's cap must be above $0 and at most ${shown(RUN_LIMIT_USD)}, not {value!r}"
    try:
        cap = decimal(value)
    except Refused:
        raise Refused(message) from None
    if not Decimal(0) < cap <= RUN_LIMIT_USD:
        raise Refused(message)
    return cap


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def today() -> date:
    return datetime.now(timezone.utc).date()


def canonical(entry: dict) -> bytes:
    """The only spelling of an entry: one line, keys sorted, ASCII. A valid line always ends with '}'."""
    return json.dumps(entry, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("ascii")


# --- Prices and usage ------------------------------------------------------------------------------


def price_table(settings: dict) -> dict:
    """The model and its prices per million tokens, exactly. Refused if the settings cannot price a run."""
    model, prices = settings.get("model"), settings.get("prices_usd_per_million_tokens")
    if not isinstance(model, str) or not model or not isinstance(prices, dict) or set(prices) != set(PRICE_KINDS):
        raise Refused("the settings do not price their model: they need the model, and prices for exactly input, "
                      "output, cache_write and cache_read")
    exact = {kind: decimal(prices[kind]) for kind in PRICE_KINDS}
    if any(price < 0 for price in exact.values()):
        raise Refused("a price cannot be negative")
    return {"model": model, "prices": exact}


def table_sha256(table: dict) -> str:
    return sha256(canonical({"model": table["model"],
                             "prices": {kind: usd(price) for kind, price in table["prices"].items()}}))


def _get(item, name):
    """A field of an SDK object, or of a dict (the tests' stand-ins use dicts)."""
    if item is None:
        return None
    if isinstance(item, dict):
        return item.get(name)
    return getattr(item, name, None)


def counts(usage) -> dict:
    """The four token counts the price table covers, from the usage the API reported."""
    if usage is None:
        raise ValueError("the response reported no usage")
    names = {"input": "input_tokens", "output": "output_tokens", "cache_write": "cache_creation_input_tokens",
             "cache_read": "cache_read_input_tokens"}
    found = {}
    for kind, name in names.items():
        value = _get(usage, name)
        if value is None and kind in ("cache_write", "cache_read"):
            value = 0
        if type(value) is not int or value < 0:
            raise ValueError(f"{name} is {value!r}")
        found[kind] = value
    return found


def estimated_cost(tokens: dict, prices: dict) -> Decimal:
    """Tokens times the price table: exact, in dollars."""
    return sum((Decimal(tokens[kind]) * prices[kind] for kind in PRICE_KINDS), Decimal(0)) / MILLION


# --- The switch, the key and the client ----------------------------------------------------------------


def gate() -> None:
    """Refuse unless paid execution is on. Called before the key is read and before the lock is taken."""
    if not PAID_EXECUTION:
        raise Refused("paid execution is off (PAID_EXECUTION in scripts/spending.py), so nothing is sent to the "
                      "Claude API. The owner turns it on in a commit of their own")
    if not PROVIDER_LIMIT_DECISION.strip():
        raise Refused("paid execution needs PROVIDER_LIMIT_DECISION in scripts/spending.py: the owner's recorded "
                      "decision about a spend limit on Anthropic's side, which this project's ledger does not replace")


def _read_key(root) -> str | None:
    """The key from <root>/.env (KEY=VALUE lines). It is never printed, written or recorded."""
    path = Path(root) / ".env"
    if not path.is_file():
        return None
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        name, value = line.split("=", 1)
        if name.strip().removeprefix("export ").strip() == KEY_NAME:
            return value.strip().strip("'\"") or None
    return None


def _sdk_client(key: str, settings: dict, http_client=None):
    """The SDK client. It never retries on its own: a retry is a request the limiter would never see."""
    import anthropic

    options = {"api_key": key, "max_retries": 0, "timeout": settings["request_timeout_seconds"]}
    if http_client is not None:  # tests only: a mock transport, so nothing leaves the machine
        options["http_client"] = http_client
    return anthropic.Anthropic(**options)


def sdk_version() -> str | None:
    try:
        return metadata.version("anthropic")
    except metadata.PackageNotFoundError:
        return None


# --- The lock ---------------------------------------------------------------------------------------------

_held: dict = {}  # lock file -> [descriptor, depth]: one operating-system lock a process, however deeply nested


def spending_dir(root) -> Path:
    git_folder = Path(root) / ".git"
    if not git_folder.is_dir():
        raise Refused(".git is not a folder here. The spending ledger and its lock live in the project's own .git "
                      "folder, so paid runs and spending commands need a normal clone of the project")
    return git_folder / "agentic-docs-lab" / "spending"


def ledger_path(root) -> Path:
    return spending_dir(root) / "ledger.jsonl"


def lock_kind() -> str:
    return "msvcrt" if os.name == "nt" else "flock"


@contextlib.contextmanager
def locked(root):
    """Hold the project's spending lock. It never waits: Busy if another process holds it.

    The operating system releases it when the process ends, however it ends, so a crash never leaves it held.
    Its descriptor is not inherited by child processes. Within one process it is taken once, however deeply nested.
    """
    folder = spending_dir(root)
    path = folder / "spending.lock"
    key = os.path.normcase(os.path.abspath(path))
    entry = _held.get(key)
    if entry is not None:
        entry[1] += 1
        try:
            yield
        finally:
            entry[1] -= 1
        return
    folder.mkdir(parents=True, exist_ok=True)
    descriptor = _take(path)
    _held[key] = [descriptor, 1]
    try:
        yield
    finally:
        del _held[key]
        _release(descriptor)


BUSY = ("another process holds the spending lock: an evaluation, a paid run or a spending command is running. "
        "Wait for it to end. The lock is released when that process ends, however it ends")


def _take(path: Path) -> int:
    descriptor = os.open(path, os.O_RDWR | os.O_CREAT | getattr(os, "O_BINARY", 0), 0o600)
    try:
        if os.name == "nt":
            import msvcrt

            msvcrt.locking(descriptor, msvcrt.LK_NBLCK, 1)  # byte 0; the file itself is never written
        else:
            import fcntl

            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if os.fstat(descriptor).st_ino != os.stat(path).st_ino:  # replaced after it was opened
                raise OSError("the lock file was replaced")
    except OSError:
        os.close(descriptor)
        raise Busy(BUSY) from None
    return descriptor


def _release(descriptor: int) -> None:
    try:
        if os.name == "nt":
            import msvcrt

            os.lseek(descriptor, 0, os.SEEK_SET)
            msvcrt.locking(descriptor, msvcrt.LK_UNLCK, 1)
    finally:
        os.close(descriptor)  # closing releases a flock too


# --- Reading the ledger -----------------------------------------------------------------------------------


def _text(value) -> bool:
    return isinstance(value, str) and len(value) <= 4000


def _count(value) -> bool:
    return type(value) is int and value >= 0


def _flag(value) -> bool:
    return type(value) is bool


def _amount(value) -> bool:
    return isinstance(value, str) and AMOUNT.fullmatch(value) is not None


def _hex(size: int):
    pattern = re.compile(f"[0-9a-f]{{{size}}}")
    return lambda value: isinstance(value, str) and pattern.fullmatch(value) is not None


def _date(value) -> bool:
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        return False
    try:
        date.fromisoformat(value)
    except ValueError:
        return False
    return True


def _one_of(*values):
    return lambda value: isinstance(value, str) and value in values


def _texts(value) -> bool:
    return isinstance(value, list) and len(value) <= 50 and all(_text(item) for item in value)


def _shape(**checks):
    return lambda value: (isinstance(value, dict) and set(value) == set(checks)
                          and all(check(value[name]) for name, check in checks.items()))


def _maybe(check):
    return lambda value: value is None or check(value)


RUN_KEY = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/:-]{0,199}")
AT = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z")
SHA = _hex(64)
LEDGER_ID = _hex(32)
def _run_keys(value) -> bool:
    return (isinstance(value, list) and len(set(value)) == len(value)
            and all(isinstance(item, str) and RUN_KEY.fullmatch(item) for item in value))


SOURCE = _shape(ledger_id=LEDGER_ID, head_seq=_count, length=_count, used_length=_count, sha256=SHA, path=_text)
COMMON = {"format", "seq", "at", "event"}
FIELDS = {
    "open": {"ledger_id": LEDGER_ID, "note": _text, "unrecorded_allowance_usd": _amount},
    "reserve": {"run": lambda value: isinstance(value, str) and RUN_KEY.fullmatch(value) is not None,
                "split": _one_of(*SPLITS), "purpose": _text, "cap_usd": _amount,
                "policy": _shape(budget_usd=_amount, holdout_reserve_usd=_amount, run_limit_usd=_amount),
                "pricing": _shape(model=_text, table_sha256=SHA)},
    "settle": {"run": _text, "reserve_seq": _count, "requests_sent": _count, "requests_answered": _count,
               "estimated_cost_usd": _amount, "unanswered_predicted_usd": _amount, "counted_usd": _amount,
               "prediction_exceeded": _flag, "pricing_problem": _flag,
               "ended": _one_of("normally", "interrupted", "error"), "problems": _texts},
    "prices_checked": {"model": _text, "table_sha256": SHA, "prices": _shape(**{kind: _amount for kind in PRICE_KINDS}),
                       "source": _text, "source_date": _maybe(_date), "checked_on": _date, "note": _text},
    "reviewed": {"flag_seq": _count, "note": _text},
    "restored": {"source": SOURCE, "unrecorded_allowance_usd": _amount, "appended_lines": _count, "note": _text},
    "reconciled": {"copy": SOURCE, "carried_allowance_usd": _amount, "unrecorded_allowance_usd": _amount,
                   "copy_flags": _texts, "copy_runs": _run_keys, "note": _text},
    "repaired": {"void": _shape(offset=_count, length=_count, sha256=SHA), "note": _text},
}


def _entry(raw: bytes, seq: int) -> dict | None:
    """The entry on one line, or None unless the line is exactly a valid entry numbered `seq`."""
    try:
        entry = json.loads(raw.decode("ascii"))
    except (UnicodeDecodeError, ValueError):
        return None
    if not isinstance(entry, dict) or canonical(entry) != raw:
        return None
    kind = entry.get("event")
    checks = FIELDS.get(kind) if isinstance(kind, str) else None
    if (checks is None or set(entry) != COMMON | set(checks)
            or type(entry["format"]) is not int or entry["format"] != FORMAT
            or type(entry["seq"]) is not int or entry["seq"] != seq
            or not isinstance(entry["at"], str) or not AT.fullmatch(entry["at"])):
        return None
    return entry if all(check(entry[name]) for name, check in checks.items()) else None


class State:
    """What the valid entries add up to."""

    def __init__(self):
        self.ledger_id = None
        self.runs = {}  # run key -> {"split", "cap", "reserve_seq", "settle": the settle entry or None}
        self.consumed = {}  # run key -> seq of the reconciled entry: a run of another history, counted, never repeated
        self.allowance = Decimal(0)  # spending known to have happened outside the ledger's runs
        self.flags = {}  # seq of a flagged entry -> what it flags
        self.reviewed = set()
        self.prices = []  # prices_checked entries

    def apply(self, entry: dict) -> str | None:
        """Add one entry. Returns what makes it inconsistent with the entries before it, or None."""
        kind, seq = entry["event"], entry["seq"]
        if (kind == "open") != (seq == 1):
            return "the first entry, and only the first, opens the ledger"
        if kind == "open":
            self.ledger_id = entry["ledger_id"]
            self.allowance += amount(entry["unrecorded_allowance_usd"])
        elif kind == "reserve":
            if entry["run"] in self.runs or entry["run"] in self.consumed:
                return f"run {entry['run']} is reserved twice"
            self.runs[entry["run"]] = {"split": entry["split"], "cap": amount(entry["cap_usd"]),
                                       "reserve_seq": seq, "settle": None}
        elif kind == "settle":
            run = self.runs.get(entry["run"])
            if run is None or run["settle"] is not None or run["reserve_seq"] != entry["reserve_seq"]:
                return f"the settlement of {entry['run']} matches no open reservation"
            if entry["requests_answered"] > entry["requests_sent"]:
                return "more requests answered than sent"
            spent = amount(entry["estimated_cost_usd"]) + amount(entry["unanswered_predicted_usd"])
            expected = max(spent, run["cap"]) if entry["pricing_problem"] else spent
            if amount(entry["counted_usd"]) != expected:
                return f"the amount counted for {entry['run']} is not what its estimate gives"
            run["settle"] = entry
            if entry["prediction_exceeded"] or entry["pricing_problem"]:
                self.flags[seq] = f"run {entry['run']}"
        elif kind == "reviewed":
            if entry["flag_seq"] not in self.flags or entry["flag_seq"] in self.reviewed:
                return f"entry {entry['flag_seq']} is not a flag waiting for review"
            self.reviewed.add(entry["flag_seq"])
        elif kind == "prices_checked":
            self.prices.append(entry)
        elif kind == "restored":
            self.allowance += amount(entry["unrecorded_allowance_usd"])
        elif kind == "reconciled":
            for key in entry["copy_runs"]:
                if key in self.runs or key in self.consumed:
                    return f"run {key} of the reconciled copy is already recorded"
                self.consumed[key] = seq
            self.allowance += amount(entry["carried_allowance_usd"]) + amount(entry["unrecorded_allowance_usd"])
            if entry["copy_flags"]:
                self.flags[seq] = "the flagged runs of a reconciled copy: " + ", ".join(entry["copy_flags"])
        return None

    @staticmethod
    def counted(run: dict) -> Decimal:
        """A settled run counts what its settlement says; an open one counts its whole cap."""
        return amount(run["settle"]["counted_usd"]) if run["settle"] else run["cap"]

    def total(self) -> Decimal:
        return sum((self.counted(run) for run in self.runs.values()), Decimal(0)) + self.allowance

    def outside_holdout(self) -> Decimal:
        """Every run but the holdout ones, and every allowance: unknown spending is never assumed to be holdout."""
        return sum((self.counted(run) for run in self.runs.values() if run["split"] != "holdout"),
                   Decimal(0)) + self.allowance

    def open_runs(self) -> list:
        return [key for key, run in self.runs.items() if run["settle"] is None]

    def unreviewed(self) -> list:
        return [seq for seq in self.flags if seq not in self.reviewed]


@dataclass
class Ledger:
    data: bytes
    entries: list = field(default_factory=list)
    ends: list = field(default_factory=list)  # where each valid entry's line ends, in bytes
    damage: tuple | None = None  # (offset, length) of damaged bytes at the end
    fatal: str | None = None  # damage or an inconsistency that repair-tail cannot fix
    state: State = field(default_factory=State)

    @property
    def head(self) -> int:
        return len(self.entries)

    @property
    def whole(self) -> int:
        """The length of the valid part: up to the end of the last valid entry."""
        return self.ends[-1] if self.ends else 0


def void(data: bytes, start: int, end: int) -> dict:
    return {"offset": start, "length": end - start, "sha256": sha256(data[start:end])}


def parse(data: bytes) -> Ledger:
    """Check every line. A damaged region is voided only by the `repaired` entry right after it; damage before
    any other valid entry is fatal. Damage at the very end is reported for repair-tail. Bytes are never dropped.

    An interrupted append leaves only the start of one line, with no newline: each append is one line, checked
    before it is written. So a damaged line that ends in a newline can only be one that repair-tail ended with its
    marker. Any other is a change inside the ledger, and fatal: read as the remains of an interrupted write, it and
    every entry after it would be voided by a repair, and spending already recorded would stop being counted."""
    ledger = Ledger(data)
    damage_start, position = None, 0
    *lines, tail = data.split(b"\n")
    for raw in lines:
        start, position = position, position + len(raw) + 1
        entry = _entry(raw, ledger.head + 1)
        if entry is None:
            if not raw.endswith(MARKER):
                ledger.fatal = (f"the line at byte {start} is damaged but ends with a newline, so it is not the "
                                "remains of an interrupted write: the ledger was changed inside")
                return ledger
            if damage_start is None:
                damage_start = start
            continue
        if damage_start is not None:
            if entry["event"] != "repaired" or entry["void"] != void(data, damage_start, start):
                ledger.fatal = f"valid entries follow damaged bytes at byte {damage_start}, so the damage is not at the end"
                return ledger
            damage_start = None
        elif entry["event"] == "repaired":
            ledger.fatal = f"entry {entry['seq']} voids damage that is not there"
            return ledger
        problem = ledger.state.apply(entry)
        if problem:
            ledger.fatal = f"entry {entry['seq']}: {problem}"
            return ledger
        ledger.entries.append(entry)
        ledger.ends.append(position)
    if tail and damage_start is None:
        damage_start = position
    if not ledger.entries:
        ledger.fatal = "it holds no valid first entry"
    elif damage_start is not None:
        ledger.damage = (damage_start, len(data) - damage_start)
    return ledger


def read_ledger(root) -> Ledger | None:
    """The ledger as it is on disk, or None if there is none. Reading never changes it."""
    try:
        data = ledger_path(root).read_bytes()
    except FileNotFoundError:
        return None
    return parse(data)


def trouble(ledger: Ledger) -> str | None:
    if ledger.fatal:
        return (f"the ledger is damaged: {ledger.fatal}. Nothing was changed. Run `python scripts/spending.py "
                "set-aside --note ...`, then `restore` from the newest exported copy, with an allowance for what it lacks")
    if ledger.damage:
        return (f"the ledger ends with {ledger.damage[1]} damaged bytes, the remains of an interrupted write. Run "
                "`python scripts/spending.py repair-tail --note ...`: it voids them and removes nothing")
    return None


# --- Writing the ledger -------------------------------------------------------------------------------

_write = os.write  # replaced by the failure tests
_fsync = os.fsync


def _fault(point: str) -> None:
    """A named point in a durable write or a paid run. The failure tests replace this to stop the process there."""


def _write_all(descriptor: int, data: bytes) -> None:
    """Write every byte: a short write is continued, and a write that makes no progress is an error."""
    view, done = memoryview(data), 0
    while done < len(data):
        count = _write(descriptor, view[done:])
        if not count:
            raise OSError("a write to the ledger made no progress")
        done += count


def _append(root, data: bytes, point: str) -> None:
    """Append whole lines to the ledger. Returns only once every byte is written and flushed to the disk.

    Binary mode, so no newline is translated: the bytes on disk are the bytes checked. Never creates the file."""
    descriptor = os.open(ledger_path(root), os.O_WRONLY | os.O_APPEND | getattr(os, "O_BINARY", 0))
    try:
        _write_all(descriptor, data)
        _fault(f"{point}:written")
        _fsync(descriptor)
        _fault(f"{point}:durable")
    finally:
        os.close(descriptor)


def append(root, ledger: Ledger, kind: str, point: str, **fields) -> dict:
    """Add one entry to a whole ledger. The caller holds the lock and read `ledger` under it."""
    entry = {"format": FORMAT, "seq": ledger.head + 1, "at": now(), "event": kind, **fields}
    line = canonical(entry) + b"\n"
    after = parse(ledger.data + line)
    if after.fatal or after.damage or after.head != ledger.head + 1:
        raise Refused(f"internal error: the {kind} entry would not read back ({after.fatal or 'damaged'}), so it was "
                      "not written")
    _append(root, line, point)
    return entry


def _move_new(source: Path, target: Path) -> None:
    """Rename `source` to `target`, which must not exist: an existing ledger is never replaced."""
    if os.name == "nt":
        import ctypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.MoveFileExW.argtypes = (ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.c_uint32)
        kernel32.MoveFileExW.restype = ctypes.c_int
        if not kernel32.MoveFileExW(str(source), str(target), 0x8):  # MOVEFILE_WRITE_THROUGH, never replacing
            raise ctypes.WinError(ctypes.get_last_error())
    else:
        os.link(source, target)  # refuses an existing target
        os.unlink(source)


def _flush_folder(folder: Path) -> None:
    """Make a new or renamed name in `folder` durable."""
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateFileW.argtypes = (wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
                                         wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE)
        kernel32.CreateFileW.restype = wintypes.HANDLE
        kernel32.FlushFileBuffers.argtypes = (wintypes.HANDLE,)
        kernel32.FlushFileBuffers.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
        kernel32.CloseHandle.restype = wintypes.BOOL
        # Read and write access (a read-only handle cannot be flushed), every sharing mode, an existing folder.
        handle = kernel32.CreateFileW(str(folder), 0x80000000 | 0x40000000, 0x7, None, 3, 0x02000000, None)
        if handle is None or handle == ctypes.c_void_p(-1).value:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            if not kernel32.FlushFileBuffers(handle):
                raise ctypes.WinError(ctypes.get_last_error())
        finally:
            kernel32.CloseHandle(handle)
    else:
        descriptor = os.open(folder, os.O_RDONLY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)


def marker_path(root) -> Path:
    return spending_dir(root) / "initialized.json"


def read_marker(root) -> list | None:
    """The identities of every ledger created here, or None when none ever was. Raises Refused when the marker
    cannot be read: an unreadable marker never counts as no marker."""
    try:
        value = json.loads(marker_path(root).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        value = None
    if not (isinstance(value, dict) and isinstance(value.get("ledger_ids"), list)
            and value["ledger_ids"] and all(isinstance(item, str) and LEDGER_ID(item) for item in value["ledger_ids"])):
        raise Refused(f"{marker_path(root).name} in the spending folder cannot be read. It records that a ledger was "
                      "created here; restore it from Git's folder backup or ask for help, and never delete it")
    return value["ledger_ids"]


def _mark(root, ledger_id: str) -> None:
    """Record, durably, that a ledger with this identity exists here: init then never starts from zero if the
    ledger file goes missing. Replaced whole, by a flushed temporary file; an unreadable marker is left as it is."""
    try:
        known = read_marker(root) or []
    except Refused:
        return
    if ledger_id in known:
        return
    folder = spending_dir(root)
    temporary = folder / f"initialized.{secrets.token_hex(4)}.writing"
    content = (json.dumps({"ledger_ids": [*known, ledger_id]}, indent=2) + "\n").encode()
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o600)
    try:
        _write_all(descriptor, content)
        _fsync(descriptor)
    finally:
        os.close(descriptor)
    os.replace(temporary, marker_path(root))
    _flush_folder(folder)


def _create(root, data: bytes) -> None:
    """Create the ledger whole or not at all: init, and restore when no ledger exists, are the only creators.

    A temporary file is written and flushed, read back, then renamed to a name that must not exist, and the folder
    is flushed so the new name survives a power cut. A temporary file left by a crash is archived, never deleted."""
    folder = spending_dir(root)
    after = parse(data)
    if after.fatal or after.damage:
        raise Refused("internal error: the new ledger would not read back, so it was not created")
    temporary = folder / f"ledger.{secrets.token_hex(4)}.creating"
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o600)
    try:
        _write_all(descriptor, data)
        _fsync(descriptor)
    finally:
        os.close(descriptor)
    if temporary.read_bytes() != data:
        raise OSError("the new ledger did not read back")
    _fault("create:written")
    _mark(root, after.state.ledger_id)  # before the ledger appears: there is never a ledger the marker does not know
    _fault("create:marked")
    _move_new(temporary, folder / "ledger.jsonl")
    _fault("create:moved")
    _flush_folder(folder)
    if ledger_path(root).read_bytes() != data:
        raise OSError("the new ledger did not read back")


def _stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-" + secrets.token_hex(3)


def _archive(root, path: Path, name: str) -> Path:
    archive = spending_dir(root) / "archive"
    archive.mkdir(exist_ok=True)
    target = archive / name
    _move_new(path, target)
    _flush_folder(archive)
    _flush_folder(path.parent)
    return target


def _archive_leftovers(root) -> list[str]:
    """Move the temporary files of interrupted creations into archive/. Evidence is kept, never deleted."""
    moved = []
    for path in sorted(spending_dir(root).glob("*.creating")):
        moved.append(_archive(root, path, f"{path.stem}-{_stamp()}.creating").name)
    return moved


def _shown(root, path: Path) -> str:
    """A path as the ledger records it: relative to the project, or only its name. Never the machine's own path."""
    path = Path(path).resolve()
    try:
        return path.relative_to(Path(root).resolve()).as_posix()
    except ValueError:
        return path.name


# --- Exported copies ------------------------------------------------------------------------------------

DESCRIBED = ("ledger_id", "head_seq", "length", "sha256")


def describe(data: bytes) -> dict:
    parsed = parse(data)
    return {"ledger_id": parsed.state.ledger_id, "head_seq": parsed.head, "length": len(data), "sha256": sha256(data)}


def _read_meta(path: Path):
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def copy_states(root, ledger: Ledger) -> list[tuple[str, str | None]]:
    """Each exported copy of the ledger in the working tree, and what is wrong with it (None: nothing)."""
    reconciled = {entry["copy"]["sha256"] for entry in ledger.entries if entry["event"] == "reconciled"}
    found = []
    for path in sorted(Path(root).glob("results/*/*/spending.jsonl")):
        name = path.relative_to(root).as_posix()
        data = path.read_bytes()
        meta = _read_meta(path.with_name("spending.json"))
        if meta is not None and {key: meta.get(key) for key in DESCRIBED} != describe(data):
            found.append((name, f"the exported copy {name} does not match the spending.json beside it: restore both "
                                "from Git, then try again"))
        elif sha256(data) in reconciled or ledger.data.startswith(data):
            found.append((name, None))
        elif data.startswith(ledger.data):
            found.append((name, f"the ledger is older than its exported copy {name}, which holds later entries. Run "
                                f"`python scripts/spending.py restore --from {name} --unrecorded-allowance-usd X "
                                "--note ...`, with X what the Console shows was spent beyond the copy"))
        else:
            found.append((name, f"the ledger and its exported copy {name} hold different histories. Run "
                                f"`python scripts/spending.py reconcile --copy {name} --note ...`: every run of both "
                                "is then counted"))
    return found


def copy_ledger(root, folder: Path) -> dict | None:
    """Write a copy of the ledger, and what identifies it, into `folder`. None when there is no ledger."""
    with locked(root):
        ledger = read_ledger(root)
        if ledger is None:
            return None
        problem = trouble(ledger)
        if problem:
            raise Refused(problem)
        (Path(folder) / "spending.jsonl").write_bytes(ledger.data)
        meta = {"type": "spending_ledger_copy", **describe(ledger.data), "exported_at": now()}
        (Path(folder) / "spending.json").write_text(json.dumps(meta, indent=2, sort_keys=True) + "\n",
                                                    encoding="utf-8", newline="\n")
        return meta


# --- Admission -----------------------------------------------------------------------------------------


def flag_problem(ledger: Ledger) -> str | None:
    waiting = ledger.state.unreviewed()
    if not waiting:
        return None
    seq = waiting[0]
    return (f"entry {seq} flags {ledger.state.flags[seq]}: a response did not match its prediction or the price "
            "table, so the limiter could not bound it. Compare the run with the Console, then record your review: "
            f"`python scripts/spending.py review --seq {seq} --note ...`")


def price_problem(ledger: Ledger, table: dict) -> str | None:
    digest = table_sha256(table)
    days = [(today() - date.fromisoformat(entry["checked_on"])).days for entry in ledger.state.prices
            if entry["model"] == table["model"] and entry["table_sha256"] == digest]
    if any(0 <= age <= PRICE_CHECK_MAX_AGE_DAYS for age in days):
        return None
    if not days:
        return (f"the prices of {table['model']} in the settings (table {digest[:12]}) were never checked against "
                "their source. Run `python scripts/spending.py check-prices` and follow it")
    return (f"no check of the prices of {table['model']} is dated within the last {PRICE_CHECK_MAX_AGE_DAYS} days "
            "(and none may be dated in the future). Check them again: `python scripts/spending.py check-prices`")


def admit(root, split: str, settings: dict, ledger: Ledger | None = None) -> None:
    """Raise NotAdmitted unless a paid run in `split` under `settings` may start now. The caller holds the lock."""
    gate()
    if split not in SPLITS:
        raise NotAdmitted(f"unknown split {split!r}: a paid run is development, holdout or demo")
    table, cap = price_table(settings), run_cap(settings.get("max_cost_usd"))
    if ledger is None:
        ledger = read_ledger(root)
    if ledger is None:
        raise NotAdmitted("there is no spending ledger, and a missing ledger never means that nothing was spent. On "
                          "first activation run `python scripts/spending.py init --note ...`. If a ledger existed, "
                          "`python scripts/spending.py status` lists the copies and the ledgers in archive/ to restore "
                          "it from, including one an interrupted restore moved there")
    for problem in (trouble(ledger), *(problem for _, problem in copy_states(root, ledger)), flag_problem(ledger),
                    price_problem(ledger, table)):
        if problem:
            raise NotAdmitted(problem)
    state = ledger.state
    total = state.total()
    if total + cap > PROJECT_BUDGET_USD:
        raise NotAdmitted(f"the ledger counts ${shown(total)}, and a run may count up to its ${shown(cap)} cap, which "
                          f"could pass the ${shown(PROJECT_BUDGET_USD)} project budget", budget=True)
    if split != "holdout":
        used, limit = state.outside_holdout(), PROJECT_BUDGET_USD - HOLDOUT_RESERVE_USD
        if used + cap > limit:
            raise NotAdmitted(f"outside the holdout split the ledger counts ${shown(used)}, and a run may count up to "
                              f"its ${shown(cap)} cap, which could pass the ${shown(limit)} of the project budget "
                              f"that the ${shown(HOLDOUT_RESERVE_USD)} holdout reserve leaves", budget=True)


def preflight(root, split: str, settings: dict) -> None:
    """Everything paid_run checks before it can send anything: the switch, the ledger, the budget and the key."""
    gate()
    with locked(root):
        admit(root, split, settings)
        if not _read_key(root):
            raise Refused(f"no {KEY_NAME} in .env: put your key there (see .env.example)")


# --- A paid run ------------------------------------------------------------------------------------------


@contextlib.contextmanager
def paid_run(root, run: str, split: str, purpose: str, settings: dict, client=None):
    """A paid run. Yields the Session through which every request of the run is sent, and settles the run at the end.

    `client` replaces the SDK client, in tests only: it must answer `client.messages.create(**request)`.
    """
    gate()
    with locked(root):
        admit(root, split, settings)
        key = _read_key(root)
        if not key:
            raise Refused(f"no {KEY_NAME} in .env: put your key there (see .env.example)")
        session = Session(root, run, split, purpose, settings,
                          client if client is not None else _sdk_client(key, settings), (key,))
        try:
            yield session
        except BaseException as error:
            try:
                session.settle("error" if isinstance(error, Exception) else "interrupted")
            except Exception as failure:  # the run stays open at its cap; the original error is the one to report
                print(f"spending: the settlement of {run} could not be written ({type(failure).__name__}). The ledger "
                      "keeps the run open, counted at its cap", file=sys.stderr)
            raise
        session.settle("normally")


def _measured(value) -> bytes:
    """`value` as JSON bytes. Counting one token a byte bounds content this code built itself."""
    _check_content(value)
    try:
        return json.dumps(value, ensure_ascii=True, sort_keys=True).encode("ascii")
    except (TypeError, ValueError) as error:
        raise GateFault(f"the request holds content that cannot be measured ({type(error).__name__}), so it was "
                        "not sent") from None


def _check_content(value) -> None:
    if isinstance(value, dict):
        kind = value.get("type")
        if isinstance(kind, str) and kind in UNPRICED_BLOCKS:
            raise GateFault(f"the request holds a {kind} block, which the bound does not cover, so it was not sent")
        if "cache_control" in value and value["cache_control"] not in (None, {"type": "ephemeral"}):
            raise GateFault("only the 5-minute cache is in the price table, so the request was not sent")
        for item in value.values():
            _check_content(item)
    elif isinstance(value, list):
        for item in value:
            _check_content(item)


def _same_blocks(sent, received) -> bool:
    sent, received = list(sent or []), list(received or [])
    return len(sent) == len(received) and all(a is b for a, b in zip(sent, received))


class Session:
    """What a paid method calls in place of the API client: `session.messages.create(**request)`."""

    def __init__(self, root, run: str, split: str, purpose: str, settings: dict, client, secrets_held=()):
        if not isinstance(run, str) or not RUN_KEY.fullmatch(run):
            raise Refused(f"not a usable run key: {run!r}")
        self.root, self.run, self.split, self.purpose = Path(root), run, split, purpose
        self.settings, self.client, self.secrets = settings, client, tuple(secrets_held)
        self.table, self.cap = price_table(settings), run_cap(settings.get("max_cost_usd"))
        self.messages = self
        self.sent = self.answered = 0
        self.estimated = Decimal(0)  # from the usage the API reported
        self.unanswered = Decimal(0)  # the predicted maximum of requests sent and never answered
        self.prediction_exceeded = self.pricing_problem = False
        self.problems = []
        self.stopped = None  # why nothing more may be sent
        self.ledger_id = self.reserve_seq = self.settle_seq = self.counted = None
        self.fixed = None  # the system prompt, tools and options of the first request, as measured
        self.previous = None  # (messages, response, input + output tokens) of the last request answered
        self.last_request = None

    def create(self, **request):
        if self.stopped:
            raise GateFault(self.stopped)
        bound, max_tokens, fixed = self._bound(request)
        prices = self.table["prices"]
        predicted = (bound * max(prices["input"], prices["cache_write"], prices["cache_read"])
                     + max_tokens * prices["output"]) / MILLION
        left = self.cap - self.estimated - self.unanswered
        if predicted > left:
            raise OverRunLimit(f"the next request could cost up to ${shown(predicted)} by the price table, and the run "
                               f"has ${shown(left)} left of its ${shown(self.cap)} cap, so it was not sent")
        self._reserve()  # durable before anything is sent
        self.last_request = {"input_bound_tokens": bound, "max_tokens": max_tokens, "predicted_max_usd": usd(predicted)}
        self.sent += 1
        _fault("request:sending")
        try:
            response = self.client.messages.create(**request)
        except BaseException:
            # It may have been sent and charged: count its predicted maximum, and send nothing more. A retry after
            # an ambiguous failure could pay twice, so the run never retries on its own.
            self.unanswered += predicted
            self.stopped = "a request failed after it may have been sent, so nothing more is sent in this run"
            raise
        self.answered += 1
        self.fixed = fixed
        self._observe(response, bound, max_tokens, predicted, request["messages"])
        return response

    def _bound(self, request: dict) -> tuple[int, int, bytes]:
        """The most input tokens this request can hold, the most output tokens it allows, and its fixed part."""
        unknown = sorted(set(request) - REQUEST_KEYS)
        if unknown:
            raise GateFault(f"the request sets {', '.join(unknown)}, which the price table does not cover, so it was "
                            "not sent")
        if request.get("model") != self.table["model"]:
            raise GateFault(f"the request names {request.get('model')!r}, but the prices are for "
                            f"{self.table['model']}, so it was not sent")
        max_tokens = request.get("max_tokens")
        if type(max_tokens) is not int or not 1 <= max_tokens <= MAX_OUTPUT_TOKENS:
            raise GateFault(f"a request must set max_tokens from 1 to {MAX_OUTPUT_TOKENS}, not {max_tokens!r}, so it "
                            "was not sent")
        options = request.get("output_config")
        if options is not None and (not isinstance(options, dict) or set(options) - {"effort", "format"}):
            raise GateFault("the request's output_config sets something the price table does not cover")
        messages = request.get("messages")
        if not isinstance(messages, list) or not messages:
            raise GateFault("a request needs its messages")
        fixed = _measured({key: request.get(key) for key in ("system", "tools", "output_config", "cache_control")})
        if self.previous is None:
            new, base = messages, len(fixed)
        else:
            if fixed != self.fixed:
                raise GateFault("the system prompt, the tools or the options changed during the run, so the request "
                                "was not sent")
            sent, response, tokens = self.previous
            k = len(sent)
            extended = (len(messages) > k + 1 and all(a is b for a, b in zip(sent, messages))
                        and isinstance(messages[k], dict) and messages[k].get("role") == "assistant"
                        and _same_blocks(messages[k].get("content"), _get(response, "content")))
            if not extended:
                raise GateFault("the conversation was changed rather than extended by the last answer and new "
                                "messages, so its size cannot be bounded and the request was not sent")
            new, base = messages[k + 1:], tokens
        if not all(isinstance(message, dict) and message.get("role") == "user" for message in new):
            raise GateFault("only the caller's own new messages can be measured, and each must be a user message")
        return base + len(_measured(new)) + ALLOWANCE_TOKENS, max_tokens, fixed

    def _observe(self, response, bound: int, max_tokens: int, predicted: Decimal, messages: list) -> None:
        """Check a response against its prediction and the price table, and add its estimated cost."""
        usage, problems = _get(response, "usage"), []
        try:
            tokens = counts(usage)
        except ValueError as error:
            tokens = None
            self.pricing_problem = True
            problems.append(f"the usage of request {self.sent} could not be read ({error})")
        if tokens is not None:
            cost = estimated_cost(tokens, self.table["prices"])
            self.estimated += cost
            size = tokens["input"] + tokens["cache_write"] + tokens["cache_read"]
            missed = []
            if size > bound:
                missed.append(f"request {self.sent} used {size} input tokens, over its bound of {bound}")
            if tokens["output"] > max_tokens:
                missed.append(f"request {self.sent} used {tokens['output']} output tokens, over its max_tokens of "
                              f"{max_tokens}")
            if cost > predicted:
                missed.append(f"request {self.sent} cost an estimated ${shown(cost)}, over its predicted maximum of "
                              f"${shown(predicted)}")
            if missed:
                self.prediction_exceeded = True
                problems += missed
            self.previous = (list(messages), response, size + tokens["output"])
            self.last_request["estimated_cost_usd"] = usd(cost)
        unpriced = []
        model = _get(response, "model")
        if model != self.table["model"]:
            unpriced.append(f"request {self.sent} was answered by {model!r}, not by {self.table['model']}, the model "
                            "priced")
        for name, allowed in STANDARD_USAGE.items():
            if _get(usage, name) not in allowed:
                unpriced.append(f"request {self.sent} reported {name} {_get(usage, name)!r}, which the price table does "
                                "not cover")
        if _get(_get(usage, "cache_creation"), "ephemeral_1h_input_tokens"):
            unpriced.append(f"request {self.sent} wrote to the hour-long cache, which costs more than the table says")
        server = _get(usage, "server_tool_use")
        if any(_get(server, name) for name in ("web_search_requests", "web_fetch_requests")):
            unpriced.append(f"request {self.sent} used server tools, which the price table does not cover")
        if unpriced:
            self.pricing_problem = True
            problems += unpriced
        if problems:
            self.problems += problems
            self.stopped = ("a response did not match its prediction or the price table, so nothing more is sent, "
                            "and no paid run starts until the owner reviews it: " + "; ".join(problems))

    def _reserve(self) -> None:
        """Write the run's reservation and make it durable. Nothing is sent unless this returns."""
        if self.reserve_seq is not None:
            return
        try:
            with locked(self.root):
                ledger = read_ledger(self.root)
                admit(self.root, self.split, self.settings, ledger)
                if self.run in ledger.state.runs or self.run in ledger.state.consumed:
                    raise Refused(f"the ledger already holds run {self.run}: a run is never repeated")
                entry = append(self.root, ledger, "reserve", "reserve", run=self.run, split=self.split,
                               purpose=self.purpose, cap_usd=usd(self.cap),
                               policy={"budget_usd": usd(PROJECT_BUDGET_USD),
                                       "holdout_reserve_usd": usd(HOLDOUT_RESERVE_USD),
                                       "run_limit_usd": usd(RUN_LIMIT_USD)},
                               pricing={"model": self.table["model"], "table_sha256": table_sha256(self.table)})
        except Refused as refused:
            self.stopped = f"the run could not be reserved, so nothing was sent: {refused}"
            raise GateFault(self.stopped) from None
        except OSError as error:
            self.stopped = (f"the reservation could not be written and flushed ({type(error).__name__}), so nothing "
                            "was sent. `python scripts/spending.py status` says whether it left a line to repair")
            raise GateFault(self.stopped) from None
        self.ledger_id, self.reserve_seq = ledger.state.ledger_id, entry["seq"]

    @property
    def estimated_cost_usd(self) -> Decimal:
        return self.estimated

    def settle(self, ended: str) -> None:
        """Record what the run counts: its estimate, plus the predicted maximum of every unanswered request."""
        if self.reserve_seq is None or self.settle_seq is not None:
            return
        spent = self.estimated + self.unanswered
        counted = max(spent, self.cap) if self.pricing_problem else spent
        _fault("settle:before")
        try:
            with locked(self.root):
                ledger = read_ledger(self.root)
                problem = "there is no ledger" if ledger is None else trouble(ledger)
                if problem:
                    raise Refused(problem)
                entry = append(self.root, ledger, "settle", "settle", run=self.run, reserve_seq=self.reserve_seq,
                               requests_sent=self.sent, requests_answered=self.answered,
                               estimated_cost_usd=usd(self.estimated), unanswered_predicted_usd=usd(self.unanswered),
                               counted_usd=usd(counted), prediction_exceeded=self.prediction_exceeded,
                               pricing_problem=self.pricing_problem, ended=ended,
                               problems=[problem[:500] for problem in self.problems[:20]])
        except (OSError, Refused) as error:
            raise SettleFailed(f"the settlement could not be written ({type(error).__name__}): the ledger keeps the "
                               f"run open, counted at its ${shown(self.cap)} cap") from None
        self.settle_seq, self.counted = entry["seq"], counted

    def link(self) -> dict | None:
        """What a trial record keeps of this run's ledger entries. None when nothing was reserved."""
        if self.reserve_seq is None:
            return None
        return {"ledger_id": self.ledger_id, "run": self.run, "reserve_seq": self.reserve_seq,
                "settle_seq": self.settle_seq, "estimated_cost_usd": usd(self.estimated),
                "counted_usd": usd(self.counted if self.counted is not None else self.cap)}


# --- What other code reads ----------------------------------------------------------------------------


def recorded_runs(root, prefix: str) -> dict | None:
    """The ledger's runs whose key starts with `prefix`. None when there is no ledger."""
    with locked(root):
        ledger = read_ledger(root)
        if ledger is None:
            return None
        problem = trouble(ledger)
        if problem:
            raise Refused(problem)
        return {key: {"reserve_seq": run["reserve_seq"], "cap_usd": usd(run["cap"]), "split": run["split"],
                      "settle": run["settle"], "ledger_id": ledger.state.ledger_id}
                for key, run in ledger.state.runs.items() if key.startswith(prefix)}


def consumed_runs(root, prefix: str) -> dict:
    """The run keys starting with `prefix` that the ledger knows only from a reconciled copy: run on another history,
    counted in its allowance, and never to run again. Key -> seq of the reconciled entry."""
    with locked(root):
        ledger = read_ledger(root)
        if ledger is None:
            return {}
        problem = trouble(ledger)
        if problem:
            raise Refused(problem)
        return {key: seq for key, seq in ledger.state.consumed.items() if key.startswith(prefix)}


def recorded_link(root, run: str) -> dict | None:
    """A trial record's link to `run` in the ledger, as Session.link gives it, or, for a run known only from a
    reconciled copy, a link naming that entry. None only when the ledger has never seen the key. Writes nothing."""
    with locked(root):  # one reading: the lock is taken once however deeply nested
        found = (recorded_runs(root, run) or {}).get(run)
        if found is None:
            reconciled = consumed_runs(root, run).get(run)
            if reconciled is None:
                return None
            return {"ledger_id": read_ledger(root).state.ledger_id, "run": run, "reserve_seq": None,
                    "settle_seq": None, "estimated_cost_usd": None, "counted_usd": None, "reconciled_seq": reconciled}
    settle = found["settle"]
    return {"ledger_id": found["ledger_id"], "run": run, "reserve_seq": found["reserve_seq"],
            "settle_seq": settle["seq"] if settle else None,
            "estimated_cost_usd": settle["estimated_cost_usd"] if settle else None,
            "counted_usd": settle["counted_usd"] if settle else found["cap_usd"]}


def summary(root) -> dict:
    """The counted total, for a result line. Reads only."""
    with locked(root):
        ledger = read_ledger(root)
    counted = None if ledger is None or ledger.fatal else usd(ledger.state.total())
    return {"counted_usd": counted, "budget_usd": usd(PROJECT_BUDGET_USD)}


# --- Commands ----------------------------------------------------------------------------------------------


def _settings(root) -> dict:
    return json.loads((Path(root) / "agent" / "settings.json").read_text(encoding="utf-8"))


def _whole(root) -> Ledger:
    ledger = read_ledger(root)
    if ledger is None:
        raise Refused("there is no spending ledger: see `python scripts/spending.py status`")
    problem = trouble(ledger)
    if problem:
        raise Refused(problem)
    return ledger


def status(root) -> dict:
    """What the ledger holds, and whether a paid run would start now. Appends, repairs and creates nothing."""
    root = Path(root)
    with locked(root):
        folder = spending_dir(root)
        ledger = read_ledger(root)
        report = {"paid_execution": PAID_EXECUTION, "provider_limit_decision": PROVIDER_LIMIT_DECISION or None,
                  "lock": lock_kind(),
                  "policy": {"budget_usd": usd(PROJECT_BUDGET_USD), "holdout_reserve_usd": usd(HOLDOUT_RESERVE_USD),
                             "run_limit_usd": usd(RUN_LIMIT_USD), "price_check_max_age_days": PRICE_CHECK_MAX_AGE_DAYS},
                  "historical_usd": {"phase_3": usd(HISTORICAL_PHASE_3_USD),
                                     "note": "spent before the ledger existed; reported apart, never counted in it"},
                  "leftovers": sorted(path.name for path in folder.glob("*.creating")),
                  "set_aside": sorted(path.name for path in (folder / "archive").glob("ledger-*.jsonl"))}
        try:
            report["ledgers_created_here"] = read_marker(root) or []
        except Refused as refused:
            report["ledgers_created_here"] = str(refused)
        if ledger is None:
            report["ledger"] = {"present": False}
            report["copies"] = [str(path.relative_to(root).as_posix())
                                for path in sorted(root.glob("results/*/*/spending.jsonl"))]
        else:
            state = ledger.state
            report["ledger"] = {"present": True, "ledger_id": state.ledger_id, "entries": ledger.head,
                                "problem": trouble(ledger)}
            report["counted_usd"] = usd(state.total())
            report["outside_holdout_usd"] = usd(state.outside_holdout())
            report["allowances_usd"] = usd(state.allowance)
            report["open_runs"] = state.open_runs()
            report["flags_waiting_for_review"] = [{"seq": seq, "flags": state.flags[seq]} for seq in state.unreviewed()]
            report["price_checks"] = [{key: entry[key] for key in ("seq", "model", "table_sha256", "checked_on", "source")}
                                      for entry in state.prices[-3:]]
            report["copies"] = [{"path": name, "problem": problem} for name, problem in copy_states(root, ledger)]
        verdicts = {}
        for split in ("development", "holdout"):
            try:
                admit(root, split, _settings(root), ledger)
                verdicts[split] = "a run would be admitted"
            except (Refused, OSError, ValueError) as refused:
                verdicts[split] = str(refused)
        report["admission"] = verdicts
    return report


def init(root, note: str, allowance: Decimal | None = None, replaces: str | None = None) -> dict:
    """Create the ledger, once, at activation. Refused if anything suggests one existed.

    The marker remembers every ledger created here, so a ledger file that goes missing, with no copy and nothing in
    archive/, never lets init start again from zero. The only way past it is `replaces`, naming the lost ledger, with
    an allowance the owner states for everything it counted."""
    with locked(root):
        folder = spending_dir(root)
        if ledger_path(root).exists():
            raise Refused("a ledger exists: init never replaces one")
        if list((folder / "archive").glob("ledger-*.jsonl")):
            raise Refused("a ledger was set aside in archive/: restore it, or a newer exported copy, instead")
        found = sorted(Path(root).glob("results/*/*/spending.jsonl"))
        if found:
            raise Refused(f"exported copies of a ledger exist, such as {found[0].relative_to(root).as_posix()}: "
                          "restore from the newest instead of starting from zero")
        known = read_marker(root)
        if known is not None and replaces not in known:
            raise Refused(f"a ledger was created here before ({', '.join(known)}) and its file is missing, with no copy "
                          "to restore from. Look for it first. Only if it is lost for good: init "
                          "--replaces-missing-ledger <its id> --unrecorded-allowance-usd X, with X everything the "
                          "Console shows was spent since it was created")
        if replaces is not None and known is None:
            raise Refused("--replaces-missing-ledger names a ledger, but none was ever created here")
        if replaces is not None and allowance is None:
            raise Refused("replacing a missing ledger needs --unrecorded-allowance-usd: what it counted is unknown, "
                          "and there is no default to forget")
        if not note.strip():
            raise Refused("say why, in --note")
        if replaces is not None:
            note = f"Replaces the missing ledger {replaces}. {note}"
        _archive_leftovers(root)
        entry = {"format": FORMAT, "seq": 1, "at": now(), "event": "open", "ledger_id": secrets.token_hex(16),
                 "note": note, "unrecorded_allowance_usd": usd(allowance if allowance is not None else Decimal(0))}
        _create(root, canonical(entry) + b"\n")
    return entry


def check_prices(root, settings: dict, digest=None, source=None, checked_on=None, source_date=None, note=None) -> dict:
    """Without `digest`: show the price table and its hash, writing nothing. With it: record that the owner
    compared exactly that table with `source` on `checked_on`."""
    table = price_table(settings)
    current = table_sha256(table)
    shown = {"model": table["model"], "prices_usd_per_million_tokens": {k: usd(v) for k, v in table["prices"].items()},
             "table_sha256": current}
    with locked(root):
        if digest is None:
            ledger = read_ledger(root)
            checks = [entry for entry in (ledger.state.prices if ledger else []) if entry["table_sha256"] == current]
            return {**shown, "last_checked_on": checks[-1]["checked_on"] if checks else None,
                    "next": "compare these prices with the provider's price list, then run check-prices again with "
                            "--table-sha256, --source, --checked-on and --note"}
        ledger = _whole(root)
        if digest != current:
            raise Refused("that hash is not the current price table's. Run check-prices without arguments, compare "
                          "the prices it shows with the source, and pass the hash it shows")
        if not _date(checked_on) or date.fromisoformat(checked_on) > today():
            raise Refused("--checked-on is the date you compared the prices, as YYYY-MM-DD, not in the future")
        if source_date is not None and not _date(source_date):
            raise Refused("--source-date is a date as YYYY-MM-DD")
        if not (source or "").strip() or not (note or "").strip():
            raise Refused("name the source you checked, in --source, and say what you compared, in --note")
        return append(root, ledger, "prices_checked", "prices", model=table["model"], table_sha256=current,
                      prices={k: usd(v) for k, v in table["prices"].items()}, source=source,
                      source_date=source_date, checked_on=checked_on, note=note)


def review(root, seq: int, note: str) -> dict:
    """Record the owner's review of a flagged entry, after comparing the run with the Console."""
    with locked(root):
        ledger = _whole(root)
        if seq not in ledger.state.unreviewed():
            raise Refused(f"entry {seq} is not a flag waiting for review")
        if not note.strip():
            raise Refused("say what you found, in --note")
        return append(root, ledger, "reviewed", "review", flag_seq=seq, note=note)


def _source_info(root, path: Path, data: bytes, used: Ledger) -> dict:
    return {"ledger_id": used.state.ledger_id, "head_seq": used.head, "length": len(data), "used_length": used.whole,
            "sha256": sha256(data), "path": _shown(root, path)}


def set_aside_parts(root) -> list[tuple[str, bytes]]:
    """Each ledger in archive/ and its valid part: the history a restore must keep."""
    found = []
    for path in sorted((spending_dir(root) / "archive").glob("ledger-*.jsonl")):
        data = path.read_bytes()
        found.append((path.name, data[:parse(data).whole]))
    return found


def restore(root, source, allowance: Decimal, note: str) -> dict:
    """Bring back what a copy holds and the ledger lacks, with a `restored` entry for the allowance; or, without a
    ledger, create one from the copy. Only the valid part of the source is used: the allowance stands for what it lacks.

    Never an append. The whole new ledger is built and checked first. An existing ledger is then moved into archive/,
    and the new one is created whole or not at all. A crash at any point leaves the old ledger or no ledger, and no
    ledger refuses every paid run; nothing ever leaves the copy's entries counted without the allowance. Without a
    ledger, a source that lacks entries of a ledger in archive/ is refused, so no restore discards a history."""
    path = Path(source)
    data = path.read_bytes()
    used = parse(data)
    if not used.entries:
        raise Refused(f"{path.name} holds no valid ledger entries")
    if not note.strip():
        raise Refused("say why, and how you chose the allowance, in --note")
    part = data[:used.whole]
    with locked(root):
        ledger = read_ledger(root)
        if ledger is None:
            for name, kept in set_aside_parts(root):
                if not part.startswith(kept):
                    raise Refused(f"archive/{name} holds entries that {path.name} lacks: restore from archive/{name} "
                                  f"instead, then reconcile {path.name} if its history differs, so both are kept")
            base, head, brought = part, used.head, used.head
        else:
            problem = trouble(ledger)
            if problem:
                raise Refused(problem)
            if part.startswith(ledger.data):
                base, head, brought = part, used.head, part[len(ledger.data):].count(b"\n")
            elif ledger.data.startswith(part):
                base, head, brought = ledger.data, ledger.head, 0  # nothing to bring back: the allowance only
            else:
                raise Refused(f"the ledger and {path.name} hold different histories: use reconcile, which keeps both")
        entry = {"format": FORMAT, "seq": head + 1, "at": now(), "event": "restored",
                 "source": _source_info(root, path, data, used), "unrecorded_allowance_usd": usd(allowance),
                 "appended_lines": brought, "note": note}
        new = base + canonical(entry) + b"\n"
        after = parse(new)
        if after.fatal or after.damage or after.head != head + 1:
            raise Refused("internal error: the restored ledger would not read back, so nothing was written")
        _archive_leftovers(root)
        if ledger is not None:
            _archive(root, ledger_path(root), f"ledger-{_stamp()}-before-restore.jsonl")
            _fault("restore:set-aside")
        _create(root, new)
        return entry


def reconcile(root, copy, allowance: Decimal, note: str) -> dict:
    """Count a copy whose history differs from the ledger's, plus both histories' allowances. The ledger keeps its
    entries; the copy stays where it is, named here by its hash.

    A run reserved before the histories split is one run: it counts at the larger of its two amounts (an open run
    counts its whole cap). A key that each history reserved after the split is two runs that share a name, so both
    amounts count; so does a shared reservation settled differently on each side, which no single run can do. The copy's
    run keys the ledger lacks are recorded as consumed, so no trial with one of them is ever started here."""
    path = Path(copy)
    data = path.read_bytes()
    other = parse(data)
    if not other.entries:
        raise Refused(f"{path.name} holds no valid ledger entries")
    if not note.strip():
        raise Refused("say why, in --note")
    part = data[:other.whole]
    with locked(root):
        ledger = _whole(root)
        if ledger.data.startswith(part):
            raise Refused(f"{path.name} is part of the ledger already: there is nothing to reconcile")
        if part.startswith(ledger.data):
            raise Refused(f"the ledger is older than {path.name}: use restore, which brings its entries back")
        common = 0
        for end in ledger.ends:
            if end <= len(part) and part[:end] == ledger.data[:end]:
                common = end
            else:
                break
        shared = parse(ledger.data[:common]).state if common else State()
        mine, theirs = ledger.state, other.state
        union = Decimal(0)
        for key in set(mine.runs) | set(theirs.runs):
            sides = [state.runs[key] for state in (mine, theirs) if key in state.runs]
            amounts = [State.counted(side) for side in sides]
            settles = [side["settle"] for side in sides if side["settle"]]
            one_run = key in shared.runs and not (len(settles) == 2 and settles[0] != settles[1])
            union += max(amounts) if one_run else sum(amounts, Decimal(0))
        union += mine.allowance + theirs.allowance - shared.allowance
        carried = max(union - mine.total(), Decimal(0))
        flagged = [theirs.flags[seq] for seq in theirs.unreviewed() if seq not in shared.flags]
        known = set(mine.runs) | set(mine.consumed)
        copy_runs = sorted((set(theirs.runs) | set(theirs.consumed)) - known)
        return append(root, ledger, "reconciled", "reconcile", copy=_source_info(root, path, data, other),
                      carried_allowance_usd=usd(carried), unrecorded_allowance_usd=usd(allowance),
                      copy_flags=flagged[:50], copy_runs=copy_runs, note=note)


def repair_tail(root, note: str) -> dict:
    """Void the damaged bytes at the end of the ledger, removing nothing.

    One append: a marker that ends the damaged line (only if it has no newline), then a `repaired` entry naming
    the damaged region by offset, length and hash. A crash part-way leaves more damaged bytes after the last valid
    entry, and running this again voids all of them: a line ending in the marker can never read as an entry."""
    with locked(root):
        ledger = read_ledger(root)
        if ledger is None:
            raise Refused("there is no ledger to repair")
        if ledger.fatal:
            raise Refused(trouble(ledger))
        if not ledger.damage:
            raise Refused("the ledger has no damaged bytes at its end: there is nothing to repair")
        if not note.strip():
            raise Refused("say what happened, in --note")
        offset = ledger.damage[0]
        marker = b"" if ledger.data.endswith(b"\n") else MARKER + b"\n"
        region = ledger.data[offset:] + marker
        entry = {"format": FORMAT, "seq": ledger.head + 1, "at": now(), "event": "repaired",
                 "void": {"offset": offset, "length": len(region), "sha256": sha256(region)}, "note": note}
        written = marker + canonical(entry) + b"\n"
        after = parse(ledger.data + written)
        if after.fatal or after.damage or after.head != ledger.head + 1:
            raise Refused("internal error: the repair would not read back, so nothing was written")
        _append(root, written, "repair")
        return entry


def set_aside(root, note: str) -> dict:
    """Move a ledger damaged beyond repair-tail into archive/, whole, so it can be restored from. Never deletes it."""
    with locked(root):
        ledger = read_ledger(root)
        if ledger is None:
            raise Refused("there is no ledger to set aside")
        if not ledger.fatal:
            raise Refused("set-aside is only for a ledger damaged beyond repair-tail; this one is not")
        if not note.strip():
            raise Refused("say why, in --note")
        stamp = _stamp()
        moved = _archive(root, ledger_path(root), f"ledger-{stamp}.jsonl")
        (moved.parent / f"ledger-{stamp}.note.json").write_text(
            json.dumps({"set_aside_at": now(), "note": note, "sha256": sha256(ledger.data),
                        "length": len(ledger.data), "problem": ledger.fatal}, indent=2) + "\n", encoding="utf-8")
        return {"archived_as": moved.name, "next": f"restore, for example from archive/{moved.name}, with an allowance "
                                                     "for what its valid part lacks"}


def main(argv=None, root=ROOT) -> int:
    parser = argparse.ArgumentParser(description="The spending ledger of paid API calls.")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("status")
    sub = commands.add_parser("init")
    sub.add_argument("--note", required=True)
    sub.add_argument("--unrecorded-allowance-usd")
    sub.add_argument("--replaces-missing-ledger")
    sub = commands.add_parser("check-prices")
    for name in ("--table-sha256", "--source", "--checked-on", "--source-date", "--note"):
        sub.add_argument(name)
    sub = commands.add_parser("review")
    sub.add_argument("--seq", type=int, required=True)
    sub.add_argument("--note", required=True)
    sub = commands.add_parser("restore")
    sub.add_argument("--from", dest="source", required=True)
    sub.add_argument("--unrecorded-allowance-usd", required=True)
    sub.add_argument("--note", required=True)
    sub = commands.add_parser("reconcile")
    sub.add_argument("--copy", required=True)
    sub.add_argument("--unrecorded-allowance-usd", default="0")
    sub.add_argument("--note", required=True)
    for name in ("repair-tail", "set-aside"):
        commands.add_parser(name).add_argument("--note", required=True)
    args = parser.parse_args(argv)
    try:
        if args.command == "status":
            result = status(root)
        elif args.command == "init":
            given = args.unrecorded_allowance_usd
            result = init(root, args.note, amount(given) if given is not None else None, args.replaces_missing_ledger)
        elif args.command == "check-prices":
            result = check_prices(root, _settings(root), args.table_sha256, args.source, args.checked_on,
                                  args.source_date, args.note)
        elif args.command == "review":
            result = review(root, args.seq, args.note)
        elif args.command == "restore":
            result = restore(root, args.source, amount(args.unrecorded_allowance_usd), args.note)
        elif args.command == "reconcile":
            result = reconcile(root, args.copy, amount(args.unrecorded_allowance_usd), args.note)
        elif args.command == "repair-tail":
            result = repair_tail(root, args.note)
        else:
            result = set_aside(root, args.note)
    except Busy as busy:
        print(json.dumps({"type": "busy", "reason": str(busy)}))
        return 1
    except (Refused, OSError, ValueError) as refused:
        reason = str(refused) if isinstance(refused, Refused) else f"{type(refused).__name__}: {refused}"
        print(json.dumps({"type": "refused", "reason": reason}))
        return 2
    print(json.dumps({"type": args.command, **result}, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
