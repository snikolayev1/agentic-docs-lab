"""The deterministic baseline: what fixed rules conclude from a prepared case bundle, with no model.

It answers the evaluation's first comparison (design/evaluation.md, "Methods"): what does conventional
automation find when it reads the same evidence the agent gets? It reads pr.md, comparison.json,
coverage.json and after/docs, and quotes the observation lines that comparison.json points to. It does not
read the source, the tests or before/, and it never proposes a fix.

The rules, in order:
1. Evidence. A bundle whose investigation is invalid gives no report (bundle_tools.evidence_problems).
2. Nothing differs. If behavior and both parts of the specification were compared and nothing differs,
   changed_coverage.classification_when_nothing_differs() decides: no_change_detected only if every
   changed line ran, otherwise needs_clarification. If something was not compared, needs_clarification.
3. A denial. If something differs and the PR says there is no behavior change, potential_regression.
4. Behavior not compared, but the specification differs: needs_clarification.
5. Described changes. A changed endpoint is described when the PR names it: by its path (with its method,
   if the PR writes one) when the PR names any path, otherwise by its resource word ("items" for
   /items/{item_id}). An access change, one that involves a 401 or 403, also needs the PR to name a role.
   - Every changed endpoint described: intended_change.
   - Some described, and an access change not described: potential_regression. An unexplained
     security-relevant change outweighs a described one (design/evaluation.md, clarification 2).
   - Otherwise: needs_clarification.
6. Locations. For each changed endpoint, the docs sections that name its path (or, if no docs line names
   it, whose heading names its resource), and in them the lines about access for an access change, or
   the lines that name the endpoint otherwise. An endpoint with no such line is listed as undocumented.

The report is checked by report_rules.check_report, as the agent's is. The outputs hold no time, path or
other varying value, so the same bundle gives the same bytes every time.
"""

import argparse
import hashlib
import json
import os
import re
import sys
from pathlib import Path

from bundle_tools import Bundle, BundleError, ToolError, evidence_problems, section
from changed_coverage import classification_when_nothing_differs
from report_rules import check_report

FORMAT = 1
METHOD = "deterministic"
DOCS = "after/docs/"
COMPARED = {"differences_found", "no_differences_found"}
ACCESS_STATUSES = {401, 403}
HTTP_METHODS = ("GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS")
USAGE = {"input": 0, "output": 0, "cache_write": 0, "cache_read": 0}

# A PR sentence that says nothing changes in behavior. Scoped sentences ("Access to X does not change") are not
# denials: these rules cannot tell what a scope covers.
DENIALS = [re.compile(pattern, re.IGNORECASE) for pattern in (
    r"\bno (?:functional|behaviou?ral|behaviou?r|user[- ]visible|visible|api) changes?\b",
    r"\bdoes(?: not|n't) change (?:the |any )?(?:behaviou?r|api)\b",
    r"\b(?:behaviou?r|api) (?:is|stays|remains) (?:unchanged|the same)\b",
    r"\bwithout (?:changing|any change to) (?:the |any )?(?:behaviou?r|api)\b",
    r"\b(?:pure|purely a|only a) refactor(?:ing)?\b",
)]
# A docs line about who may call an endpoint.
ACCESS_WORDS = re.compile(r"\baccess\b|\broles?\b|\bpermissions?\b|\b(?:un)?authenticated\b|\b(?:un)?authori[sz]ed\b"
                          r"|\bforbidden\b|\b40[13]\b", re.IGNORECASE)
SEGMENT = r"[^/\s`'\"()<>\[\]?#]+"  # one concrete or templated path segment
ANY_PATH = re.compile(r"(?<![\w/{}.:-])/[A-Za-z0-9_{}-]+")
HEADING = re.compile(r"#{1,6}\s")

LIMITS = [
    "This report was written by fixed rules, with no model. They match text: they do not judge what the PR, "
    "the docs or the observations mean.",
    "The rules read pr.md, comparison.json, coverage.json and after/docs, and quote the observation lines "
    "comparison.json points to. They do not read the source, the tests, test-results.json or before/.",
    "A change counts as described only when the PR names its endpoint: by path when the PR names any path, "
    "otherwise by its resource word. For an access change the PR must also name a role. A sentence that limits "
    "its own scope, such as one saying another resource is unchanged, is not understood.",
    "Docs lines are found by path and by section heading. A table or sentence that describes an operation in "
    "other words is not found.",
]


