"""Paid API calls: the switch, the lock, the ledger, the budget, and the limit per run.

Nothing here is sent anywhere. Clients are stand-ins, or the real SDK client over a mock transport. Each test
works in a folder of its own: the guard in conftest.py refuses the network, the project's .env, and the project's
own ledger and lock. The kill tests run a paid run in a child process and stop it with os._exit at a named point,
as a crash or a power cut would, with no clean-up of any kind.
"""

import ast
import json
import os
import random
import re
import subprocess
import sys
from datetime import timedelta
from decimal import Decimal
from pathlib import Path

import httpx2
import pytest
from agent_bundle import make_bundle
from paid_helpers import KEY, SETTINGS, Meter, Scripted, answer, attest, enable, make_paid_root, request, spend

import investigate
import spending
from bundle_tools import Bundle
from spending import GateFault, NotAdmitted, OverRunLimit, Refused

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
TESTS = ROOT / "tests"
POLICY = {"budget_usd": "40.00", "holdout_reserve_usd": "16.00", "run_limit_usd": "2.00"}


@pytest.fixture
def paid(tmp_path, monkeypatch):
    enable(monkeypatch)
    return make_paid_root(tmp_path / "root")


def bare_root(tmp_path) -> Path:
    root = tmp_path / "bare"
    (root / ".git").mkdir(parents=True)
    return root


def ledger(root) -> spending.Ledger:
    return spending.read_ledger(root)


def data(root) -> bytes:
    return spending.ledger_path(root).read_bytes()


def kinds(root) -> list:
    return [entry["event"] for entry in ledger(root).entries]


def run(root, key="t/1", split="demo", settings=SETTINGS, client=None):
    return spending.paid_run(root, key, split, "a test", settings, client=client if client is not None else Meter())


def record_run(root, key, split="development", estimated="0", unanswered="0", cap="2.00", settled=True,
               exceeded=False, unpriced=False) -> dict:
    """Write a run's entries as a paid run would, without sending anything."""
    table = spending.price_table(SETTINGS)
    with spending.locked(root):
        reserve = spending.append(root, ledger(root), "reserve", "reserve", run=key, split=split, purpose="a test",
                                  cap_usd=cap, policy=POLICY,
                                  pricing={"model": table["model"], "table_sha256": spending.table_sha256(table)})
        if not settled:
            return reserve
        spent = Decimal(estimated) + Decimal(unanswered)
        counted = max(spent, Decimal(cap)) if unpriced else spent
        return spending.append(root, ledger(root), "settle", "settle", run=key, reserve_seq=reserve["seq"],
                               requests_sent=1, requests_answered=1, estimated_cost_usd=estimated,
                               unanswered_predicted_usd=unanswered, counted_usd=spending.usd(counted),
                               prediction_exceeded=exceeded, pricing_problem=unpriced, ended="normally", problems=[])


def fail(what):
    def refuse(*arguments, **options):
        raise AssertionError(what)
    return refuse


# --- 4.2a The switch, the key and the client -----------------------------------------------------------


def test_the_committed_policy_is_exact():
    # The guard on the committed switch, changed by the owner's activation commit on 2026-12-19. Every other test
    # sets the switch it needs. Turning paid execution off again means changing this line with the two constants.
    assert spending.PAID_EXECUTION is True
    assert spending.PROVIDER_LIMIT_DECISION.startswith("2026-12-19: the Anthropic organization has a $45 monthly")
    assert (spending.PROJECT_BUDGET_USD, spending.HOLDOUT_RESERVE_USD, spending.RUN_LIMIT_USD) == (
        Decimal("40.00"), Decimal("16.00"), Decimal("2.00"))
    assert spending.MAX_OUTPUT_TOKENS == 16000 and spending.PRICE_CHECK_MAX_AGE_DAYS == 30
    assert all(type(value) is Decimal for value in (spending.PROJECT_BUDGET_USD, spending.HOLDOUT_RESERVE_USD,
                                                    spending.RUN_LIMIT_USD, spending.HISTORICAL_PHASE_3_USD))


def test_a_paid_run_needs_the_switch_and_the_provider_decision(paid, monkeypatch):
    client = Scripted()
    monkeypatch.setattr(spending, "PAID_EXECUTION", False)
    with pytest.raises(Refused, match="PAID_EXECUTION"):
        with run(paid, client=client):
            pass
    monkeypatch.setattr(spending, "PAID_EXECUTION", True)
    monkeypatch.setattr(spending, "PROVIDER_LIMIT_DECISION", "  ")
    with pytest.raises(Refused, match="PROVIDER_LIMIT_DECISION"):
        with run(paid, client=client):
            pass
    assert client.calls == []


