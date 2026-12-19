"""The one-shot baseline (scripts/baseline_oneshot.py): one model call, no tools, structured output.

No test here calls the Claude API. A scripted stand-in answers, and the paid tests send through the real
spending gate in a test's own folder. The bundle is the hand-made shop of agent_bundle.py.
"""

import json
import re
import typing
from decimal import Decimal
from pathlib import Path

import pytest
from agent_bundle import good_report, make_bundle, write
from paid_helpers import KEY, SETTINGS, Scripted, enable, make_paid_root
from test_investigate import FakeClient, reply, text

import baseline_oneshot as oneshot
import spending
from bundle_tools import DIFF_INLINE_CHARS, Bundle
from drift_schema import Citation, Classification, Finding, Report
from report_rules import check_report

ROOT = Path(__file__).resolve().parents[1]
PROMPT = (ROOT / "agent" / "oneshot_prompt.md").read_text(encoding="utf-8")
API_KEY = "sk-ant-oneshot-test-key-never-written"


@pytest.fixture
def bundle(tmp_path) -> Path:
    root = make_bundle(tmp_path / "bundle")
    write(root / "after" / "src" / "shop" / "other.py", "UNCHANGED_SOURCE = 1\n")
    write(root / "after" / "tests" / "test_app.py", "TEST_SOURCE = 1\n")
    write(root / "before" / "docs" / "old.md", "BEFORE_ONLY_DOC\n")
    write(root / "after" / "docs" / "guide.md", "# Guide\n\nAsk a Clerk for help.\n")
    return root


def answer(report=None, stop="end_turn", tokens=(5000, 800), thinking=False):
    blocks = ([{"type": "thinking", "thinking": "private reasoning", "signature": "sig"}] if thinking else [])
    blocks.append(text(json.dumps(report if report is not None else good_report())))
    return reply(*blocks, stop=stop, tokens=tokens)


def run(bundle: Path, output: Path, *script, secrets=(API_KEY,)):
    client = FakeClient(*script)
    record = oneshot.investigate(Bundle(bundle), output, SETTINGS, PROMPT, client, secrets=secrets)
    return record, client


def files(output: Path) -> dict:
    return {p.name: p.read_text(encoding="utf-8") for p in sorted(output.iterdir())}


# --- The context: what the model is given --------------------------------------------------------------------------


def test_the_context_holds_the_briefing_the_docs_the_changed_source_and_the_failing_tests(bundle):
    context = oneshot.context(Bundle(bundle))
    assert "Reading items now requires the Clerk role." in context               # pr.md
    assert "## What the deterministic comparison found: comparison.json" in context  # the briefing's summary
    assert "## Changed-line coverage: coverage.json" in context
    assert "    6| +ALLOWED = ['Clerk']" in context                               # the diff, numbered
    for heading, line in [("### pr.md", "    3| Reading items now requires the Clerk role."),
                          ("### after/docs/items.md", "    5| **Access:** any reader."),
                          ("### after/docs/guide.md", "    3| Ask a Clerk for help."),
                          ("### after/src/shop/app.py", "    1| ALLOWED = ['Clerk']")]:
        assert heading in context and line in context.split(heading, 1)[1]
    failing = context.split("### test-results.json", 1)[1]
    assert "tests.test_app::test_reader_lists" in failing and "assert 403 == 200" in failing
    assert "test_clerk_lists" not in failing


def test_the_context_leaves_out_what_the_one_shot_is_not_given(bundle):
    context = oneshot.context(Bundle(bundle))
    for absent in ("UNCHANGED_SOURCE", "TEST_SOURCE", "BEFORE_ONLY_DOC", "kettle", "## Files in the bundle",
                   "run_started"):
        assert absent not in context, absent


def test_a_test_file_the_diff_changes_is_not_given_whole(bundle):
    diff = (bundle / "change.diff").read_text(encoding="utf-8") + (
        "diff --git a/tests/test_app.py b/tests/test_app.py\n--- a/tests/test_app.py\n+++ b/tests/test_app.py\n"
        "@@ -1 +1 @@\n-OLD = 1\n+NEW = 1\n")
    write(bundle / "change.diff", diff)
    context = oneshot.context(Bundle(bundle))
    assert "+NEW = 1" in context and "TEST_SOURCE" not in context and "### after/tests/" not in context