# --- Reading the bundle -------------------------------------------------------------------------------------------


def rules_sha256() -> str:
    return hashlib.sha256(Path(__file__).read_bytes()).hexdigest()


def text_lines(bundle: Bundle, name: str) -> list[str]:
    try:
        return bundle.text(name).splitlines() if bundle.has(name) else []
    except ToolError:
        return []


def citation(path: str, number: int, quote: str) -> dict:
    return {"path": path, "start_line": number, "end_line": number, "quote": quote}


def find_line(bundle: Bundle, name: str, target: str, anchor: str | None = None) -> dict | None:
    """A citation of the first match of `target` in file `name`, after the first line matching `anchor`."""
    lines = text_lines(bundle, name)
    start = 0
    if anchor:
        start = next((i + 1 for i, line in enumerate(lines) if re.search(anchor, line)), None)
        if start is None:
            return None
    for number in range(start + 1, len(lines) + 1):
        found = re.search(target, lines[number - 1])
        if found:
            return citation(name, number, found.group(0))
    return None


def split_endpoint(endpoint: str) -> tuple[str | None, str]:
    method, _, path = endpoint.partition(" ")
    return (method, path) if path.startswith("/") else (None, endpoint)


def path_pattern(path: str) -> re.Pattern:
    parts = re.split(r"(\{[^}]*\})", path)
    body = "".join(SEGMENT if part.startswith("{") else re.escape(part) for part in parts)
    return re.compile(r"(?<![\w/{}.-])" + body + r"(?![\w/{}-])")


def names_path(text: str, endpoint: str) -> bool:
    """`text` names the endpoint's path, with no other method written before it."""
    method, path = split_endpoint(endpoint)
    for found in path_pattern(path).finditer(text):
        written = re.search(r"\b(" + "|".join(HTTP_METHODS) + r")\W{0,2}$", text[max(0, found.start() - 12):found.start()])
        if written is None or method is None or written.group(1) == method:
            return True
    return False


def resource_words(endpoint: str) -> re.Pattern | None:
    literal = [part for part in split_endpoint(endpoint)[1].split("/") if part and not part.startswith("{")]
    if not literal:
        return None
    word = literal[-1]
    words = {word, word[:-1]} if word.endswith("s") and len(word) > 1 else {word}
    return re.compile(r"\b(?:" + "|".join(sorted(map(re.escape, words))) + r")\b", re.IGNORECASE)


def names_resource(text: str, endpoint: str) -> bool:
    words = resource_words(endpoint)
    return bool(words and words.search(text))


def names_word(text: str, word: str) -> bool:
    return bool(word) and re.search(r"(?<![\w-])" + re.escape(word) + r"(?![\w-])", text) is not None


def denial(pr: str) -> str | None:
    """The first PR line that says nothing changes in behavior, or None."""
    for line in pr.splitlines():
        if any(pattern.search(line) for pattern in DENIALS):
            return line.strip()
    return None


# --- What changed --------------------------------------------------------------------------------------------------


def status_of(side) -> object:
    side = side if isinstance(side, dict) else {}
    return side.get("status") if side.get("outcome", "response") == "response" else side.get("outcome")


def is_access_change(group: dict) -> bool:
    before, after = status_of(group.get("before")), status_of(group.get("after"))
    return before != after and bool({before, after} & ACCESS_STATUSES)


def described(group: dict) -> str:
    before, after = status_of(group.get("before")), status_of(group.get("after"))
    count = group.get("count")
    requests = f" ({count} request{'' if count == 1 else 's'})" if isinstance(count, int) else ""
    if before == after:
        what = ", ".join(map(str, group.get("differs_in") or [])) or "response"
        return f"for {group.get('identity')}, {before} both times with a different {what}{requests}"
    return f"for {group.get('identity')}, {before} before and {after} after{requests}"


def spec_described(difference: dict) -> str:
    where = "/".join(map(str, (difference.get("location") or [])[-2:]))
    return f"the OpenAPI document: {difference.get('category')} {difference.get('change')} ({where})"


