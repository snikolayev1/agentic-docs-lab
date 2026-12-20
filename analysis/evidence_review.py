"""The method-blinded human evidence review of Milestone 4.7a. Analysis only: it reads exported
reports and local bundles, and changes neither.

    build --seed N --out results/evidence-review --mapping work/evidence-review/mapping.json
        Sample findings, shuffle them with the seed, and write what the reviewer reads and fills in:
        sheet.md, cases.md, ratings.csv (blank) and sample.json. The mapping from each item to its
        method, case, trial and finding goes to a separate file, outside the output folder. Only its
        SHA-256 is in sample.json, so the mapping can be checked later but not read from the sheet.
    check results/evidence-review/ratings.csv
        Report every empty or invalid rating. Prints nothing else.

The sample (approved by the owner on 2026-12-20):
- every finding of every model report in the holdout evaluation
- from the development evaluation, `dev_per_method` findings of each model method, at least one from
  every case the method reported a finding on, the rest drawn at random
- distinct findings of the rule-based method: one per case with findings, drawn at random, up to the
  number given for each split. Its reports are identical in every trial, so a finding is taken once.

The generator is deterministic: the same seed and the same inputs give the same files. Running it again
with the recorded seed therefore reproduces the mapping. The reviewer should not do so before rating.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import random
import re
import sys
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MODEL_METHODS = ("agent", "oneshot")
RULE_METHOD = "deterministic"

# What the reviewer fills in. Values are case-sensitive, as written here.
JUDGMENTS = ("claim_accurate", "locations_relevant", "evidence_support", "weak_citations",
             "strongest_evidence", "fix_accurate", "fix_safe", "notes")
ALLOWED = {
    "claim_accurate": ("T", "P", "F", "?"),
    "locations_relevant": ("Y", "P", "N"),
    "evidence_support": ("S", "P", "N"),
    "strongest_evidence": ("O", "X", "S", "C", "T", "D", "R", "N"),
    "fix_accurate": ("Y", "P", "N"),
    "fix_safe": ("SAFE", "UNSAFE", "UNCLEAR"),
}
COLUMNS = ("id", "case", "has_fix", "citations") + JUDGMENTS

LONG = 1500       # a cited line longer than this is shown as a window around the quote
WINDOW = 400      # characters shown on each side of the quote in a long line
CONTEXT_CHARS = 300  # an uncited neighboring line is cut after this many characters
MAX_LINES = 30    # a cited range longer than this is shortened in the excerpt
FENCE = "`````"   # docs contain ``` fences, so excerpts use a longer one

FILE_ROLES = [
    (re.compile(r"^after/docs/"), "the product's documentation, after the change"),
    (re.compile(r"^before/docs/"), "the product's documentation, before the change"),
    (re.compile(r"^after/tests/"), "test source code, after the change"),
    (re.compile(r"^before/tests/"), "test source code, before the change"),
    (re.compile(r"^after/openapi/"), "the API specification (OpenAPI), after the change"),
    (re.compile(r"^before/openapi/"), "the API specification (OpenAPI), before the change"),
    (re.compile(r"^after/"), "product source code, after the change"),
    (re.compile(r"^before/"), "product source code, before the change"),
    (re.compile(r"^comparison\.json$"), "the comparer's record of differences observed between the two versions"),
    (re.compile(r"^observe/after/"), "raw observations of the after version: requests sent and responses received"),
    (re.compile(r"^observe/before/"), "raw observations of the before version: requests sent and responses received"),
    (re.compile(r"^observe/"), "the observation plan or its summary"),
    (re.compile(r"^test-results\.json$"), "results of running the product's test suite on the after version"),
    (re.compile(r"^coverage\.json$"), "which changed source lines ran while the versions were observed"),
    (re.compile(r"^change\.diff$"), "the patch itself"),
    (re.compile(r"^pr\.md$"), "the pull request description, written by the change's author"),
]


class Refused(Exception):
    pass


@dataclass(frozen=True)
class SampleSpec:
    dev_per_method: int = 12
    deterministic_dev: int = 5
    deterministic_holdout: int = 3
    development: tuple[str, str] = ("development", "dev-1")
    holdout: tuple[str, str] = ("holdout", "holdout-1")


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def canonical(value) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=False)


def reports(results: Path, split: str, evaluation: str, method: str):
    """(case, trial number, finding index, finding) for every finding, in a stable order."""
    folder = results / split / evaluation / "trials" / method
    for path in sorted(folder.glob("*/trial-*/report.json"), key=lambda p: (p.parts[-3], int(p.parts[-2][6:]))):
        report = json.loads(path.read_text(encoding="utf-8"))
        for index, item in enumerate(report["findings"]):
            yield path.parts[-3], int(path.parts[-2][6:]), index, item, report["classification"]


def entry(split, evaluation, method, case, trials, index, item, classification) -> dict:
    return {"split": split, "evaluation": evaluation, "method": method, "case": case, "trials": trials,
            "finding_index": index, "classification": classification, **item}


def sample(spec: SampleSpec, results: Path, rng: random.Random) -> list[dict]:
    chosen = []
    split, evaluation = spec.holdout
    for method in MODEL_METHODS:
        chosen += [entry(split, evaluation, method, c, [t], i, f, k) for c, t, i, f, k in reports(results, split, evaluation, method)]

    split, evaluation = spec.development
    for method in MODEL_METHODS:
        pool = [entry(split, evaluation, method, c, [t], i, f, k) for c, t, i, f, k in reports(results, split, evaluation, method)]
        cases = sorted({e["case"] for e in pool})
        if spec.dev_per_method < len(cases):
            raise Refused(f"{spec.dev_per_method} development findings cannot cover {len(cases)} cases")
        picked = [rng.choice([e for e in pool if e["case"] == case]) for case in cases]
        rest = [e for e in pool if e not in picked]
        picked += rng.sample(rest, spec.dev_per_method - len(picked))
        chosen += picked

    for (split, evaluation), limit in ((spec.development, spec.deterministic_dev), (spec.holdout, spec.deterministic_holdout)):
        distinct: dict[tuple[str, str], dict] = {}
        for case, trial, index, item, classification in reports(results, split, evaluation, RULE_METHOD):
            key = (case, canonical(item))
            if key in distinct:
                distinct[key]["trials"].append(trial)
            else:
                distinct[key] = entry(split, evaluation, RULE_METHOD, case, [trial], index, item, classification)
        cases = sorted({case for case, _ in distinct})
        per_case = [rng.choice([e for (c, _), e in distinct.items() if c == case]) for case in cases]
        chosen += rng.sample(per_case, min(limit, len(per_case)))

    rng.shuffle(chosen)
    for number, item in enumerate(chosen, 1):
        item["id"] = f"R{number:02d}"
    return chosen


def role(path: str, changed: set[str]) -> str:
    text = next((r for pattern, r in FILE_ROLES if pattern.search(path)), "a file of the evidence bundle")
    relative = path.split("/", 1)[1] if path.startswith(("after/", "before/")) else None
    if relative in changed:
        text += ". **The patch changed this file.**"
    return text


def changed_files(bundle: Path) -> set[str]:
    path = bundle / "change.diff"
    if not path.is_file():
        return set()
    return {m.group(1) for m in re.finditer(r"^\+\+\+ b/(\S+)", path.read_text(encoding="utf-8"), re.M)}


def window(line: str, quote: str) -> str:
    if len(line) <= LONG:
        return line
    fragment = next((part for part in quote.splitlines() if part.strip()), quote)[:120]
    at = line.find(fragment)
    if at < 0:
        return line[:3 * WINDOW] + " …"
    start, end = max(0, at - WINDOW), min(len(line), at + len(fragment) + WINDOW)
    return ("… " if start else "") + line[start:end] + (" …" if end < len(line) else "")


def excerpt(bundle: Path, citation: dict, context: int) -> str:
    lines = (bundle / citation["path"]).read_text(encoding="utf-8").splitlines()
    start, end = citation["start_line"], citation["end_line"]
    numbers = list(range(max(1, start - context), min(len(lines), end + context) + 1))
    if end - start + 1 > MAX_LINES:
        keep = set(range(start, start + MAX_LINES - 5)) | set(range(end - 4, end + 1))
        numbers = [n for n in numbers if n < start or n > end or n in keep]
    shown, previous = [], None
    for n in numbers:
        if previous is not None and n != previous + 1:
            shown.append(f"      … ({n - previous - 1} lines not shown)")
        mark = ">>" if start <= n <= end else "  "
        text = lines[n - 1]
        text = window(text, citation["quote"]) if start <= n <= end else (text if len(text) <= CONTEXT_CHARS else text[:CONTEXT_CHARS] + " …")
        shown.append(f"{n:>5} {mark} {text}")
        previous = n
    return "\n".join(shown)


def quoted(text: str, limit: int = 600) -> str:
    text = text if len(text) <= limit else text[:limit] + " …"
    return f"{FENCE}text\n{text}\n{FENCE}"


def render_item(item: dict, bundle: Path) -> str:
    changed = changed_files(bundle)
    out = [f"## {item['id']}", "",
           f"**Case:** [{item['case']}](cases.md#{item['case']}) ({item['split']}). "
           f"**The report classified the change as** `{item['classification']}`. "
           f"**Certainty stated:** {item['certainty']}.", "",
           "### The claim", "", item["claim"], ""]
    if item.get("unverified"):
        out += [f"*Stated as not verified:* {item['unverified']}", ""]
    out += ["### The documentation it says is affected", ""]
    for n, location in enumerate(item["locations"], 1):
        out += [f"**D{n}.** `{location['path']}`, lines {location['start_line']}–{location['end_line']}", "",
                f"{FENCE}text\n{excerpt(bundle, location, 3)}\n{FENCE}", ""]
    out += ["### The evidence cited", ""]
    for n, citation in enumerate(item["evidence"], 1):
        context = 3 if citation["path"].startswith(("after/", "before/", "pr.md")) else 1
        out += [f"**E{n}.** `{citation['path']}`, lines {citation['start_line']}–{citation['end_line']}: "
                f"{role(citation['path'], changed)}", "",
                "Quoted text:", "", quoted(citation["quote"]), "",
                "In the file (`>>` marks the cited lines):", "",
                f"{FENCE}text\n{excerpt(bundle, citation, context)}\n{FENCE}", ""]
    out += ["### The proposed correction", ""]
    out += [quoted(item["fix"], 4000) if item.get("fix") else "*None proposed.*", ""]
    out += [f"*Rate this item in `ratings.csv`, row `{item['id']}`.*", "", "---", ""]
    return "\n".join(out)


def render_case(case: str, split: str, bundle: Path, patch: Path) -> str:
    files = sorted(changed_files(bundle))
    return "\n".join([
        f'<a id="{case}"></a>', "", f"## {case} ({split})", "",
        "**Files the patch changes:** " + (", ".join(f"`{f}`" for f in files) or "none"), "",
        f"**The full patch:** `{patch.as_posix()}`", "",
        "**The pull request description, as its author wrote it:**", "",
        f"{FENCE}markdown\n{(bundle / 'pr.md').read_text(encoding='utf-8').rstrip()}\n{FENCE}", "", "---", ""])


def bundle_dir(work: Path, item: dict) -> Path:
    return work / "evaluations" / item["split"] / item["evaluation"] / "bundles" / item["case"]


def build(seed: int, spec: SampleSpec, results: Path, work: Path, out: Path, mapping: Path) -> dict:
    out, mapping = Path(out), Path(mapping)
    if out.exists() or mapping.exists():
        raise Refused(f"{out if out.exists() else mapping} exists: a review sheet is never overwritten")
    if mapping.resolve().is_relative_to(out.resolve()):
        raise Refused("the mapping must be written outside the folder the reviewer reads")
    items = sample(spec, results, random.Random(seed))
    for item in items:
        if not bundle_dir(work, item).is_dir():
            raise Refused(f"no local bundle for {item['split']}/{item['case']}")

    sources = {}
    for split, evaluation in (spec.development, spec.holdout):
        manifest = results / split / evaluation / "manifest.json"
        sources[f"{split}/{evaluation}"] = sha256(manifest.read_bytes())
    mapping_record = {"seed": seed, "spec": spec.__dict__, "items": items}
    mapping_bytes = (json.dumps(mapping_record, indent=2, ensure_ascii=False) + "\n").encode("utf-8")

    sheet = [f"# Evidence review sheet: {len(items)} findings", "",
             "Read `README.md` first. Each item is rated in `ratings.csv`, in the row with its number.", "",
             "Items: " + " · ".join(f"[{i['id']}](#{i['id'].lower()})" for i in items), "", "---", ""]
    sheet += [render_item(item, bundle_dir(work, item)) for item in items]
    cases = ["# The cases in this review", "",
             "Each item links here. Read a case's pull request before rating its first item.", ""]
    seen = []
    for item in sorted(items, key=lambda i: (i["split"] != "holdout", i["case"])):
        if item["case"] not in seen:
            seen.append(item["case"])
            folder = "evals/holdout" if item["split"] == "holdout" else "evals/cases"
            cases.append(render_case(item["case"], item["split"], bundle_dir(work, item), Path(folder) / item["case"] / "change.patch"))
    public = [{"id": i["id"], "case": i["case"], "has_fix": bool(i.get("fix")), "citations": len(i["evidence"])} for i in items]
    record = {"seed": seed, "items": public, "mapping_sha256": sha256(mapping_bytes),
              "generator_sha256": sha256(Path(__file__).read_bytes()), "sources": sources,
              "counts": {"holdout_model_findings": sum(1 for i in items if i["split"] == "holdout" and i["method"] != RULE_METHOD),
                         "development_model_findings": sum(1 for i in items if i["split"] == "development" and i["method"] != RULE_METHOD),
                         "rule_based_findings": sum(1 for i in items if i["method"] == RULE_METHOD)}}

    out.mkdir(parents=True)
    mapping.parent.mkdir(parents=True, exist_ok=True)
    mapping.write_bytes(mapping_bytes)
    (out / "sheet.md").write_bytes("\n".join(sheet).encode("utf-8"))
    (out / "cases.md").write_bytes("\n".join(cases).encode("utf-8"))
    (out / "sample.json").write_bytes((json.dumps(record, indent=2) + "\n").encode("utf-8"))
    with (out / "ratings.csv").open("w", encoding="utf-8", newline="\n") as handle:
        writer = csv.writer(handle, lineterminator="\n")
        writer.writerow(COLUMNS)
        for item in public:
            writer.writerow([item["id"], item["case"], "yes" if item["has_fix"] else "no", item["citations"]]
                            + [""] * len(JUDGMENTS))
    return record


def check(ratings: Path) -> list[str]:
    """Every problem with a ratings file, as text. An empty list means it is complete and valid."""
    record = json.loads((ratings.parent / "sample.json").read_text(encoding="utf-8"))
    expected = {i["id"]: i for i in record["items"]}
    with ratings.open(encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        missing = [c for c in COLUMNS if c not in (reader.fieldnames or [])]
        if missing:
            return ["missing columns: " + ", ".join(missing)]
        rows = list(reader)
    problems = []
    ids = [row["id"] for row in rows]
    problems += [f"{i}: not an item of this sheet" for i in ids if i not in expected]
    problems += [f"{i}: no row" for i in expected if i not in ids]
    problems += [f"{i}: more than one row" for i in sorted(set(ids)) if ids.count(i) > 1]
    for row in rows:
        item = expected.get(row["id"])
        if item is None:
            continue
        name = row["id"]
        for column in ("claim_accurate", "locations_relevant", "evidence_support", "strongest_evidence"):
            value = row[column].strip()
            if not value:
                problems.append(f"{name}: {column} is empty")
            elif value not in ALLOWED[column]:
                problems.append(f"{name}: {column} must be one of {', '.join(ALLOWED[column])}, not {value!r}")
        weak = row["weak_citations"].strip()
        if not weak:
            problems.append(f"{name}: weak_citations is empty (write none if every citation is strong enough)")
        elif weak.casefold() != "none":
            for token in weak.replace(",", " ").split():
                if not re.fullmatch(r"E\d+", token) or not 1 <= int(token[1:]) <= item["citations"]:
                    problems.append(f"{name}: {token} is not a citation of this item (E1 to E{item['citations']})")
        for column in ("fix_accurate", "fix_safe"):
            value = row[column].strip()
            if item["has_fix"]:
                if value not in ALLOWED[column]:
                    problems.append(f"{name}: {column} must be one of {', '.join(ALLOWED[column])}, not {value!r}")
            elif value != "NA":
                problems.append(f"{name}: {column} must be NA, because no correction is proposed")
    return problems


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Build or check the method-blinded evidence review.")
    commands = parser.add_subparsers(dest="command", required=True)
    b = commands.add_parser("build")
    b.add_argument("--seed", type=int, required=True)
    b.add_argument("--out", type=Path, required=True)
    b.add_argument("--mapping", type=Path, required=True)
    c = commands.add_parser("check")
    c.add_argument("ratings", type=Path)
    args = parser.parse_args(argv)
    try:
        if args.command == "build":
            record = build(args.seed, SampleSpec(), ROOT / "results", ROOT / "work", args.out, args.mapping)
            print(f"built {len(record['items'])} items with seed {record['seed']}: {args.out}")
            print(f"mapping SHA-256: {record['mapping_sha256']} (the mapping is in {args.mapping}; do not open it before rating)")
            return 0
        problems = check(args.ratings)
        for problem in problems:
            print(problem)
        print("COMPLETE: every item is rated" if not problems else f"{len(problems)} problems")
        return 0 if not problems else 1
    except Refused as refused:
        print(f"STOP: {refused}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