def test_failing_records_that_are_not_adjacent_are_given_with_a_gap_between_them(bundle):
    results = [{"test": "tests.test_app::test_one", "outcome": "failed", "message": "first failure"},
               {"test": "tests.test_app::test_two", "outcome": "passed"},
               {"test": "tests.test_app::test_three", "outcome": "error", "message": "third failure"}]
    write(bundle / "test-results.json", json.dumps(results, indent=2) + "\n")
    failing = oneshot.context(Bundle(bundle)).split(oneshot.TESTS_HEADING, 1)[1]
    first, rest = failing.split("first failure", 1)
    assert "  ...\n" in rest.split("third failure", 1)[0] and "test_two" not in failing
    lines = (bundle / "test-results.json").read_text(encoding="utf-8").splitlines()
    number = next(n for n, line in enumerate(lines, 1) if "third failure" in line)
    assert f"{number:>5}| {lines[number - 1]}" in failing


def test_a_diff_too_long_for_the_briefing_is_given_in_full(bundle):
    long_diff = (bundle / "change.diff").read_text(encoding="utf-8") + "".join(
        f"+# filler line {n}\n" for n in range(DIFF_INLINE_CHARS // 15))
    write(bundle / "change.diff", long_diff)
    context = oneshot.context(Bundle(bundle))
    last = len(long_diff.splitlines())
    assert f"{last:>5}| +# filler line {DIFF_INLINE_CHARS // 15 - 1}" in context.split("### change.diff", 1)[1]
    assert "Read it with read_file" not in context


def test_the_context_is_the_same_twice_and_names_no_folder(bundle):
    first, second = oneshot.context(Bundle(bundle)), oneshot.context(Bundle(bundle))
    assert first == second
    assert str(bundle) not in first and str(bundle).replace("\\", "/") not in first


def test_the_record_names_every_file_the_context_is_built_from_and_no_other(bundle, tmp_path):
    record, _ = run(bundle, tmp_path / "out", answer())
    assert record["context_files"] == ["pr.md", "change.diff", "comparison.json", "test-results.json",
                                       "after/docs/guide.md", "after/docs/items.md", "after/src/shop/app.py"]
    write(bundle / "test-results.json", json.dumps([{"test": "t::ok", "outcome": "passed"}]) + "\n")
    assert "test-results.json" in oneshot.context_files(Bundle(bundle))  # its summary is in the briefing


# --- The request ---------------------------------------------------------------------------------------------------


def test_one_request_with_no_tools_the_agents_model_and_effort_and_the_report_schema(bundle, tmp_path):
    record, client = run(bundle, tmp_path / "out", answer())
    (request,) = client.calls
    assert set(request) == {"model", "max_tokens", "system", "messages", "output_config"}
    assert request["model"] == SETTINGS["model"] and request["max_tokens"] == SETTINGS["max_tokens_per_turn"]
    assert request["output_config"] == {"effort": SETTINGS["effort"],
                                        "format": {"type": "json_schema", "schema": oneshot.REPORT_SCHEMA}}
    assert request["system"] == [{"type": "text", "text": PROMPT}]
    assert request["messages"] == [{"role": "user", "content": [{"type": "text",
                                                                 "text": oneshot.context(Bundle(bundle))}]}]


def test_every_byte_sent_is_recorded(bundle, tmp_path):
    record, client = run(bundle, tmp_path / "out", answer())
    out = files(tmp_path / "out")
    assert json.loads(out["request.json"]) == client.calls[0]
    assert out["context.md"] == oneshot.context(Bundle(bundle))
    sha = oneshot.sha256
    assert record["request_sha256"] == sha(out["request.json"].encode("utf-8"))
    assert record["context_sha256"] == sha(out["context.md"].encode("utf-8"))
    assert record["prompt_sha256"] == sha(PROMPT.encode("utf-8"))
    assert record["schema_sha256"] == oneshot.schema_sha256()


# --- The schema ----------------------------------------------------------------------------------------------------


def objects(schema):
    if isinstance(schema, dict):
        if schema.get("type") == "object":
            yield schema
        for value in schema.values():
            yield from objects(value)
    elif isinstance(schema, list):
        for value in schema:
            yield from objects(value)


def keywords(schema):
    if isinstance(schema, dict):
        for key, value in schema.items():
            yield key
            if key != "properties":
                yield from keywords(value)
            else:
                for inner in value.values():
                    yield from keywords(inner)
    elif isinstance(schema, list):
        for value in schema:
            yield from keywords(value)


def test_the_schema_has_the_reports_fields_and_only_what_structured_output_supports():
    schema = oneshot.REPORT_SCHEMA
    fields = {Report: schema, Finding: schema["properties"]["findings"]["items"],
              Citation: schema["properties"]["classification_evidence"]["items"]}
    for model, part in fields.items():
        assert set(part["properties"]) == set(model.model_fields), model.__name__
    assert set(schema["properties"]["classification"]["enum"]) == set(typing.get_args(Classification))
    for item in objects(schema):
        assert item["additionalProperties"] is False and set(item["required"]) == set(item["properties"])
    assert not set(keywords(schema)) & {"minimum", "maximum", "minLength", "maxLength", "multipleOf", "pattern",
                                        "minItems", "maxItems", "exclusiveMinimum", "exclusiveMaximum"}


# --- Outcomes ------------------------------------------------------------------------------------------------------


def test_a_report_in_the_answer_is_accepted_written_and_recorded(bundle, tmp_path):
    record, _ = run(bundle, tmp_path / "out", answer(thinking=True))
    out = files(tmp_path / "out")
    assert record["status"] == "report_accepted" and record["reason"] is None
    assert json.loads(out["report.json"]) == Report.model_validate(good_report()).model_dump(mode="json")
    assert "one model call" in out["report.md"].split("**Classification:**")[0]
    assert record["type"] == "oneshot_run" and record["turns"] == 1
    assert record["api_requests"] == {"sent": 1, "answered": 1}
    assert record["usage"] == {"input": 5000, "output": 800, "cache_write": 0, "cache_read": 0}
    assert record["cost_usd"] == float(spending.estimated_cost(record["usage"], spending.price_table(SETTINGS)["prices"]))
    assert record["report_attempts"] == [{"attempt": 1, "accepted": True, "problems": []}]
    assert record["outputs"] == ["context.md", "report.json", "report.md", "request.json", "response.json", "run.json"]
    response = json.loads(out["response.json"])
    assert response["content"][0] == {"type": "thinking"} and "private reasoning" not in json.dumps(files(tmp_path / "out"))


def test_a_report_that_breaks_the_report_rules_is_kept_for_scoring_not_refused(bundle, tmp_path):
    broken = good_report(classification_evidence=[])
    record, _ = run(bundle, tmp_path / "out", answer(broken))
    assert record["status"] == "report_accepted"
    written = json.loads((tmp_path / "out" / "report.json").read_text(encoding="utf-8"))
    checked, problems = check_report(written, Bundle(bundle), Bundle(bundle).comparison())
    assert problems  # scored with check_rules, as every unchecked method is


@pytest.mark.parametrize("body", ["not json at all", json.dumps({"classification": "intended_change"}),
                                  json.dumps({**good_report(), "extra": 1})])
def test_an_answer_that_is_not_a_report_is_rejected_and_nothing_is_written_for_it(bundle, tmp_path, body):
    record, _ = run(bundle, tmp_path / "out", reply(text(body), stop="end_turn"))
    assert record["status"] == "report_rejected" and record["report_attempts"][0]["problems"]
    assert not (tmp_path / "out" / "report.json").exists()


def test_the_report_is_read_from_the_first_text_block(bundle, tmp_path):
    two_texts = reply(text(json.dumps(good_report())), text("And one more thing."), stop="end_turn")
    record, _ = run(bundle, tmp_path / "out", two_texts)
    assert record["status"] == "report_accepted"


def test_an_answer_with_no_text_is_rejected(bundle, tmp_path):
    record, _ = run(bundle, tmp_path / "out", reply(stop="end_turn"))
    assert record["status"] == "report_rejected"


@pytest.mark.parametrize("stop, status", [("refusal", "refused"), ("max_tokens", "turn_too_long"),
                                          ("tool_use", "api_error"), ("pause_turn", "api_error")])
def test_a_stop_other_than_end_turn_gives_no_report(bundle, tmp_path, stop, status):
    record, _ = run(bundle, tmp_path / "out", answer(stop=stop))
    assert record["status"] == status and not (tmp_path / "out" / "report.json").exists()
    assert record["api_requests"] == {"sent": 1, "answered": 1}


def test_an_api_error_is_recorded_without_the_key(bundle, tmp_path):
    record, _ = run(bundle, tmp_path / "out", RuntimeError(f"connection reset, key {API_KEY}"))
    assert record["status"] == "api_error" and record["api_requests"] == {"sent": 1, "answered": 0}
    assert API_KEY not in json.dumps(files(tmp_path / "out"))
    assert not (tmp_path / "out" / "report.json").exists()


def test_a_secret_in_the_answer_makes_the_run_invalid_and_only_the_record_is_written(bundle, tmp_path):
    record, _ = run(bundle, tmp_path / "out", answer(good_report(summary=f"The key is {API_KEY}.")))
    assert record["status"] == "invalid"
    assert set(files(tmp_path / "out")) == {"run.json"} and API_KEY not in files(tmp_path / "out")["run.json"]


def test_no_output_names_where_the_bundle_is(bundle, tmp_path):
    record, _ = run(bundle, tmp_path / "out", answer(good_report(summary=f"Read {bundle / 'pr.md'} first.")))
    assert record["status"] == "report_accepted" and record["paths_replaced"] >= 1
    everything = json.dumps(files(tmp_path / "out"))
    assert str(bundle).replace("\\", "/") not in everything.replace("\\\\", "/")
    assert str(Path.home()).replace("\\", "/") not in everything.replace("\\\\", "/")


def test_an_invalid_investigation_never_reaches_the_model(tmp_path):
    def invalid(comparison):
        comparison["investigation"]["status"] = "invalid"
    root = make_bundle(tmp_path / "bundle", edit_comparison=invalid)
    client = FakeClient()
    with pytest.raises(oneshot.Refused, match="invalid"):
        oneshot.investigate(Bundle(root), tmp_path / "out", SETTINGS, PROMPT, client)
    assert client.calls == [] and not (tmp_path / "out").exists()


# --- Through the spending gate -------------------------------------------------------------------------------------


def test_the_cost_recorded_is_the_spending_ledgers_estimate(bundle, tmp_path, monkeypatch):
    enable(monkeypatch)
    paid = make_paid_root(tmp_path / "paid")
    client = Scripted(answer())
    with spending.paid_run(paid, run="development/e/oneshot/case-001/1", split="development", purpose="a test",
                           settings=SETTINGS, client=client) as session:
        record = oneshot.investigate(Bundle(bundle), tmp_path / "out", SETTINGS, PROMPT, session,
                                     secrets=session.secrets)
    assert Decimal(str(record["cost_usd"])) == session.estimated.quantize(Decimal("0.000001"))
    assert record["api_requests"]["sent"] == session.sent == 1
    assert KEY not in json.dumps(files(tmp_path / "out"))


def test_a_request_the_gate_refuses_is_never_sent_and_ends_budget_exhausted(bundle, tmp_path, monkeypatch):
    enable(monkeypatch)
    paid = make_paid_root(tmp_path / "paid")
    cheap = {**SETTINGS, "max_cost_usd": 0.01}
    client = Scripted(answer())
    with spending.paid_run(paid, run="development/e/oneshot/case-001/1", split="development", purpose="a test",
                           settings=cheap, client=client) as session:
        record = oneshot.investigate(Bundle(bundle), tmp_path / "out", cheap, PROMPT, session)
    assert record["status"] == "budget_exhausted" and client.calls == []
    assert record["api_requests"] == {"sent": 0, "answered": 0} and record["turns"] == 0


# --- Command line and source ---------------------------------------------------------------------------------------


def test_show_context_prints_what_the_model_would_receive_and_calls_nothing(bundle, capsys):
    assert oneshot.main(["--bundle", str(bundle), "--show-context"]) == 0
    assert capsys.readouterr().out == oneshot.context(Bundle(bundle))


def test_without_show_context_the_command_sends_nothing_and_points_to_the_harness(bundle, capsys):
    assert oneshot.main(["--bundle", str(bundle)]) == 2
    assert "run_eval.py" in capsys.readouterr().out


def test_the_module_never_reads_a_key_or_builds_a_client():
    source = Path(oneshot.__file__).read_text(encoding="utf-8")
    for word in ("import anthropic", "ANTHROPIC_API_KEY", ".env", "_sdk_client", "read_api_key", "max_retries"):
        assert word not in source, word


def test_the_prompt_asks_for_one_answer_and_names_no_tool_to_call():
    assert "submit_report" not in PROMPT and "Answer once" in PROMPT
    assert re.search(r"no second attempt", PROMPT)