def changes_by_endpoint(groups: list, differences: list) -> dict:
    endpoints = {}
    for group in groups:
        endpoints.setdefault(group["endpoint"], {"groups": [], "spec": []})["groups"].append(group)
    for difference in differences:
        endpoints.setdefault(difference["endpoint"], {"groups": [], "spec": []})["spec"].append(difference)
    return endpoints


def change_text(change: dict) -> str:
    return "; ".join([described(g) for g in change["groups"]] + [spec_described(d) for d in change["spec"]])


def observation(bundle: Bundle, runs: dict, group: dict, version: str) -> dict | None:
    """A citation of the observation line comparison.json points to for this group's first request."""
    run_file = runs.get(version) if isinstance(runs, dict) else None
    requests = group.get("requests") or []
    if not isinstance(run_file, str) or not requests or not isinstance(requests[0], dict):
        return None
    name, number = f"observe/{run_file}", requests[0].get(f"{version}_line")
    lines = text_lines(bundle, name)
    if type(number) is not int or not 1 <= number <= len(lines):
        return None
    line, side = lines[number - 1], group.get(version) or {}
    for target in (rf'"status":\s*{side.get("status")}\b' if isinstance(side.get("status"), int) else None,
                   rf'"outcome":\s*"{re.escape(str(side.get("outcome")))}"' if side.get("outcome") else None):
        found = target and re.search(target, line)
        if found:
            return citation(name, number, found.group(0))
    return citation(name, number, line.strip()[:200]) if line.strip() else None


def change_evidence(bundle: Bundle, runs: dict, endpoint: str, change: dict) -> list[dict]:
    if change["groups"]:
        first = sorted(change["groups"], key=lambda g: not is_access_change(g))[0]
        cited = [observation(bundle, runs, first, "after"), observation(bundle, runs, first, "before")]
    else:
        cited = [find_line(bundle, "comparison.json", r'"endpoint":\s*"' + re.escape(endpoint) + '"',
                           anchor=r'^\s*"before_vs_after":\s*\{')]
    return [c for c in cited if c]


# --- Docs locations ------------------------------------------------------------------------------------------------


def docs_sections(lines: list[str]) -> list[list[tuple[int, str, bool]]]:
    """The file's sections: each a list of (line number, text, fenced), headed by its heading line if it has one."""
    sections, current, fence = [], [], None
    for number, line in enumerate(lines, 1):
        stripped = line.lstrip()
        if fence:
            current.append((number, line, True))
            if stripped.startswith(fence):
                fence = None
            continue
        if stripped.startswith(("```", "~~~")):
            fence = stripped[:3]
            current.append((number, line, True))
            continue
        if HEADING.match(line):
            sections.append(current)
            current = [(number, line, None)]  # None: the heading itself
            continue
        current.append((number, line, False))
    sections.append(current)
    return [s for s in sections if s]


def docs_locations(bundle: Bundle, endpoint: str, change: dict) -> list[dict]:
    files = [name for name in bundle.files if name.startswith(DOCS) and name.endswith(".md")]
    parsed = {name: docs_sections(text_lines(bundle, name)) for name in files}
    by_path = [(name, s) for name in files for s in parsed[name]
               if any(names_path(text, endpoint) for _, text, _ in s)]
    by_heading = [(name, s) for name in files for s in parsed[name]
                  if s[0][2] is None and names_resource(s[0][1], endpoint)] if not by_path else []
    access = [g for g in change["groups"] if is_access_change(g)]
    identities = sorted({str(g.get("identity")) for g in access})
    found = []
    for name, lines in by_path or by_heading:
        prose = [(number, text) for number, text, fenced in lines if fenced is False and text.strip()]
        chosen = []
        if access:
            chosen = [(n, t) for n, t in prose if ACCESS_WORDS.search(t) or any(names_word(t, i) for i in identities)]
        if not chosen and by_path:
            chosen = [(n, t) for n, t in prose if names_path(t, endpoint)]
            if not chosen:
                chosen = [(n, t) for n, t, fenced in lines if fenced and names_path(t, endpoint)][:1]
        if not chosen and not by_path:
            chosen = prose[:1]
        found += [citation(name, n, t.strip()) for n, t in chosen]
    unique = []
    for item in found:
        if item not in unique:
            unique.append(item)
    return unique


