"""Tests for analysis/evidence_review.py: the method-blinded human evidence review (Milestone 4.7a).

All data here is synthetic: two tiny evaluations with made-up reports and bundles.
"""

from __future__ import annotations

import csv
import hashlib
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "analysis"))

import evidence_review as er  # noqa: E402

METHOD_WORDS = ("agent", "oneshot", "one-shot", "deterministic", "baseline", "trial-")


def write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode("utf-8"))


def finding(case: str, n: int, fix: bool = True, long_line: bool = False) -> dict:
    evidence_path, quote = ("test-results.json", f"marker {case} {n}") if long_line else ("after/src/app.py", f"value = {n}")
    return {
        "claim": f"Claim {n} about {case}.",
        "locations": [{"path": "after/docs/page.md", "start_line": 3, "end_line": 3, "quote": f"Doc line 3 of {case}"}],
        "evidence": [{"path": evidence_path, "start_line": 2, "end_line": 2, "quote": quote}],
        "fix": f"Fix {n}" if fix else None,
        "certainty": "confirmed",
        "unverified": None,
    }


def bundle(folder: Path, case: str, findings_count: int) -> None:
    write(folder / "after/docs/page.md", "".join(f"Doc line {i} of {case}\n" for i in range(1, 8)))
    write(folder / "after/src/app.py", "".join(f"value = {i}\n" for i in range(1, 30)))
    long = "x" * 1500 + " ".join(f"marker {case} {n}" for n in range(findings_count)) + "y" * 1500
    write(folder / "test-results.json", "[\n" + long + "\n]\n")
    write(folder / "pr.md", f"# Change for {case}\n\nThe PR text.\n")
    write(folder / "change.diff", "diff --git a/src/app.py b/src/app.py\n--- a/src/app.py\n+++ b/src/app.py\n")


@pytest.fixture
def layout(tmp_path):
    """Two evaluations, as the exports and the local bundles lay them out."""
    results, work = tmp_path / "results", tmp_path / "work"
    plan = {
        ("development", "dev-1", "case-001"): {"agent": 3, "oneshot": 3, "deterministic": 2},
        ("development", "dev-1", "case-002"): {"agent": 2, "oneshot": 1, "deterministic": 1},
        ("development", "dev-1", "case-003"): {"agent": 0, "oneshot": 0, "deterministic": 0},
        ("holdout", "holdout-1", "holdout-001"): {"agent": 2, "oneshot": 1, "deterministic": 1},
    }
    for (split, evaluation, case), counts in plan.items():
        bundle(work / "evaluations" / split / evaluation / "bundles" / case, case, 40)
        for method, count in counts.items():
            for trial in (1, 2):
                if method == "deterministic":  # identical in every trial, as the real baseline is
                    items = [finding(case, n, fix=False) for n in range(count)]
                else:
                    items = [finding(case, n + 10 * trial, long_line=(n == 0)) for n in range(count)]
                report = {"classification": "intended_change", "summary": "s", "findings": items,
                          "classification_evidence": [], "not_examined": [], "undocumented": []}
                write(results / split / evaluation / "trials" / method / case / f"trial-{trial}" / "report.json",
                      json.dumps(report))
        write(results / split / evaluation / "manifest.json", "{}\n")
    return {"results": results, "work": work,
            "spec": er.SampleSpec(dev_per_method=4, deterministic_dev=2, deterministic_holdout=1,
                                  development=("development", "dev-1"), holdout=("holdout", "holdout-1"))}


def build(layout, tmp_path, seed=7, name="out"):
    out, mapping = tmp_path / name, tmp_path / f"{name}-private" / "mapping.json"
    er.build(seed, layout["spec"], layout["results"], layout["work"], out, mapping)
    return out, mapping


def test_the_sample_holds_every_holdout_model_finding_and_the_stratified_dev_sample(layout, tmp_path):
    _, mapping = build(layout, tmp_path)
    items = json.loads(mapping.read_text(encoding="utf-8"))["items"]
    holdout_model = [i for i in items if i["split"] == "holdout" and i["method"] != "deterministic"]
    assert len(holdout_model) == (2 + 1) * 2  # every finding of every trial
    dev = [i for i in items if i["split"] == "development" and i["method"] != "deterministic"]
    for method in ("agent", "oneshot"):
        chosen = [i for i in dev if i["method"] == method]
        assert len(chosen) == 4
        assert {i["case"] for i in chosen} == {"case-001", "case-002"}  # every case with findings, at least once
    rule_based = [i for i in items if i["method"] == "deterministic"]
    assert len([i for i in rule_based if i["split"] == "development"]) == 2
    assert len([i for i in rule_based if i["split"] == "holdout"]) == 1
    assert all(i["trials"] == [1, 2] for i in rule_based)  # one distinct finding, found in both trials


def test_the_same_seed_gives_the_same_sheet_and_another_seed_a_different_order(layout, tmp_path):
    a, ma = build(layout, tmp_path, seed=7, name="a")
    b, mb = build(layout, tmp_path, seed=7, name="b")
    c, mc = build(layout, tmp_path, seed=8, name="c")
    assert (a / "sheet.md").read_bytes() == (b / "sheet.md").read_bytes()
    assert ma.read_bytes() == mb.read_bytes()
    order = lambda m: [(i["case"], i["method"], i["claim"]) for i in json.loads(m.read_text(encoding="utf-8"))["items"]]
    assert order(ma) != order(mc)