def test_investigate_refuses_before_the_key_or_the_lock_while_paid_execution_is_off(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(spending, "PAID_EXECUTION", False)
    bundle = make_bundle(tmp_path / "bundle")
    root = bare_root(tmp_path)
    (root / ".env").write_text(f"{spending.KEY_NAME}={KEY}\n", encoding="utf-8")
    monkeypatch.setattr(spending, "_read_key", fail("the key must not be read"))
    code = investigate.main(["--bundle", str(bundle), "--output", str(tmp_path / "out")], root=root, client=Scripted())
    assert code == 2 and "PAID_EXECUTION" in json.loads(capsys.readouterr().out.strip().splitlines()[-1])["reason"]
    assert not (root / ".git" / "agentic-docs-lab").exists() and not (tmp_path / "out").exists()


def test_run_cases_refuses_before_preparing_anything_while_paid_execution_is_off(monkeypatch, capsys):
    import prepare_case
    import run_cases

    monkeypatch.setattr(spending, "PAID_EXECUTION", False)
    monkeypatch.setattr(prepare_case, "prepare", fail("nothing may be prepared"))
    monkeypatch.setattr(spending, "_read_key", fail("the key must not be read"))
    monkeypatch.setattr(spending, "locked", fail("the lock must not be taken"))
    assert run_cases.main(["case-001"]) == 2
    assert "PAID_EXECUTION" in capsys.readouterr().out


def code_files() -> list:
    return sorted(SCRIPTS.glob("*.py")) + sorted((ROOT / "src").rglob("*.py"))


def test_only_this_module_reads_the_key_or_makes_an_api_client():
    patterns = {"imports the SDK": r"^\s*(import anthropic|from anthropic)", "makes an SDK client": r"Anthropic\(",
                "names .env": r"""["']\.env["']""", "names the key's variable": "ANTHROPIC_API_KEY",
                "reads the key": r"_read_key\(", "builds the client": r"_sdk_client\("}
    offenders = [f"{path.relative_to(ROOT).as_posix()} {what}" for path in code_files() if path.name != "spending.py"
                 for what, pattern in patterns.items() if re.search(pattern, path.read_text(encoding="utf-8"), re.M)]
    assert offenders == []


def test_only_the_named_operations_write_to_the_ledger():
    # status, and check-prices without arguments, read only: no other function may append to or create the ledger.
    tree = ast.parse((SCRIPTS / "spending.py").read_text(encoding="utf-8"))
    writers = {function.name for function in ast.walk(tree) if isinstance(function, ast.FunctionDef)
               for node in ast.walk(function) if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
               and node.func.id in ("append", "_append", "_create")}
    assert writers == {"append", "_reserve", "settle", "init", "check_prices", "review", "restore", "reconcile",
                       "repair_tail"}


def test_the_sdk_client_never_retries_and_takes_its_timeout_from_the_settings():
    client = spending._sdk_client("sk-ant-not-a-real-key", SETTINGS)  # making a client sends nothing
    assert client.max_retries == 0 and client.timeout == SETTINGS["request_timeout_seconds"]


def mock_sdk(handler):
    return spending._sdk_client(KEY, SETTINGS, http_client=httpx2.Client(transport=httpx2.MockTransport(handler)))


def message(**usage) -> dict:
    return {"id": "msg_test", "type": "message", "role": "assistant", "model": "claude-opus-5-5",
            "content": [{"type": "text", "text": "Nothing to add."}], "stop_reason": "end_turn", "stop_sequence": None,
            "usage": {"input_tokens": 50, "output_tokens": 5, "cache_creation_input_tokens": 0,
                      "cache_read_input_tokens": 0, **usage}}


def test_the_agent_asks_the_api_for_at_most_16000_output_tokens(paid, tmp_path):
    # The request as the SDK sends it, captured by a mock transport: the predictor's output bound is enforced there.
    bodies = []

    def handler(http_request):
        bodies.append(json.loads(http_request.content))
        return httpx2.Response(200, json=message())

    bundle = Bundle(make_bundle(tmp_path / "bundle"))
    with run(paid, client=mock_sdk(handler)) as session:
        record = investigate.investigate(bundle, tmp_path / "out", SETTINGS, "PROMPT", session, secrets=session.secrets)
    assert record["status"] == "no_report" and len(bodies) == 2
    assert [body["max_tokens"] for body in bodies] == [16000, 16000] == [SETTINGS["max_tokens_per_turn"]] * 2
    assert all(KEY not in json.dumps(body) for body in bodies)


@pytest.mark.parametrize("failure", [httpx2.ReadTimeout, httpx2.ConnectError])
def test_an_ambiguous_failure_is_never_retried_and_counts_its_predicted_maximum(paid, failure):
    attempts = []

    def handler(http_request):
        attempts.append(1)
        raise failure("no answer", request=http_request)

    with run(paid, client=mock_sdk(handler)) as session:
        with pytest.raises(Exception) as caught:
            session.messages.create(**request())
        predicted = Decimal(session.last_request["predicted_max_usd"])
        with pytest.raises(GateFault, match="may have been sent"):
            session.messages.create(**request())
    assert type(caught.value).__name__ in ("APITimeoutError", "APIConnectionError") and attempts == [1]
    settle = ledger(paid).entries[-1]
    assert (settle["event"], settle["requests_sent"], settle["requests_answered"]) == ("settle", 1, 0)
    assert Decimal(settle["counted_usd"]) == Decimal(settle["unanswered_predicted_usd"]) == predicted > 0


# --- 4.2b The lock ---------------------------------------------------------------------------------------

TRY_LOCK = """
import sys
sys.path.insert(0, sys.argv[1])
import spending
try:
    with spending.locked(sys.argv[2]):
        print("taken")
except spending.Busy:
    print("busy")
"""

HOLD_LOCK = """
import subprocess, sys, time
sys.path.insert(0, sys.argv[1])
import spending
with spending.locked(sys.argv[2]):
    if len(sys.argv) > 3:
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], stdout=subprocess.PIPE)
        print(child.pid, flush=True)
    print("held", flush=True)
    time.sleep(60)
"""


def try_lock(root) -> str:
    done = subprocess.run([sys.executable, "-c", TRY_LOCK, str(SCRIPTS), str(root)], capture_output=True, text=True,
                          timeout=60)
    return done.stdout.strip()


def test_a_second_process_is_refused_while_the_lock_is_held(tmp_path):
    root = bare_root(tmp_path)
    with spending.locked(root):
        assert try_lock(root) == "busy"
    assert try_lock(root) == "taken"


def test_the_lock_is_released_when_its_holder_is_killed(tmp_path):
    root = bare_root(tmp_path)
    holder = subprocess.Popen([sys.executable, "-c", HOLD_LOCK, str(SCRIPTS), str(root)], stdout=subprocess.PIPE,
                              text=True)
    try:
        assert holder.stdout.readline().strip() == "held"
        assert try_lock(root) == "busy"
    finally:
        holder.kill()
        holder.wait(timeout=30)
    assert try_lock(root) == "taken"


def test_a_process_started_by_the_holder_does_not_keep_the_lock(tmp_path):
    # On Linux an inherited descriptor would keep a flock held after its owner died.
    root = bare_root(tmp_path)
    holder = subprocess.Popen([sys.executable, "-c", HOLD_LOCK, str(SCRIPTS), str(root), "spawn"],
                              stdout=subprocess.PIPE, text=True)
    grandchild = int(holder.stdout.readline())
    try:
        assert holder.stdout.readline().strip() == "held"
        holder.kill()
        holder.wait(timeout=30)
        assert try_lock(root) == "taken"  # while the process it started still runs
    finally:
        holder.kill()
        os.kill(grandchild, 9)


def test_the_lock_is_taken_once_however_deeply_nested_and_is_not_inherited(tmp_path, monkeypatch):
    root = bare_root(tmp_path)
    opened, real_open = [], os.open
    monkeypatch.setattr(os, "open", lambda path, *rest, **options: opened.append(Path(path).name)
                        or real_open(path, *rest, **options))
    with spending.locked(root):
        descriptor = next(iter(spending._held.values()))[0]
        assert os.get_inheritable(descriptor) is False
        with spending.locked(root):
            assert try_lock(root) == "busy"
        assert try_lock(root) == "busy"  # leaving the inner block did not release it
    assert opened.count("spending.lock") == 1 and spending._held == {}
    assert try_lock(root) == "taken"


def test_the_lock_needs_the_projects_own_git_folder(tmp_path):
    root = tmp_path / "worktree"
    root.mkdir()
    (root / ".git").write_text("gitdir: elsewhere\n", encoding="utf-8")  # a worktree or a submodule
    with pytest.raises(Refused, match=".git is not a folder"):
        with spending.locked(root):
            pass


def test_the_lock_uses_the_operating_systems_own_kind():
    # The Linux CI job runs this file: there it must be the flock branch.
    assert spending.lock_kind() == ("msvcrt" if os.name == "nt" else "flock")


# --- 4.2c The ledger: creation and reading ---------------------------------------------------------------


def test_init_creates_a_ledger_that_opens_with_its_identity(tmp_path):
    root = bare_root(tmp_path)
    entry = spending.init(root, note="first activation", allowance=Decimal("0.50"))
    assert data(root) == spending.canonical(entry) + b"\n"
    assert (entry["seq"], entry["event"], entry["unrecorded_allowance_usd"]) == (1, "open", "0.50")
    assert re.fullmatch("[0-9a-f]{32}", entry["ledger_id"]) and ledger(root).state.total() == Decimal("0.50")
    assert not list(spending.spending_dir(root).glob("*.creating"))


def test_init_never_replaces_a_ledger_or_starts_over_beside_a_copy(paid, tmp_path):
    with pytest.raises(Refused, match="exists"):
        spending.init(paid, note="again")
    other = bare_root(tmp_path)
    copy = other / "results" / "development" / "dev-1" / "spending.jsonl"
    copy.parent.mkdir(parents=True)
    copy.write_bytes(data(paid))
    with pytest.raises(Refused, match="copies"):
        spending.init(other, note="from zero")


def test_an_interrupted_creation_leaves_no_ledger_and_its_file_is_archived_not_deleted(tmp_path, monkeypatch):
    root = bare_root(tmp_path)

    def power_cut(point):
        if point == "create:written":
            raise OSError("the power went")

    monkeypatch.setattr(spending, "_fault", power_cut)
    with pytest.raises(OSError):
        spending.init(root, note="first try")
    folder = spending.spending_dir(root)
    assert not spending.ledger_path(root).exists() and len(list(folder.glob("*.creating"))) == 1
    monkeypatch.setattr(spending, "_fault", lambda point: None)
    spending.init(root, note="second try")
    assert ledger(root).head == 1 and len(list((folder / "archive").glob("*.creating"))) == 1


def test_a_creation_never_replaces_an_existing_ledger(paid):
    before = data(paid)
    with pytest.raises(OSError):
        spending._create(paid, spending.canonical({"format": 1, "seq": 1, "at": "2026-12-18T00:00:00Z", "event": "open",
                                                   "ledger_id": "0" * 32, "note": "", "unrecorded_allowance_usd": "0"})
                         + b"\n")
    assert data(paid) == before


def next_price_check(root) -> dict:
    entry = dict(ledger(root).entries[-1])
    assert entry["event"] == "prices_checked"
    return {**entry, "seq": ledger(root).head + 1}


@pytest.mark.parametrize("ending", [b"\n", b"\r\n", b""], ids=["newline", "crlf", "no-newline"])
@pytest.mark.parametrize("damage", ["spaces", "unsorted", "float", "duplicate", "next-but-one", "unknown", "extra",
                                    "true-format"])
def test_a_line_that_is_not_exactly_a_valid_entry_is_damage(paid, damage, ending):
    entry = next_price_check(paid)
    line = spending.canonical(entry)
    if damage == "spaces":
        line = json.dumps(entry, sort_keys=True).encode()
    elif damage == "unsorted":
        line = json.dumps({"seq": entry["seq"], **entry}, separators=(",", ":")).encode()
    elif damage == "float":
        line = spending.canonical({**entry, "prices": {**entry["prices"], "input": 4.0}})
    elif damage == "duplicate":
        line = line[:-1] + b',"note":"twice"}'
    elif damage == "next-but-one":
        line = spending.canonical({**entry, "seq": entry["seq"] + 1})
    elif damage == "unknown":
        line = spending.canonical({**entry, "event": "spend"})
    elif damage == "extra":
        line = spending.canonical({**entry, "extra": 1})
    elif damage == "true-format":
        line = spending.canonical({**entry, "format": True})
    with open(spending.ledger_path(paid), "ab") as handle:
        handle.write(line + ending)
    found = ledger(paid)
    if ending:  # a whole line: an interrupted append never leaves one, so the ledger was changed, and nothing voids it
        assert found.fatal and "changed inside" in found.fatal and found.damage is None
        with pytest.raises(NotAdmitted, match="set-aside"):
            spending.admit(paid, "development", SETTINGS)
        with pytest.raises(Refused, match="set-aside"):
            spending.repair_tail(paid, note="x")
        return
    assert found.damage is not None and found.fatal is None and found.head == 2
    with pytest.raises(NotAdmitted, match="repair-tail"):
        spending.admit(paid, "development", SETTINGS)


@pytest.mark.parametrize("change", ["byte", "newline"])
def test_a_damaged_entry_inside_the_ledger_is_fatal_and_its_spending_is_never_voided(paid, change):
    # The review's case: an internal reservation was changed, and the entries after it read as an interrupted write.
    # repair-tail then voided them all: $1.75 became $0 and a run was admitted.
    record_run(paid, "d/1", estimated="1.00")
    record_run(paid, "d/2", estimated="0.75")
    assert ledger(paid).state.total() == Decimal("1.75")
    original = data(paid)
    reserve = original.index(b'"event":"reserve"')
    if change == "byte":
        changed = original[:reserve] + b'"event":"reservE"' + original[reserve + len(b'"event":"reserve"'):]
    else:  # the reservation's newline lost: it and the settlement after it run together
        end = original.index(b"\n", reserve)
        changed = original[:end] + original[end + 1:]
    spending.ledger_path(paid).write_bytes(changed)
    found = ledger(paid)
    assert found.fatal and found.damage is None
    with pytest.raises(NotAdmitted, match="set-aside"):
        spending.admit(paid, "development", SETTINGS)
    with pytest.raises(Refused, match="set-aside"):
        spending.repair_tail(paid, note="the reviewer's repair")
    assert data(paid) == changed and spending.summary(paid)["counted_usd"] is None
    with pytest.raises(NotAdmitted):
        spending.admit(paid, "development", SETTINGS)


# --- 4.2c The budget, the holdout reserve and the price check ------------------------------------------------


@pytest.mark.parametrize("allowance, admitted", [("38.00", True), ("38.000001", False)])
def test_the_project_budget_admits_a_cap_ending_exactly_at_forty_dollars(tmp_path, monkeypatch, allowance, admitted):
    enable(monkeypatch)
    root = make_paid_root(tmp_path / "root", allowance=allowance)
    if admitted:
        spending.admit(root, "holdout", SETTINGS)
    else:
        with pytest.raises(NotAdmitted, match=r"\$40\.00 project budget") as refused:
            spending.admit(root, "holdout", SETTINGS)
        assert refused.value.budget is True


@pytest.mark.parametrize("allowance, admitted", [("22.00", True), ("22.000001", False)])
def test_outside_the_holdout_split_a_cap_may_end_exactly_at_twenty_four_dollars(tmp_path, monkeypatch, allowance,
                                                                                admitted):
    enable(monkeypatch)
    root = make_paid_root(tmp_path / "root", allowance=allowance)
    for split in ("development", "demo"):
        if admitted:
            spending.admit(root, split, SETTINGS)
        else:
            with pytest.raises(NotAdmitted, match=r"\$24\.00.*\$16\.00 holdout reserve") as refused:
                spending.admit(root, split, SETTINGS)
            assert refused.value.budget is True
    spending.admit(root, "holdout", SETTINGS)  # only holdout runs may use the reserve


def test_amounts_are_exact_where_floats_would_refuse_a_run_that_fits(tmp_path, monkeypatch):
    assert 37.7 + 0.1 + 0.2 + 2.0 > 40.0  # binary floats: this is why amounts are Decimal and stored as text
    enable(monkeypatch)
    root = make_paid_root(tmp_path / "root", allowance="37.7")
    record_run(root, "h/1", split="holdout", estimated="0.1")
    record_run(root, "h/2", split="holdout", estimated="0.2")
    assert ledger(root).state.total() == Decimal("38.0")
    spending.admit(root, "holdout", SETTINGS)


def test_holdout_runs_count_against_the_project_budget_but_not_against_the_rest(paid):
    record_run(paid, "h/1", split="holdout", estimated="20")
    spending.admit(paid, "development", SETTINGS)  # 0 + 2 <= 24, and 20 + 2 <= 40
    record_run(paid, "d/1", split="development", estimated="18.5")
    with pytest.raises(NotAdmitted, match="project budget"):
        spending.admit(paid, "holdout", SETTINGS)  # 38.5 + 2 > 40


def test_an_open_run_counts_its_whole_cap(paid):
    record_run(paid, "d/1", settled=False)
    state = ledger(paid).state
    assert state.open_runs() == ["d/1"] and state.total() == Decimal("2.00")


def test_a_cap_above_two_dollars_or_not_a_number_is_refused(paid):
    for cap in (2.01, 0, -1, float("nan"), float("inf"), True, None, "2"):
        with pytest.raises(Refused, match="cap"):
            spending.admit(paid, "demo", {**SETTINGS, "max_cost_usd": cap})
    spending.admit(paid, "demo", {**SETTINGS, "max_cost_usd": 2})


def test_prices_never_checked_stale_or_dated_ahead_refuse_a_run(tmp_path, monkeypatch):
    enable(monkeypatch)
    root = make_paid_root(tmp_path / "root", prices_checked=False)
    with pytest.raises(NotAdmitted, match="never checked"):
        spending.admit(root, "demo", SETTINGS)
    day = spending.today()
    attest(root, checked_on=(day - timedelta(days=31)).isoformat())
    with pytest.raises(NotAdmitted, match="within the last 30 days"):
        spending.admit(root, "demo", SETTINGS)
    attest(root, checked_on=(day - timedelta(days=30)).isoformat())
    spending.admit(root, "demo", SETTINGS)
    monkeypatch.setattr(spending, "today", lambda: day - timedelta(days=32))  # every check is now in the future
    with pytest.raises(NotAdmitted, match="future"):
        spending.admit(root, "demo", SETTINGS)
    with pytest.raises(Refused, match="checked-on"):
        attest(root, checked_on=day.isoformat())


@pytest.mark.parametrize("change", ["output-price", "model", "missing-price", "text-price"])
def test_a_price_table_that_was_not_checked_or_cannot_price_refuses_a_run(paid, change):
    prices = SETTINGS["prices_usd_per_million_tokens"]
    settings = {
        "output-price": {**SETTINGS, "prices_usd_per_million_tokens": {**prices, "output": 25.0}},
        "model": {**SETTINGS, "model": "claude-another-model"},
        "missing-price": {**SETTINGS, "prices_usd_per_million_tokens": {"input": 4.0, "output": 20.0}},
        "text-price": {**SETTINGS, "prices_usd_per_million_tokens": {**prices, "input": "four"}},
    }[change]
    with pytest.raises(Refused, match="never checked|do not price|not a number"):
        spending.admit(paid, "demo", settings)


def test_a_price_check_records_exactly_the_table_compared(paid):
    shown = spending.check_prices(paid, SETTINGS)
    assert shown["prices_usd_per_million_tokens"] == {"input": "4.0", "output": "20.0", "cache_write": "5.0",
                                                      "cache_read": "0.2"}
    with pytest.raises(Refused, match="not the current price table"):
        spending.check_prices(paid, SETTINGS, "0" * 64, "the price list", spending.today().isoformat(), note="x")
    entry = spending.check_prices(paid, SETTINGS, shown["table_sha256"], "the price list", spending.today().isoformat(),
                                  "2026-11-03", "compared all four prices")
    assert (entry["model"], entry["table_sha256"], entry["source"]) == ("claude-opus-5-5", shown["table_sha256"],
                                                                         "the price list")


def test_a_flagged_run_stops_paid_runs_until_the_owner_reviews_it(paid):
    flagged = record_run(paid, "d/1", estimated="0.5", exceeded=True)
    with pytest.raises(NotAdmitted, match=f"review --seq {flagged['seq']}"):
        spending.admit(paid, "development", SETTINGS)
    spending.review(paid, flagged["seq"], note="compared with the Console")
    spending.admit(paid, "development", SETTINGS)
    with pytest.raises(Refused, match="not a flag"):
        spending.review(paid, flagged["seq"], note="again")


def test_a_settlement_that_counts_less_than_its_estimate_is_an_inconsistency(paid):
    reserve = record_run(paid, "d/1", settled=False)
    entry = {"format": 1, "seq": 4, "at": "2026-12-18T00:00:00Z", "event": "settle", "run": "d/1",
             "reserve_seq": reserve["seq"], "requests_sent": 1, "requests_answered": 1, "estimated_cost_usd": "0.5",
             "unanswered_predicted_usd": "0", "counted_usd": "0.1", "prediction_exceeded": False,
             "pricing_problem": False, "ended": "normally", "problems": []}
    with open(spending.ledger_path(paid), "ab") as handle:
        handle.write(spending.canonical(entry) + b"\n")
    assert "not what its estimate gives" in ledger(paid).fatal


# --- 4.2c Durable writes and the order of a reservation and a request -------------------------------------------


def test_the_reservation_is_written_and_flushed_before_the_request_is_sent(paid, monkeypatch):
    order = []
    monkeypatch.setattr(spending, "_write", lambda fd, chunk: order.append("write") or os.write(fd, chunk))
    monkeypatch.setattr(spending, "_fsync", lambda fd: order.append("flush") or os.fsync(fd))
    client = Scripted(lambda sent: order.append("send") or answer(10, 5))
    with run(paid, client=client) as session:
        session.messages.create(**request())
    assert order == ["write", "flush", "send", "write", "flush"]  # reserve, send, settle
    assert kinds(paid)[-2:] == ["reserve", "settle"]


def test_a_short_write_is_continued_until_every_byte_is_written(paid, monkeypatch):
    sizes = []

    def short(fd, chunk):
        sizes.append(os.write(fd, bytes(chunk[:7])))
        return sizes[-1]

    monkeypatch.setattr(spending, "_write", short)
    with run(paid, client=Scripted(answer(10, 5))) as session:
        session.messages.create(**request())
    assert len(sizes) > 20 and ledger(paid).damage is None and kinds(paid)[-2:] == ["reserve", "settle"]


@pytest.mark.parametrize("fault", ["no-progress", "write-error", "flush-error"])
def test_a_reservation_that_is_not_durable_sends_nothing(paid, monkeypatch, fault):
    def failing_write(fd, chunk):
        if fault == "no-progress":
            return 0
        os.write(fd, bytes(chunk[:25]))
        raise OSError("the disk failed")

    def failing_flush(fd):
        raise OSError("the flush failed")

    if fault == "flush-error":
        monkeypatch.setattr(spending, "_fsync", failing_flush)
    else:
        monkeypatch.setattr(spending, "_write", failing_write)
    client = Scripted()
    with run(paid, client=client) as session:
        with pytest.raises(GateFault, match="could not be written"):
            session.messages.create(**request())
        with pytest.raises(GateFault):
            session.messages.create(**request())  # and nothing later in the run either
    assert client.calls == []
    monkeypatch.setattr(spending, "_write", os.write)
    found = ledger(paid)
    if fault == "write-error":
        assert found.damage is not None  # a torn line, for repair-tail
    elif fault == "flush-error":
        assert found.state.open_runs() == ["t/1"]  # the line was written: it counts its whole cap
    else:
        assert found.head == 2 and found.damage is None


# --- 4.2c Repairs: damage at the end is voided, never removed -------------------------------------------------


def torn(root, piece=b'{"at":"2026-12-18T00:00:00Z","event":"reserve","format":1,"po') -> int:
    valid = len(data(root))
    with open(spending.ledger_path(root), "ab") as handle:
        handle.write(piece)
    return valid


def test_a_torn_last_line_is_voided_by_repair_and_nothing_is_removed(paid):
    valid = torn(paid)
    before = data(paid)
    entry = spending.repair_tail(paid, note="a torn reservation")
    after = ledger(paid)
    assert data(paid).startswith(before) and after.damage is None and after.fatal is None
    assert entry["void"] == {"offset": valid, "length": len(before) - valid + len(spending.MARKER) + 1,
                             "sha256": spending.sha256(before[valid:] + spending.MARKER + b"\n")}
    spending.admit(paid, "development", SETTINGS)


def test_a_repair_interrupted_after_its_newline_is_finished_by_running_it_again(paid, monkeypatch):
    # The owner's case: the newline ending the damaged line is on disk, the repaired entry is not.
    valid = torn(paid)
    original = data(paid)

    def crash_after_newline(fd, chunk):
        os.write(fd, bytes(chunk[:len(spending.MARKER) + 1]))
        raise OSError("the process died")

    monkeypatch.setattr(spending, "_write", crash_after_newline)
    with pytest.raises(OSError):
        spending.repair_tail(paid, note="first try")
    monkeypatch.setattr(spending, "_write", os.write)
    middle = data(paid)
    assert middle == original + spending.MARKER + b"\n"
    state = ledger(paid)
    assert state.fatal is None and state.damage == (valid, len(middle) - valid)  # still damage, never an entry
    spending.repair_tail(paid, note="second try")
    final = ledger(paid)
    assert data(paid).startswith(middle) and final.damage is None and final.fatal is None
    assert final.entries[-1]["void"]["offset"] == valid and final.entries[-1]["void"]["length"] == len(middle) - valid


def test_a_repair_interrupted_inside_its_entry_is_finished_by_running_it_again(paid, monkeypatch):
    valid = torn(paid)

    def crash_inside_entry(fd, chunk):
        os.write(fd, bytes(chunk[:len(spending.MARKER) + 1 + 40]))
        raise OSError("the process died")

    monkeypatch.setattr(spending, "_write", crash_inside_entry)
    with pytest.raises(OSError):
        spending.repair_tail(paid, note="first try")
    monkeypatch.setattr(spending, "_write", os.write)
    middle = data(paid)
    assert ledger(paid).damage == (valid, len(middle) - valid)
    spending.repair_tail(paid, note="second try")
    final = ledger(paid)
    assert data(paid).startswith(middle) and final.damage is None and final.head == 3


def test_an_entry_missing_only_its_newline_is_voided_and_never_counted(paid):
    # A reservation's line and its newline are one write, and a request is sent only after the whole write and the
    # flush. A reservation without its newline therefore sent nothing; voiding it is exact.
    table = spending.price_table(SETTINGS)
    entry = {"format": 1, "seq": 3, "at": "2026-12-18T00:00:00Z", "event": "reserve", "run": "d/1",
             "split": "development", "purpose": "a test", "cap_usd": "2.00", "policy": POLICY,
             "pricing": {"model": table["model"], "table_sha256": spending.table_sha256(table)}}
    torn(paid, spending.canonical(entry))
    assert ledger(paid).damage is not None and "d/1" not in ledger(paid).state.runs
    spending.repair_tail(paid, note="a reservation cut before its newline")
    assert ledger(paid).damage is None and "d/1" not in ledger(paid).state.runs


@pytest.mark.parametrize("after", ["another-entry", "wrong-repair"])
def test_a_marked_line_followed_by_anything_but_its_own_repair_is_fatal(paid, after):
    valid = torn(paid)
    marked = data(paid) + spending.MARKER + b"\n"
    entry = next_price_check(paid)  # the next sequence number, as if the damage had been skipped
    if after == "wrong-repair":
        entry = {"format": 1, "seq": entry["seq"], "at": entry["at"], "event": "repaired", "note": "n",
                 "void": {"offset": valid, "length": 1, "sha256": "0" * 64}}
    spending.ledger_path(paid).write_bytes(marked + spending.canonical(entry) + b"\n")
    found = ledger(paid)
    assert found.fatal and "not at the end" in found.fatal and found.damage is None


def test_damage_before_valid_entries_is_refused_and_can_only_be_set_aside_and_restored(paid):
    record_run(paid, "d/1", estimated="0.25")
    first, *rest = data(paid).split(b"\n", 1)
    spending.ledger_path(paid).write_bytes(first + b"\nnot an entry\n" + rest[0])
    assert ledger(paid).fatal and ledger(paid).damage is None
    with pytest.raises(NotAdmitted, match="set-aside"):
        spending.admit(paid, "development", SETTINGS)
    with pytest.raises(Refused, match="set-aside"):
        spending.repair_tail(paid, note="x")
    moved = spending.set_aside(paid, note="damaged in the middle")
    archived = spending.spending_dir(paid) / "archive" / moved["archived_as"]
    assert archived.is_file() and not spending.ledger_path(paid).exists()
    with pytest.raises(Refused, match="set aside"):
        spending.init(paid, note="from zero")
    entry = spending.restore(paid, archived, Decimal("2.25"), note="the valid part, and the Console for the rest")
    assert entry["source"]["used_length"] < entry["source"]["length"]
    assert ledger(paid).state.total() == Decimal("2.25")


# --- 4.2c Exported copies: older, equal and divergent -------------------------------------------------------


def export(root, name="dev-1") -> Path:
    folder = root / "results" / "development" / name
    folder.mkdir(parents=True)
    spending.copy_ledger(root, folder)
    return folder / "spending.jsonl"


def test_a_copy_equal_to_or_older_than_the_ledger_agrees_with_it(paid):
    copy = export(paid)
    spending.admit(paid, "development", SETTINGS)
    record_run(paid, "d/1", estimated="0.5")
    spending.admit(paid, "development", SETTINGS)
    assert json.loads(copy.with_name("spending.json").read_text())["head_seq"] == 2


def test_a_ledger_older_than_its_copy_is_refused_until_restored(paid):
    older = data(paid)
    record_run(paid, "d/1", estimated="0.5")
    copy = export(paid)
    spending.ledger_path(paid).write_bytes(older)  # as if an older ledger came back
    with pytest.raises(NotAdmitted, match="older than its exported copy"):
        spending.admit(paid, "development", SETTINGS)
    entry = spending.restore(paid, copy, Decimal("0"), note="the copy holds a later run")
    assert entry["appended_lines"] == 2 and ledger(paid).state.total() == Decimal("0.5")
    spending.admit(paid, "development", SETTINGS)


def test_a_lost_ledger_is_never_read_as_zero_and_comes_back_from_its_copy(paid):
    record_run(paid, "d/1", estimated="1.25")
    copy = export(paid)
    spending.ledger_path(paid).unlink()
    with pytest.raises(NotAdmitted, match="never means that nothing was spent"):
        spending.admit(paid, "development", SETTINGS)
    with pytest.raises(Refused, match="copies"):
        spending.init(paid, note="from zero")
    spending.restore(paid, copy, Decimal("0.75"), note="the Console shows $0.75 more")
    assert ledger(paid).state.total() == Decimal("2.00") and kinds(paid)[-1] == "restored"


def test_a_copy_with_another_history_is_reconciled_by_counting_every_run_of_both(paid):
    shared = data(paid)
    record_run(paid, "d/1", estimated="0.5")
    copy = export(paid)  # this history has d/1
    spending.ledger_path(paid).write_bytes(shared)  # another history: d/1 is missing, d/2 happens
    record_run(paid, "d/2", estimated="0.7")
    mine = data(paid)
    with pytest.raises(NotAdmitted, match="different histories"):
        spending.admit(paid, "development", SETTINGS)
    with pytest.raises(Refused, match="different histories"):
        spending.restore(paid, copy, Decimal("0"), note="x")
    entry = spending.reconcile(paid, copy, Decimal("0"), note="both histories count")
    assert entry["carried_allowance_usd"] == "0.5" and data(paid).startswith(mine)
    assert ledger(paid).state.total() == Decimal("1.2")
    spending.admit(paid, "development", SETTINGS)


def test_a_run_known_only_from_a_reconciled_copy_is_never_run_again(paid):
    # The review's case: d/1 ran on the copy's history only. After reconcile, nothing here may run d/1 again.
    shared = data(paid)
    record_run(paid, "d/1", estimated="0.5")
    copy = export(paid)
    spending.ledger_path(paid).write_bytes(shared)
    record_run(paid, "d/2", estimated="0.7")
    entry = spending.reconcile(paid, copy, Decimal("0"), note="d/1 ran on the other history")
    assert entry["copy_runs"] == ["d/1"] and ledger(paid).state.consumed == {"d/1": entry["seq"]}
    link = spending.recorded_link(paid, "d/1")
    assert link is not None and link["reconciled_seq"] == entry["seq"] and link["reserve_seq"] is None
    assert spending.recorded_link(paid, "d/3") is None
    before = data(paid)
    client = Scripted(answer(10, 5))
    with run(paid, key="d/1", client=client) as session:
        with pytest.raises(GateFault, match="never repeated"):
            session.messages.create(**request())
    assert client.calls == [] and data(paid) == before
    # A ledger that reserves a consumed key anyway is inconsistent, not a second run.
    table = spending.price_table(SETTINGS)
    forged = {"format": 1, "seq": ledger(paid).head + 1, "at": "2026-12-18T00:00:00Z", "event": "reserve",
              "run": "d/1", "split": "development", "purpose": "a test", "cap_usd": "2.00", "policy": POLICY,
              "pricing": {"model": table["model"], "table_sha256": spending.table_sha256(table)}}
    assert "reserved twice" in spending.parse(before + spending.canonical(forged) + b"\n").fatal


@pytest.mark.parametrize("split", ["development", "demo"])
def test_runs_that_each_history_reserved_after_the_split_count_twice_even_under_one_key(paid, split):
    # d/0 was reserved before the histories split: one run, counted once. Each history then ran its own d/1: two
    # runs, so both amounts count. Taking the larger of the two would count $0.70 and lose the copy's $0.50.
    # With the same split, both reservations can be the same bytes, written in the same second: one reservation
    # settled two ways is still two runs, since only a run's own process settles it, once.
    record_run(paid, "d/0", estimated="0.3")
    shared = data(paid)
    record_run(paid, "d/1", estimated="0.5")
    copy = export(paid)
    spending.ledger_path(paid).write_bytes(shared)
    record_run(paid, "d/1", split=split, estimated="0.7")
    entry = spending.reconcile(paid, copy, Decimal("0"), note="each history ran its own d/1")
    assert entry["carried_allowance_usd"] == "0.5" and entry["copy_runs"] == []
    assert ledger(paid).state.total() == Decimal("1.5")


def test_a_reconciled_entry_without_its_run_keys_is_not_an_entry(paid):
    entry = {"format": 1, "seq": ledger(paid).head + 1, "at": "2026-12-18T00:00:00Z", "event": "reconciled",
             "copy": {"ledger_id": "0" * 32, "head_seq": 1, "length": 1, "used_length": 1, "sha256": "0" * 64,
                      "path": "x"},
             "carried_allowance_usd": "0", "unrecorded_allowance_usd": "0", "copy_flags": [], "note": "n"}
    for runs in (None, ["d/1", "d/1"], ["not a key!"]):
        line = spending.canonical(entry if runs is None else {**entry, "copy_runs": runs})
        assert spending._entry(line, entry["seq"]) is None
    assert spending._entry(spending.canonical({**entry, "copy_runs": ["d/1"]}), entry["seq"]) is not None


def stop_at(monkeypatch, wanted):
    def stop(point):
        if point == wanted:
            raise OSError(f"the process died at {point}")
    monkeypatch.setattr(spending, "_fault", stop)


def older_ledger_and_newer_copy(root) -> Path:
    """A ledger that lacks a $1.00 run its exported copy holds."""
    older = data(root)
    record_run(root, "d/1", estimated="1.00")
    copy = export(root)
    spending.ledger_path(root).write_bytes(older)
    return copy


def test_a_restore_cut_off_after_the_copys_entries_never_leaves_them_counted_without_the_allowance(paid, monkeypatch):
    # The review's case: the write stopped after the copy's entries and before the `restored` entry. The ledger then
    # looked whole, counted $1 of the $24 intended, and admitted a run.
    copy = older_ledger_and_newer_copy(paid)

    def cut_after_the_copys_entries(fd, chunk):
        chunk = bytes(chunk)
        if b'"event":"restored"' not in chunk:
            return os.write(fd, chunk)
        cut = chunk.rfind(b"\n", 0, chunk.index(b'"event":"restored"')) + 1  # the start of the `restored` line
        os.write(fd, chunk[:cut])
        raise OSError("the process died before the restored entry")

    monkeypatch.setattr(spending, "_write", cut_after_the_copys_entries)
    with pytest.raises(OSError):
        spending.restore(paid, copy, Decimal("23.00"), note="the Console shows $23 more")
    monkeypatch.setattr(spending, "_write", os.write)
    assert ledger(paid) is None
    with pytest.raises(NotAdmitted, match="no spending ledger"):
        spending.admit(paid, "development", SETTINGS)
    assert any("before-restore" in name for name in spending.status(paid)["set_aside"])
    spending.restore(paid, copy, Decimal("23.00"), note="again, after the crash")
    assert ledger(paid).state.total() == Decimal("24.00") and kinds(paid)[-1] == "restored"
    spending.admit(paid, "holdout", SETTINGS)


@pytest.mark.parametrize("point", ["restore:set-aside", "create:written", "create:marked", "create:moved"])
def test_a_restore_killed_at_any_point_leaves_the_old_ledger_or_none_or_the_whole_new_one(paid, monkeypatch, point):
    copy = older_ledger_and_newer_copy(paid)
    old = data(paid)
    stop_at(monkeypatch, point)
    with pytest.raises(OSError):
        spending.restore(paid, copy, Decimal("23.00"), note="first try")
    monkeypatch.setattr(spending, "_fault", lambda point: None)
    found = ledger(paid)
    if found is None:
        with pytest.raises(NotAdmitted, match="no spending ledger"):
            spending.admit(paid, "development", SETTINGS)
        spending.restore(paid, copy, Decimal("23.00"), note="again, after the crash")
    else:
        assert found.data != old and found.state.total() == Decimal("24.00")  # the new ledger, whole
    assert ledger(paid).state.total() == Decimal("24.00")
    archived = sorted((spending.spending_dir(paid) / "archive").glob("ledger-*-before-restore.jsonl"))
    assert len(archived) == 1 and archived[0].read_bytes() == old  # the old ledger is kept, never deleted


def test_an_interrupted_restore_of_an_allowance_alone_must_restart_from_the_ledger_it_moved_aside(paid, monkeypatch):
    copy = export(paid)
    record_run(paid, "d/1", estimated="1.00")  # the ledger is newer than its copy
    stop_at(monkeypatch, "create:written")
    with pytest.raises(OSError):
        spending.restore(paid, copy, Decimal("5.00"), note="an allowance only")
    monkeypatch.setattr(spending, "_fault", lambda point: None)
    assert ledger(paid) is None
    with pytest.raises(Refused, match="holds entries that spending.jsonl lacks"):
        spending.restore(paid, copy, Decimal("5.00"), note="from the older copy")  # would lose d/1
    archived = next((spending.spending_dir(paid) / "archive").glob("ledger-*-before-restore.jsonl"))
    spending.restore(paid, archived, Decimal("5.00"), note="from the ledger the restore moved aside")
    assert ledger(paid).state.total() == Decimal("6.00")


def test_init_never_starts_again_when_the_ledger_file_is_missing_and_nothing_else_is_left(paid, capsys):
    record_run(paid, "d/1", estimated="1.25")
    lost = ledger(paid).state.ledger_id
    spending.ledger_path(paid).unlink()  # no exported copy and nothing in archive/
    with pytest.raises(Refused, match="created here before"):
        spending.init(paid, note="from zero")
    with pytest.raises(Refused, match="created here before"):
        spending.init(paid, note="from zero", allowance=Decimal("0"), replaces="f" * 32)
    with pytest.raises(Refused, match="needs --unrecorded-allowance-usd"):
        spending.init(paid, note="lost for good", replaces=lost)
    code, said = command(paid, capsys, "init", "--note", "lost", "--replaces-missing-ledger", lost)
    assert code == 2 and "needs --unrecorded-allowance-usd" in said["reason"] and ledger(paid) is None
    code, opened = command(paid, capsys, "init", "--note", "lost for good", "--replaces-missing-ledger", lost,
                           "--unrecorded-allowance-usd", "1.25")
    assert code == 0 and opened["note"] == f"Replaces the missing ledger {lost}. lost for good"
    assert ledger(paid).state.total() == Decimal("1.25")
    assert spending.read_marker(paid) == [lost, opened["ledger_id"]]
    assert spending.status(paid)["ledgers_created_here"] == [lost, opened["ledger_id"]]


def test_an_unreadable_marker_never_counts_as_no_marker(tmp_path):
    root = bare_root(tmp_path)
    spending.init(root, note="first")
    spending.ledger_path(root).unlink()
    spending.marker_path(root).write_text("{not json", encoding="utf-8")
    with pytest.raises(Refused, match="cannot be read"):
        spending.init(root, note="again")
    assert spending.marker_path(root).read_text(encoding="utf-8") == "{not json"


def test_an_init_killed_after_its_marker_leaves_no_ledger_and_init_refuses_until_told(tmp_path, monkeypatch):
    root = bare_root(tmp_path)
    stop_at(monkeypatch, "create:marked")
    with pytest.raises(OSError):
        spending.init(root, note="first try")
    monkeypatch.setattr(spending, "_fault", lambda point: None)
    assert ledger(root) is None and len(spending.read_marker(root)) == 1
    with pytest.raises(Refused, match="created here before"):
        spending.init(root, note="second try")
    spending.init(root, note="the first try never finished", allowance=Decimal("0"),
                  replaces=spending.read_marker(root)[0])
    assert ledger(root).head == 1


def test_only_creating_a_ledger_writes_the_marker():
    tree = ast.parse((SCRIPTS / "spending.py").read_text(encoding="utf-8"))
    writers = {function.name for function in ast.walk(tree) if isinstance(function, ast.FunctionDef)
               for node in ast.walk(function) if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
               and node.func.id == "_mark"}
    assert writers == {"_create"}


def test_a_copy_that_does_not_match_its_description_is_refused(paid):
    copy = export(paid)
    meta = copy.with_name("spending.json")
    meta.write_text(json.dumps({**json.loads(meta.read_text()), "head_seq": 1}), encoding="utf-8")
    with pytest.raises(NotAdmitted, match="does not match"):
        spending.admit(paid, "development", SETTINGS)


# --- 4.2c status reads only -----------------------------------------------------------------------------------


def test_status_writes_nothing_and_says_whether_a_run_would_start(paid):
    record_run(paid, "d/1", settled=False)
    folder = spending.spending_dir(paid)
    before = {path: path.read_bytes() for path in folder.rglob("*") if path.is_file()}
    report = spending.status(paid)
    assert {path: path.read_bytes() for path in folder.rglob("*") if path.is_file()} == before
    assert report["counted_usd"] == "2.00" and report["open_runs"] == ["d/1"]
    assert report["admission"]["development"] == "a run would be admitted"
    assert report["historical_usd"]["phase_3"] == "0.678424"


def test_status_while_another_process_holds_the_lock_reports_it_and_changes_nothing(paid, capsys):
    holder = subprocess.Popen([sys.executable, "-c", HOLD_LOCK, str(SCRIPTS), str(paid)], stdout=subprocess.PIPE,
                              text=True)
    try:
        assert holder.stdout.readline().strip() == "held"
        before = data(paid)
        assert spending.main(["status"], root=paid) == 1
        assert json.loads(capsys.readouterr().out)["type"] == "busy" and data(paid) == before
    finally:
        holder.kill()
        holder.wait(timeout=30)


# --- 4.2c The commands, as the owner types them -------------------------------------------------------------


def command(root, capsys, *argv) -> tuple[int, dict]:
    """`python scripts/spending.py <argv>`, run in this process on `root`, and what it printed."""
    code = spending.main(list(argv), root=root)
    return code, json.loads(capsys.readouterr().out)


def test_activation_runs_from_the_command_line_and_each_option_reaches_its_field(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(spending, "PAID_EXECUTION", False)  # the steps before activation
    root = bare_root(tmp_path)
    (root / "agent").mkdir()
    (root / "agent" / "settings.json").write_text(json.dumps(SETTINGS), encoding="utf-8")
    code, shown = command(root, capsys, "status")
    assert code == 0 and shown["ledger"] == {"present": False} and shown["paid_execution"] is False
    assert shown["admission"]["development"].startswith("paid execution is off")
    code, opened = command(root, capsys, "init", "--note", "activation", "--unrecorded-allowance-usd", "0.25")
    assert code == 0 and (opened["event"], opened["note"], opened["unrecorded_allowance_usd"]) == (
        "open", "activation", "0.25")
    before = data(root)
    code, table = command(root, capsys, "check-prices")
    assert code == 0 and table["last_checked_on"] is None and data(root) == before
    day = spending.today().isoformat()
    code, checked = command(root, capsys, "check-prices", "--table-sha256", table["table_sha256"], "--source",
                            "the price list", "--checked-on", day, "--source-date", "2026-11-03", "--note", "all four")
    assert code == 0 and {key: checked[key] for key in ("table_sha256", "source", "checked_on", "source_date", "note")} \
        == {"table_sha256": table["table_sha256"], "source": "the price list", "checked_on": day,
            "source_date": "2026-11-03", "note": "all four"}
    enable(monkeypatch)
    flagged = record_run(root, "d/1", estimated="0.5", exceeded=True)
    code, shown = command(root, capsys, "status")
    assert shown["flags_waiting_for_review"] == [{"seq": flagged["seq"], "flags": "run d/1"}]
    assert f"review --seq {flagged['seq']}" in shown["admission"]["development"]
    code, reviewed = command(root, capsys, "review", "--seq", str(flagged["seq"]), "--note", "matches the Console")
    assert code == 0 and (reviewed["flag_seq"], reviewed["note"]) == (flagged["seq"], "matches the Console")
    code, shown = command(root, capsys, "status")
    assert shown["admission"] == {"development": "a run would be admitted", "holdout": "a run would be admitted"}
    assert (shown["counted_usd"], shown["allowances_usd"]) == ("0.75", "0.25")


def test_the_recovery_commands_run_from_the_command_line(paid, capsys):
    older = data(paid)
    record_run(paid, "d/1", estimated="0.5")
    copy = export(paid)
    spending.ledger_path(paid).write_bytes(older)  # an older ledger came back
    code, restored = command(paid, capsys, "restore", "--from", str(copy), "--unrecorded-allowance-usd", "0.1",
                             "--note", "the copy is newer")
    assert code == 0 and (restored["appended_lines"], restored["unrecorded_allowance_usd"]) == (2, "0.1")
    assert restored["source"]["path"] == "results/development/dev-1/spending.jsonl"
    shared = data(paid)
    record_run(paid, "d/2", estimated="0.7")
    other = export(paid, "dev-2")  # this history has d/2
    spending.ledger_path(paid).write_bytes(shared)  # and this one d/3
    record_run(paid, "d/3", estimated="0.2")
    code, reconciled = command(paid, capsys, "reconcile", "--copy", str(other), "--note", "both count")
    assert code == 0 and (reconciled["carried_allowance_usd"], reconciled["note"]) == ("0.7", "both count")
    assert ledger(paid).state.total() == Decimal("1.5")
    torn(paid)
    code, repaired = command(paid, capsys, "repair-tail", "--note", "a torn line")
    assert code == 0 and repaired["event"] == "repaired" and ledger(paid).damage is None
    first, rest = data(paid).split(b"\n", 1)
    spending.ledger_path(paid).write_bytes(first + b"\nnot an entry\n" + rest)
    code, moved = command(paid, capsys, "set-aside", "--note", "damaged in the middle")
    assert code == 0 and not spending.ledger_path(paid).exists()
    assert (spending.spending_dir(paid) / "archive" / moved["archived_as"]).is_file()


@pytest.mark.parametrize("argv, match", [
    (["init", "--note", "again"], "a ledger exists"),
    (["check-prices", "--table-sha256", "0" * 64, "--source", "s", "--checked-on", "2026-12-01", "--note", "n"],
     "not the current price table"),
    (["review", "--seq", "1", "--note", "n"], "not a flag"),
    (["restore", "--from", "MISSING", "--unrecorded-allowance-usd", "0", "--note", "n"], "FileNotFoundError"),
    (["restore", "--from", "COPY", "--unrecorded-allowance-usd", "-1", "--note", "n"], "not an amount"),
    (["restore", "--from", "COPY", "--unrecorded-allowance-usd", "1e3", "--note", "n"], "not an amount"),
    (["reconcile", "--copy", "COPY", "--note", "n"], "part of the ledger already"),
    (["repair-tail", "--note", "n"], "nothing to repair"),
    (["set-aside", "--note", "n"], "only for a ledger damaged"),
])
def test_a_refused_command_exits_2_says_why_and_writes_nothing(paid, capsys, argv, match):
    copy = export(paid)
    argv = [str(paid / "missing.jsonl") if arg == "MISSING" else str(copy) if arg == "COPY" else arg for arg in argv]
    before = data(paid)
    code, said = command(paid, capsys, *argv)
    assert code == 2 and said["type"] == "refused" and re.search(match, said["reason"])
    assert data(paid) == before


def test_restore_cannot_be_run_without_an_explicit_allowance(paid, capsys):
    # What the copy lacks is the owner's judgement from the Console: there is no default to forget.
    with pytest.raises(SystemExit) as stopped:
        spending.main(["restore", "--from", "x.jsonl", "--note", "n"], root=paid)
    assert stopped.value.code == 2 and "--unrecorded-allowance-usd" in capsys.readouterr().err


# --- 4.2d The limit per run ---------------------------------------------------------------------------------


def measured(value) -> int:
    return len(spending._measured(value))


def fixed_part(sent: dict) -> dict:
    return {key: sent.get(key) for key in ("system", "tools", "output_config", "cache_control")}


def test_the_first_request_is_bounded_by_its_measured_size_and_priced_at_the_dearest_input_rate(paid):
    sent = request("hello")
    with run(paid, client=Scripted(answer(10, 5))) as session:
        session.messages.create(**sent)
        bound = measured(fixed_part(sent)) + measured(sent["messages"]) + 1000
        assert session.last_request["input_bound_tokens"] == bound
        assert Decimal(session.last_request["predicted_max_usd"]) == (bound * Decimal("5.0") + 100 * Decimal("20.0")) / 1_000_000


def conversation(session, *texts, max_tokens=100):
    """One request a text, each extending the conversation by the answer and a new message, as investigate.py does."""
    messages = []
    for text in texts:
        messages.append({"role": "user", "content": [{"type": "text", "text": text}]})
        response = session.messages.create(**{**request(max_tokens=max_tokens), "messages": messages})
        messages.append({"role": "assistant", "content": list(response["content"])})
    return messages


def test_a_later_request_is_bounded_by_the_last_answer_and_the_new_messages(paid):
    with run(paid, client=Scripted(answer(400, 30), answer(10, 5))) as session:
        conversation(session, "first", "second")
        new = [{"role": "user", "content": [{"type": "text", "text": "second"}]}]
        assert session.last_request["input_bound_tokens"] == 400 + 30 + measured(new) + 1000


@pytest.mark.parametrize("change, match", [
    ({"max_tokens": None}, "max_tokens"), ({"max_tokens": 16001}, "max_tokens"), ({"max_tokens": 0}, "max_tokens"),
    ({"speed": "fast"}, "speed"), ({"service_tier": "priority"}, "service_tier"),
    ({"thinking": {"type": "adaptive"}}, "thinking"), ({"model": "claude-another-model"}, "prices are for"),
    ({"cache_control": {"type": "ephemeral", "ttl": "1h"}}, "5-minute"),
    ({"output_config": {"effort": "high", "task_budget": 5}}, "output_config"),
    ({"messages": [{"role": "user", "content": [{"type": "image", "source": {}}]}]}, "image"),
    ({"messages": [{"role": "user", "content": [{"type": "text", "text": object()}]}]}, "cannot be measured"),
    ({"messages": [{"role": "assistant", "content": "prefill"}]}, "user message"),
])
def test_a_request_the_limiter_cannot_bound_is_never_sent(paid, change, match):
    client = Scripted()
    with run(paid, client=client) as session:
        with pytest.raises(GateFault, match=match):
            session.messages.create(**{**request(), **change})
    assert client.calls == [] and "reserve" not in kinds(paid)


def test_a_conversation_changed_rather_than_extended_is_never_sent(paid):
    client = Scripted(answer(10, 5))
    with run(paid, client=client) as session:
        messages = conversation(session, "first")
        with pytest.raises(GateFault, match="changed during the run"):
            session.messages.create(**{**request(), "system": [{"type": "text", "text": "other"}], "messages": messages
                                       + [{"role": "user", "content": "next"}]})
        with pytest.raises(GateFault, match="changed rather than extended"):
            session.messages.create(**{**request(), "messages": messages[:1] + [{"role": "user", "content": "x"}]})
    assert len(client.calls) == 1


def test_a_request_predicted_to_end_exactly_at_the_cap_is_sent_and_one_byte_more_is_not(paid):
    # predicted = (bound x $5 + 100 x $20) / 1M = $2.00 exactly when the bound is 399,600 tokens.
    empty = request("")
    length = 399_600 - 1000 - measured(fixed_part(empty)) - measured(empty["messages"])
    client = Scripted(answer(10, 5))
    with run(paid, client=client) as session:
        with pytest.raises(OverRunLimit, match="was not sent"):
            session.messages.create(**request("x" * (length + 1)))
        assert "reserve" not in kinds(paid)
        session.messages.create(**request("x" * length))
        assert Decimal(session.last_request["predicted_max_usd"]) == Decimal("2.00")
    assert len(client.calls) == 1


def test_the_cap_holds_across_a_runs_requests(paid):
    with run(paid, client=Meter()) as session:
        spend(session, "1.5")
        assert session.estimated == Decimal("1.5")
        messages = session.previous[0] + [{"role": "assistant", "content": session.previous[1]["content"]},
                                          {"role": "user", "content": [{"type": "text", "text": "more"}]}]
        with pytest.raises(OverRunLimit, match=r"\$0\.50* left"):
            session.messages.create(**{**request(max_tokens=16000), "messages": messages})
    settle = ledger(paid).entries[-1]
    assert (settle["requests_sent"], settle["counted_usd"]) == (1, "1.5")


class Honest(Scripted):
    """Answers as the API may: no more input than the conversation sent, split any way between the cache and the
    rest, and output up to max_tokens. A third of the answers take everything allowed, at the dearest input price."""

    def __init__(self, rng):
        super().__init__()
        self.rng, self.size = rng, None  # size: the input and output tokens of the last answer

    def create(self, **request):
        self.calls.append(request)
        rng, messages, limit = self.rng, request["messages"], request["max_tokens"]
        if self.size is None:
            fixed = {key: request.get(key) for key in ("system", "tools", "output_config", "cache_control")}
            bound = measured(fixed) + measured(messages) + spending.ALLOWANCE_TOKENS
        else:
            bound = self.size + measured(messages[-1:]) + spending.ALLOWANCE_TOKENS
        if rng.random() < 1 / 3:  # everything allowed: the answer costs exactly its predicted maximum
            total, output, read, written = bound, limit, 0, bound
        else:
            total, output = rng.randint(1, bound), rng.choice([limit, rng.randint(0, limit)])
            read = rng.randint(0, total)
            written = rng.randint(0, total - read)
        self.size = total + output
        return answer(total - read - written, output, cache_creation_input_tokens=written, cache_read_input_tokens=read)


def test_random_answers_from_a_fixed_seed_never_take_a_run_past_its_cap(paid, monkeypatch):
    # Whatever the API answers within its own limits, a run's estimate stays within its cap, its last request
    # included, and nothing is flagged.
    monkeypatch.setattr(spending, "PROJECT_BUDGET_USD", Decimal("1000"))  # the limit per run is under test here
    rng, highest = random.Random(20261218), Decimal(0)
    for number in range(30):
        client = Honest(rng)
        with run(paid, key=f"random/{number}", client=client) as session:
            messages = []
            for _ in range(200):
                messages.append({"role": "user", "content": [{"type": "text", "text": "x" * rng.randint(1, 20_000)}]})
                try:
                    response = session.messages.create(**{**request(max_tokens=rng.randint(1, 16000)),
                                                          "messages": messages})
                except OverRunLimit:
                    break
                assert session.estimated <= session.cap
                messages.append({"role": "assistant", "content": list(response["content"])})
            else:
                pytest.fail("200 requests and none refused")
        settle = ledger(paid).entries[-1]
        assert settle["requests_sent"] == settle["requests_answered"] == len(client.calls)
        assert (settle["prediction_exceeded"], settle["pricing_problem"]) == (False, False)
        assert Decimal(settle["counted_usd"]) <= Decimal("2.00")
        highest = max(highest, Decimal(settle["counted_usd"]))
    assert highest > Decimal("1.9")  # runs came within cents of the cap: the limit was reached, not avoided


@pytest.mark.parametrize("response, flag", [
    (answer(2_000_000, 5), "prediction_exceeded"),
    (answer(10, 101), "prediction_exceeded"),
    (answer(10, 5, model="claude-another-model"), "pricing_problem"),
    (answer(10, 5, service_tier="priority"), "pricing_problem"),
    (answer(10, 5, speed="fast"), "pricing_problem"),
    (answer(10, 5, inference_geo="us"), "pricing_problem"),
    (answer(10, 5, cache_creation={"ephemeral_1h_input_tokens": 50, "ephemeral_5m_input_tokens": 0}), "pricing_problem"),
    (answer(10, 5, server_tool_use={"web_search_requests": 1, "web_fetch_requests": 0}), "pricing_problem"),
    ({**answer(10, 5), "usage": None}, "pricing_problem"),
    (answer(-1, 5), "pricing_problem"),
])
def test_a_response_beyond_its_prediction_or_the_price_table_stops_the_run_and_flags_it(paid, response, flag):
    client = Scripted(response)
    with run(paid, client=client) as session:
        session.messages.create(**request(max_tokens=100))  # returned: it was paid for
        with pytest.raises(GateFault, match="owner reviews"):
            session.messages.create(**request(max_tokens=100))
    settle = ledger(paid).entries[-1]
    assert settle[flag] is True and settle["problems"] and len(client.calls) == 1
    if flag == "pricing_problem":
        assert Decimal(settle["counted_usd"]) >= Decimal("2.00")  # an unpriced response counts at least the cap
    with pytest.raises(NotAdmitted, match="review"):
        spending.admit(paid, "development", SETTINGS)


def test_a_run_counts_its_estimate_and_the_predicted_maximum_of_what_went_unanswered(paid):
    client = Scripted(answer(1000, 100), RuntimeError("connection reset"))
    with run(paid, client=client) as session:
        with pytest.raises(RuntimeError):
            conversation(session, "first", "second")
        predicted = Decimal(session.last_request["predicted_max_usd"])
    settle = ledger(paid).entries[-1]
    estimate = (1000 * Decimal("4.0") + 100 * Decimal("20.0")) / 1_000_000
    assert (Decimal(settle["estimated_cost_usd"]), Decimal(settle["unanswered_predicted_usd"])) == (estimate, predicted)
    assert Decimal(settle["counted_usd"]) == estimate + predicted and (settle["requests_sent"], settle["requests_answered"]) == (2, 1)


def test_an_interrupted_run_settles_its_estimate_and_the_request_in_flight(paid):
    with pytest.raises(KeyboardInterrupt):
        with run(paid, client=Scripted(KeyboardInterrupt())) as session:
            session.messages.create(**request())
    settle = ledger(paid).entries[-1]
    assert (settle["ended"], settle["requests_sent"], settle["requests_answered"]) == ("interrupted", 1, 0)
    assert Decimal(settle["counted_usd"]) == Decimal(settle["unanswered_predicted_usd"]) > 0


def test_a_run_that_sends_nothing_writes_nothing(paid):
    before = data(paid)
    with run(paid, client=Scripted()):
        pass
    assert data(paid) == before


def test_a_run_key_is_never_used_twice(paid):
    with run(paid, client=Scripted(answer(10, 5))) as session:
        session.messages.create(**request())
    client = Scripted(answer(10, 5))
    with run(paid, client=client) as session:
        with pytest.raises(GateFault, match="never repeated"):
            session.messages.create(**request())
    assert client.calls == []


def test_investigate_stops_before_a_request_that_could_pass_the_cap(paid, tmp_path):
    settings = {**SETTINGS, "max_cost_usd": 0.01}
    client = Scripted()
    with run(paid, settings=settings, client=client) as session:
        record = investigate.investigate(Bundle(make_bundle(tmp_path / "bundle")), tmp_path / "out", settings, "PROMPT",
                                         session, secrets=session.secrets)
    assert (record["status"], record["limit_reached"], record["turns"]) == ("budget_exhausted", "cost", 0)
    assert record["api_requests"] == {"sent": 0, "answered": 0} and client.calls == []


def test_investigate_never_asks_for_more_than_16000_output_tokens(paid, tmp_path):
    settings = {**SETTINGS, "max_tokens_per_turn": 16001}
    client = Scripted()
    with run(paid, client=client) as session:
        record = investigate.investigate(Bundle(make_bundle(tmp_path / "bundle")), tmp_path / "out", settings, "PROMPT",
                                         session, secrets=session.secrets)
    assert record["status"] == "invalid" and "max_tokens" in record["reason"] and client.calls == []
    assert record["api_requests"] == {"sent": 0, "answered": 0}


def test_investigate_runs_through_the_gate_and_records_its_run(paid, tmp_path, capsys):
    bundle = make_bundle(tmp_path / "bundle")
    code = investigate.main(["--bundle", str(bundle), "--output", str(tmp_path / "out")], root=paid,
                            client=Scripted(answer(1000, 50, stop="end_turn"), answer(1000, 50, stop="end_turn")))
    assert code == 1  # no report: the stand-in never submits one
    run_record = json.loads((tmp_path / "out" / "run.json").read_text(encoding="utf-8"))
    settle = ledger(paid).entries[-1]
    assert settle["run"].startswith("investigate/out/") and settle["requests_sent"] == 2
    assert Decimal(str(run_record["cost_usd"])) == Decimal(settle["estimated_cost_usd"]).quantize(Decimal("0.000001"))
    assert KEY not in capsys.readouterr().out


def test_investigate_is_refused_while_another_process_holds_the_lock_and_writes_nothing(paid, tmp_path, capsys):
    bundle, output = make_bundle(tmp_path / "bundle"), tmp_path / "out"
    holder = subprocess.Popen([sys.executable, "-c", HOLD_LOCK, str(SCRIPTS), str(paid)], stdout=subprocess.PIPE,
                              text=True)
    try:
        assert holder.stdout.readline().strip() == "held"
        before, client = data(paid), Scripted()
        code = investigate.main(["--bundle", str(bundle), "--output", str(output)], root=paid, client=client)
        said = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
        assert code == 2 and said["reason"] == spending.BUSY and client.calls == []
        assert data(paid) == before and not output.exists()
    finally:
        holder.kill()
        holder.wait(timeout=30)


# --- Crashes: a paid run killed at each point ---------------------------------------------------------------

KILL = r"""
import os, sys
sys.path[:0] = [sys.argv[1], sys.argv[2]]
import spending
from paid_helpers import SETTINGS, Scripted, answer, request
root, point = sys.argv[3], sys.argv[4]
spending.PAID_EXECUTION, spending.PROVIDER_LIMIT_DECISION = True, "tests"

def die():
    os._exit(9)  # no clean-up of any kind, as in a crash

real_write = os.write

def write(fd, chunk):
    if point.startswith("torn-") and ('"event":"' + point[5:] + '"').encode() in bytes(chunk):
        real_write(fd, bytes(chunk[:30]))
        die()
    return real_write(fd, chunk)

def respond(sent):
    if point == "in-flight":
        die()
    return answer(1000, 100)

spending._write = write
spending._fault = lambda name: die() if name == point else None
with spending.paid_run(root, "kill/1", "demo", "a kill test", SETTINGS, client=Scripted(respond)) as session:
    session.messages.create(**request("hello", max_tokens=100))
print("it did not die")
"""


@pytest.mark.parametrize("point, damaged, counted", [
    ("torn-reserve", True, None),       # killed while writing the reservation: nothing was sent
    ("reserve:durable", False, "2.00"),  # after the durable reservation, before the request
    ("in-flight", False, "2.00"),        # after the request was sent, before its answer
    ("settle:before", False, "2.00"),    # after the answer, before the settlement
    ("torn-settle", True, "2.00"),       # while writing the settlement
    ("settle:durable", False, "0.006"),  # after the settlement: it counts what the answer cost
])
def test_a_paid_run_killed_at_any_point_is_counted_conservatively_and_never_sent_again(paid, point, damaged, counted):
    done = subprocess.run([sys.executable, "-c", KILL, str(SCRIPTS), str(TESTS), str(paid), point],
                          capture_output=True, text=True, timeout=120)
    assert done.returncode == 9, done.stdout + done.stderr
    found = ledger(paid)
    assert (found.damage is not None) is damaged and found.fatal is None
    if damaged:
        with pytest.raises(NotAdmitted, match="repair-tail"):
            spending.admit(paid, "demo", SETTINGS)
        spending.repair_tail(paid, note=f"killed at {point}")
    runs = ledger(paid).state.runs
    if counted is None:
        assert "kill/1" not in runs and ledger(paid).state.total() == 0
        return
    assert ledger(paid).state.counted(runs["kill/1"]) == Decimal(counted)
    client = Scripted(answer(10, 5))
    with run(paid, key="kill/1", client=client) as session:  # the same run is never sent again
        with pytest.raises(GateFault, match="never repeated"):
            session.messages.create(**request())
    assert client.calls == []


INVESTIGATE_KILL = r"""
import os, sys
sys.path[:0] = [sys.argv[1], sys.argv[2]]
import bundle_tools, investigate, spending
from paid_helpers import Scripted
bundle, output, root, point = sys.argv[3:7]
spending.PAID_EXECUTION, spending.PROVIDER_LIMIT_DECISION = True, "tests"

def die(*arguments, **options):
    os._exit(9)  # no clean-up of any kind, as in a crash

if point == "before-request":
    bundle_tools.briefing = die  # inside the paid run, while the first request is being built
investigate.main(["--bundle", bundle, "--output", output], root=root, client=Scripted(die))
print("it did not die")
"""


@pytest.mark.parametrize("point, counted", [("before-request", None), ("in-flight", "2.00")])
def test_investigate_killed_before_or_during_its_first_request_is_counted_conservatively(paid, tmp_path, point,
                                                                                         counted):
    bundle, before = make_bundle(tmp_path / "bundle"), data(paid)
    done = subprocess.run([sys.executable, "-c", INVESTIGATE_KILL, str(SCRIPTS), str(TESTS), str(bundle),
                           str(tmp_path / "out"), str(paid), point], capture_output=True, text=True, timeout=120)
    assert done.returncode == 9, done.stdout + done.stderr
    found = ledger(paid)
    assert found.damage is None and found.fatal is None
    if counted is None:
        assert data(paid) == before  # nothing was reserved, so nothing can have been sent
        return
    (key,) = found.state.open_runs()  # a new run of investigate.py has a key of its own: this one is never resumed
    assert key.startswith("investigate/out/") and found.state.counted(found.state.runs[key]) == Decimal(counted)
    assert spending.status(paid)["open_runs"] == [key]