# --- The rules -----------------------------------------------------------------------------------------------------


def listed(items: list[str], limit: int = 3) -> str:
    shown = items[:limit]
    more = f", and {len(items) - limit} more" if len(items) > limit else ""
    return ", ".join(shown) + more


def nothing_differs_problems(behavior: dict, specification: dict) -> list[str]:
    problems = []
    if behavior.get("result") not in COMPARED:
        problems.append(f"behavior was not compared ({behavior.get('reason') or 'no reason given'})")
    if section(specification, "before_vs_after").get("result") not in COMPARED:
        problems.append("the specifications of before and after were not compared")
    for version in ("before", "after"):
        result = section(section(specification, "committed"), version).get("result")
        if result != "matches":
            problems.append(f"the committed OpenAPI document of {version} does not match the one generated from "
                            f"its code ({result})")
    return problems


def decide(bundle: Bundle) -> tuple[dict | None, dict, str | None]:
    """The report (or None), the decisions taken, and why there is no report if there is none."""
    problems = evidence_problems(bundle)
    if problems:
        return None, {"rule": "1 evidence"}, "; ".join(problems)
    comparison = json.loads(bundle.text("comparison.json"))
    behavior, specification = section(comparison, "behavior"), section(comparison, "specification")
    runs = behavior.get("runs") if isinstance(behavior.get("runs"), dict) else {}
    groups = [g for g in behavior.get("groups") or [] if isinstance(g, dict) and isinstance(g.get("endpoint"), str)]
    compared = section(specification, "before_vs_after")
    differences = [d for d in (compared.get("differences") or []) if isinstance(d, dict)
                   and isinstance(d.get("endpoint"), str)] if compared.get("result") == "differences_found" else []
    changes = changes_by_endpoint(groups, differences)
    pr = bundle.text("pr.md") if bundle.has("pr.md") else ""
    pr_lines = pr.splitlines()
    tested = section(behavior, "tested").get("identities")
    roles = sorted({str(i) for i in (tested if isinstance(tested, list) else [])} | {str(g.get("identity")) for g in groups})
    scope = section(section(comparison, "scope"), "not_examined")
    not_examined = [str(s) for part in ("planner", "comparer") for s in (scope.get(part) or []) if str(s).strip()]
    not_examined += LIMITS
    decisions = {"differences": list(changes), "denial": None, "pr_names_paths": None,
                 "described": [], "not_described": []}

    report = {"classification": None, "summary": "", "question": None, "findings": [],
              "classification_evidence": [], "not_examined": not_examined, "undocumented": []}

    if not changes:
        incomplete = nothing_differs_problems(behavior, specification)
        result_line = find_line(bundle, "comparison.json", r'"result":\s*"[a-z_]+"', anchor=r'^\s*"behavior":\s*\{')
        spec_line = find_line(bundle, "comparison.json", r'"result":\s*"[a-z_]+"', anchor=r'^\s*"before_vs_after":\s*\{')
        report["classification_evidence"] = [c for c in (result_line, spec_line) if c]
        if incomplete:
            decisions["rule"] = "2 nothing differs, but not everything was compared"
            report.update(classification="needs_clarification",
                          summary="No difference was found, but not everything was compared: " + "; ".join(incomplete) + ".",
                          question="Not everything was compared, so it is not known whether the docs are still right: "
                                   + "; ".join(incomplete) + ". Can the comparison be completed, or the change described?")
            return report, decisions, None
        coverage = None
        if bundle.has("coverage.json"):
            try:
                coverage = json.loads(bundle.text("coverage.json"))
            except (ToolError, ValueError):
                coverage = "unreadable"
        classification, blockers = classification_when_nothing_differs(coverage)
        decisions["rule"] = "2 nothing differs: the coverage rule"
        cited = (find_line(bundle, "coverage.json", r'^  "result":\s*"[^"]*"')
                 or find_line(bundle, "coverage.json", r'^  "status":\s*"[^"]*"'))
        report["classification_evidence"] += [cited] if cited else []
        if classification == "no_change_detected":
            report.update(classification=classification,
                          summary="No difference was found in behavior or in the OpenAPI document, and every changed "
                                  "line ran while the two versions were observed.")
        else:
            report.update(classification=classification,
                          summary="No difference was found, but it is not known that the changed code ran: "
                                  + "; ".join(blockers) + ".",
                          question="No difference was found, but the changed code may not have run: "
                                   + "; ".join(blockers) + ". Should those paths be observed before concluding "
                                   "that nothing changed?")
        return report, decisions, None

    texts = {endpoint: change_text(change) for endpoint, change in changes.items()}
    summary_list = [f"{endpoint} ({texts[endpoint]})" for endpoint in changes]
    for endpoint, change in changes.items():
        evidence = change_evidence(bundle, runs, endpoint, change)
        places = docs_locations(bundle, endpoint, change)
        if places and evidence:
            report["findings"].append({
                "claim": f"{endpoint} changed: {texts[endpoint]}. These docs lines describe it as it was.",
                "locations": places, "evidence": evidence, "fix": None, "certainty": "confirmed", "unverified": None,
            })
        elif not places:
            report["undocumented"].append(f"{endpoint}: {texts[endpoint]}. No line in after/docs names it.")
        else:
            report["not_examined"].append(f"{endpoint} changed, but no observation line could be quoted for it.")
    first_change = next(iter(changes.items()))
    product = change_evidence(bundle, runs, *first_change)[:1]

    denied = denial(pr)
    if denied:
        decisions.update(rule="3 the PR denies a behavior change", denial=denied)
        number = next(i for i, line in enumerate(pr_lines, 1) if line.strip() == denied)
        report.update(classification="potential_regression",
                      summary=f"The PR says there is no behavior change, but behavior changed: {listed(summary_list)}.",
                      question=f'The PR says "{denied}", but {first_change[0]} changed: {texts[first_change[0]]}. '
                               "Was this change intended?",
                      classification_evidence=[citation("pr.md", number, denied)] + product)
        return report, decisions, None

    if behavior.get("result") not in COMPARED:
        decisions["rule"] = "4 behavior was not compared"
        report.update(classification="needs_clarification",
                      summary=f"The OpenAPI document changed, but behavior was not compared: {listed(summary_list)}.",
                      question=f"Behavior was not compared ({behavior.get('reason') or 'no reason given'}), so it is "
                               "not known what the change does. Can the comparison be repaired, or the change described?",
                      classification_evidence=product or report["classification_evidence"])
        return report, decisions, None

    by_paths = ANY_PATH.search(pr) is not None
    named_role = any(names_word(pr, role) for role in roles)
    explained, unexplained, pr_cited = [], [], []
    for endpoint, change in changes.items():
        names = names_path if by_paths else names_resource
        line = next((i for i, text in enumerate(pr_lines, 1) if names(text, endpoint)), None)
        access = any(is_access_change(g) for g in change["groups"])
        if line is not None and (named_role or not access):
            explained.append(endpoint)
            quote = citation("pr.md", line, pr_lines[line - 1].strip())
            if quote not in pr_cited:
                pr_cited.append(quote)
        else:
            unexplained.append(endpoint)
    decisions.update(pr_names_paths=by_paths, described=explained, not_described=unexplained)
    unexplained_access = [e for e in unexplained if any(is_access_change(g) for g in changes[e]["groups"])]

    if not unexplained:
        decisions["rule"] = "5 every change is described in the PR"
        report.update(classification="intended_change",
                      summary=f"The PR describes every change: {listed(summary_list)}. The docs lines that describe "
                              "the old behavior are listed.",
                      classification_evidence=pr_cited + product)
    elif explained and unexplained_access:
        decisions["rule"] = "5 an access change the PR does not describe, beside one it does"
        target = unexplained_access[0]
        cited = change_evidence(bundle, runs, target, changes[target])[:1]
        report.update(classification="potential_regression",
                      summary=f"The PR describes {listed(explained)}, but not an access change to "
                              f"{listed(unexplained_access)}.",
                      question=f"The PR describes {listed(explained)}, but not this change to {target}: "
                               f"{texts[target]}. Is it intended?",
                      classification_evidence=pr_cited[:1] + cited)
    else:
        decisions["rule"] = "5 a change the PR does not describe"
        cited = change_evidence(bundle, runs, unexplained[0], changes[unexplained[0]])[:1]
        report.update(classification="needs_clarification",
                      summary=f"The PR does not describe every change. Not described: {listed(unexplained)}.",
                      question="The PR does not say whether these changes are intended: "
                               + listed([f"{e} ({texts[e]})" for e in unexplained]) + ". Are they?",
                      classification_evidence=cited or product)
    return report, decisions, None