def test_nothing_the_reviewer_reads_names_a_method_or_a_trial(layout, tmp_path):
    out, mapping = build(layout, tmp_path)
    assert not mapping.is_relative_to(out)
    for path in out.rglob("*"):
        if path.is_file():
            text = path.read_text(encoding="utf-8").casefold()
            for word in METHOD_WORDS:
                assert word not in text, f"{path.name} contains {word!r}"


def test_the_recorded_hash_commits_to_the_mapping(layout, tmp_path):
    out, mapping = build(layout, tmp_path)
    sample = json.loads((out / "sample.json").read_text(encoding="utf-8"))
    assert sample["seed"] == 7
    assert sample["mapping_sha256"] == hashlib.sha256(mapping.read_bytes()).hexdigest()


def test_the_sheet_shows_the_quote_and_its_place_in_a_long_line(layout, tmp_path):
    out, mapping = build(layout, tmp_path)
    sheet = (out / "sheet.md").read_text(encoding="utf-8")
    long_items = [i for i in json.loads(mapping.read_text(encoding="utf-8"))["items"]
                  if i["evidence"][0]["path"] == "test-results.json"]
    assert long_items
    quote = long_items[0]["evidence"][0]["quote"]
    assert sheet.count(quote) >= 2  # once as the quote, once inside the excerpt of the line
    assert "x" * 1500 not in sheet  # a long line is shown as a window around the quote
    assert ">> " in sheet and "Doc line 2 of" in sheet  # the cited line is marked, with its neighbors


def test_the_blank_ratings_file_has_one_row_per_item_and_no_judgments(layout, tmp_path):
    out, mapping = build(layout, tmp_path)
    rows = list(csv.DictReader((out / "ratings.csv").open(encoding="utf-8", newline="")))
    items = json.loads(mapping.read_text(encoding="utf-8"))["items"]
    assert [r["id"] for r in rows] == [i["id"] for i in items]
    for row, item in zip(rows, items):
        assert all(row[c] == "" for c in er.JUDGMENTS)
        assert row["has_fix"] == ("yes" if item["fix"] else "no")


def test_build_refuses_to_overwrite(layout, tmp_path):
    build(layout, tmp_path)
    with pytest.raises(er.Refused, match="exists"):
        build(layout, tmp_path)


def complete(out: Path) -> Path:
    path = out / "ratings.csv"
    rows = list(csv.DictReader(path.open(encoding="utf-8", newline="")))
    for row in rows:
        row.update(claim_accurate="T", locations_relevant="Y", evidence_support="S", weak_citations="none",
                   strongest_evidence="X", notes="")
        row.update(fix_accurate="Y", fix_safe="SAFE") if row["has_fix"] == "yes" else row.update(fix_accurate="NA", fix_safe="NA")
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)
    return path


def test_check_accepts_complete_ratings_including_an_excel_bom(layout, tmp_path):
    out, _ = build(layout, tmp_path)
    path = complete(out)
    assert er.check(path) == []
    path.write_bytes(b"\xef\xbb\xbf" + path.read_bytes().replace(b"\n", b"\r\n"))
    assert er.check(path) == []


@pytest.mark.parametrize("column,value,problem", [
    ("claim_accurate", "", "claim_accurate is empty"),
    ("evidence_support", "maybe", "evidence_support must be one of"),
    ("weak_citations", "E9", "E9 is not a citation of this item"),
    ("strongest_evidence", "Q", "strongest_evidence must be one of"),
])
def test_check_reports_missing_and_invalid_values(layout, tmp_path, column, value, problem):
    out, _ = build(layout, tmp_path)
    path = complete(out)
    rows = list(csv.DictReader(path.open(encoding="utf-8", newline="")))
    rows[0][column] = value
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)
    problems = er.check(path)
    assert any(problem in p for p in problems), problems


def test_check_requires_fix_ratings_exactly_when_there_is_a_fix(layout, tmp_path):
    out, _ = build(layout, tmp_path)
    path = complete(out)
    rows = list(csv.DictReader(path.open(encoding="utf-8", newline="")))
    with_fix = next(r for r in rows if r["has_fix"] == "yes")
    without = next(r for r in rows if r["has_fix"] == "no")
    with_fix["fix_safe"], without["fix_accurate"] = "NA", "Y"
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)
    problems = er.check(path)
    assert any(with_fix["id"] in p and "fix_safe" in p for p in problems)
    assert any(without["id"] in p and "fix_accurate must be NA" in p for p in problems)


def test_check_refuses_changed_ids_or_columns(layout, tmp_path):
    out, _ = build(layout, tmp_path)
    path = complete(out)
    text = path.read_text(encoding="utf-8")
    path.write_text(text.replace("R01,", "R99,", 1), encoding="utf-8")
    assert any("R99" in p for p in er.check(path))


def test_build_refuses_a_mapping_inside_the_reviewers_folder(layout, tmp_path):
    out = tmp_path / "out"
    with pytest.raises(er.Refused, match="outside"):
        er.build(7, layout["spec"], layout["results"], layout["work"], out, out / "mapping.json")
    assert not out.exists()


def test_every_development_case_with_findings_is_covered_whatever_the_seed(layout, tmp_path):
    for seed in range(20):
        _, mapping = build(layout, tmp_path, seed=seed, name=f"s{seed}")
        items = json.loads(mapping.read_text(encoding="utf-8"))["items"]
        for method in ("agent", "oneshot"):
            assert {i["case"] for i in items if i["split"] == "development" and i["method"] == method} == {"case-001", "case-002"}