# --- Outputs -------------------------------------------------------------------------------------------------------


def render(report: dict) -> str:
    def cited(c):
        return f"`{c['path']}` lines {c['start_line']}-{c['end_line']}: \"{c['quote']}\""

    out = ["# Documentation investigation report", "",
           "Written by fixed rules, with no model, and checked by code: every quote exists where it is cited. "
           "Whether the evidence proves each claim has not been judged by a human.", "",
           f"**Classification:** `{report['classification']}`", "", report["summary"], ""]
    if report["question"]:
        out += [f"**Question for a human:** {report['question']}", ""]
    out += ["## Why this classification", ""] + [f"- {cited(c)}" for c in report["classification_evidence"]] + [""]
    for number, finding in enumerate(report["findings"], 1):
        out += [f"## Finding {number} ({finding['certainty']})", "", finding["claim"], "", "Docs locations:"]
        out += [f"- {cited(c)}" for c in finding["locations"]]
        out += ["", "Evidence:"] + [f"- {cited(c)}" for c in finding["evidence"]] + [""]
    if report["undocumented"]:
        out += ["## Not documented anywhere", ""] + [f"- {item}" for item in report["undocumented"]] + [""]
    out += ["## Not examined", ""] + [f"- {item}" for item in report["not_examined"]]
    return "\n".join(out) + "\n"


def write_atomically(path: Path, text: str) -> None:
    temporary = path.with_name(f".{path.name}.writing")
    try:
        temporary.write_text(text, encoding="utf-8", newline="\n")
        os.replace(temporary, path)
    finally:
        if temporary.exists():
            temporary.unlink()


def run(bundle_dir: Path, output: Path, session=None) -> dict:
    """Write run.json, and report.json and report.md if there is a report. The harness's Method.run signature."""
    bundle = Bundle(bundle_dir)  # refuses a bundle holding answer keys or scoring material
    report, decisions, no_report = decide(bundle)
    texts, attempts = {}, []
    if report is None:
        status, reason = "no_report", no_report
    else:
        comparison = json.loads(bundle.text("comparison.json"))
        checked, problems = check_report(report, bundle, comparison)
        attempts = [{"attempt": 1, "accepted": checked is not None, "problems": problems}]
        if checked is None:
            status, reason = "report_rejected", "the baseline's report broke the report rules: " + "; ".join(problems)
        else:
            status, reason = "report_accepted", None
            data = checked.model_dump(mode="json")
            texts["report.json"] = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
            texts["report.md"] = render(data)
    record = {
        "type": "deterministic_run", "format": FORMAT, "method": METHOD, "status": status, "reason": reason,
        "classification": report["classification"] if status == "report_accepted" else None,
        "decisions": decisions, "rules_sha256": rules_sha256(), "turns": 0, "usage": dict(USAGE), "cost_usd": 0,
        "report_attempts": attempts, "outputs": sorted([*texts, "run.json"]),
    }
    texts["run.json"] = json.dumps(record, indent=2, ensure_ascii=False, sort_keys=True) + "\n"
    output.mkdir(parents=True, exist_ok=True)
    for name, text in texts.items():  # run.json last: a reader that finds it finds the rest whole
        write_atomically(output / name, text)
    return record


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Classify a prepared case bundle with fixed rules, with no model.")
    parser.add_argument("--bundle", type=Path, required=True, help="a bundle prepared by scripts/prepare_case.py")
    parser.add_argument("--output", type=Path, required=True, help="the folder for run.json and the report")
    args = parser.parse_args(argv)
    try:
        record = run(args.bundle, args.output)
    except BundleError as error:
        print(json.dumps({"type": "failed", "reason": str(error)}))
        return 2
    print(json.dumps({"type": "deterministic_run", "status": record["status"],
                      "classification": record["classification"], "output": args.output.name}))
    return 0 if record["status"] == "report_accepted" else 1


if __name__ == "__main__":
    sys.exit(main())
