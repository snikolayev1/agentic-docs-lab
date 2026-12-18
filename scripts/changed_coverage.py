"""Which changed lines of application source ran while both versions were observed.

    python scripts/changed_coverage.py --bundle DIR [--settings FILE]

Reads a prepared bundle: change.diff, the before/ and after/ trees,
observe/investigation.json, and the lines file each version's planned-order
run wrote (observe/<version>/lines.json). Writes coverage.json in the bundle.

A changed line is a line the diff removes, checked against the before
version's run, or a line it adds, checked against the after version's run.
Only lines that hold code count: blank lines and comments never run. A
changed line with no code of its own, such as one element of a constant tuple
written over several lines, counts as the first line of the statement that
holds it.

Why: when the comparison finds no difference, that means something only if
the observation reached the change. "No change" cannot be concluded from
requests that never ran the changed code. no_change_blockers() says why it
cannot, and classification_when_nothing_differs() turns that into the
deterministic answer.

status:
  complete    every changed file in the source folder was measured
  incomplete  something could not be measured. The reasons say what.

Line coverage is not proof of behavior. LIMITATIONS says what it does not
show, and coverage.json carries the same list.

Exit codes: 0 coverage.json written, complete; 1 written, incomplete;
2 refused, nothing written.
"""

import argparse
import ast
import json
import re
import sys
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SETTINGS_PATH = ROOT / "evals" / "observe.json"
FORMAT = 1
VERSIONS = ("before", "after")
HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
METHOD = (
    "Each version's planned-order run records, with Python's sys.monitoring, every line of the version's "
    "source folder that runs, from the moment the version is imported to the last request. A changed line "
    "counts as run if that record holds it. A changed line with no code of its own, inside a statement written "
    "over several lines, counts as the first line of that statement that holds code."
)
LIMITATIONS = [
    "A line that ran is not proof that its behavior was observed or is correct. It shows only that the line "
    "was executed at least once. Whether any response differed is the comparison's finding, not this one.",
    "Lines are recorded from the moment the version is imported. Definitions, decorators and constants run "
    "at import, so they count as run even if no request used them.",
    "Only whole lines are measured, not each branch within a line: a line such as `x = a if c else b` counts "
    "as run when either branch ran.",
    "Behavior that depends on data, state, time or settings that the planned requests did not vary is not "
    "measured by whether a line ran.",
    "Lines are recorded in each version's planned run only. The reversed and shuffled runs send the same "
    "requests.",
    "Only Python files in the source folder are measured. Another changed file in the source folder is listed "
    "as not measured and makes the coverage incomplete. Changes outside it, such as docs and tests, are "
    "listed as not measured and do not.",
    "Lines are recorded while the versions are observed, not while their tests run.",
]


def path_of(name: str, prefix: str) -> str | None:
    if name == "/dev/null":
        return None
    return name[len(prefix):] if name.startswith(prefix) else name


def parse_diff(text: str) -> list[dict]:
    """Each file in a git diff, with the line numbers it removes (old file) and adds (new file)."""
    files: list[dict] = []
    current = None
    old_left = new_left = 0
    old_line = new_line = 0
    for line in text.splitlines():
        if line.startswith("diff --git "):
            old, _, new = line[len("diff --git "):].partition(" b/")
            current = {"old": path_of(old, "a/"), "new": new, "removed": [], "added": [], "binary": False}
            files.append(current)
            old_left = new_left = 0
            continue
        if current is None:
            continue
        if old_left > 0 or new_left > 0:  # inside a hunk
            if line.startswith("-"):
                current["removed"].append(old_line)
                old_line, old_left = old_line + 1, old_left - 1
            elif line.startswith("+"):
                current["added"].append(new_line)
                new_line, new_left = new_line + 1, new_left - 1
            elif not line.startswith("\\"):  # context; "\ No newline at end of file" is neither
                old_line, old_left = old_line + 1, old_left - 1
                new_line, new_left = new_line + 1, new_left - 1
            continue
        hunk = HUNK.match(line)
        if hunk:
            old_line, new_line = int(hunk[1]), int(hunk[3])
            old_left = 1 if hunk[2] is None else int(hunk[2])
            new_left = 1 if hunk[4] is None else int(hunk[4])
        elif line.startswith("--- "):
            current["old"] = path_of(line[4:], "a/")
        elif line.startswith("+++ "):
            current["new"] = path_of(line[4:], "b/")
        elif line.startswith("Binary files "):
            current["binary"] = True
    return files


def executable_lines(text: str, name: str) -> set[int]:
    """The lines of Python source that hold code, as the compiler numbers them. Raises SyntaxError."""
    code = compile(text, name, "exec", dont_inherit=True)
    lines: set[int] = set()
    todo = [code]
    while todo:
        current = todo.pop()
        lines.update(line for _, _, line in current.co_lines() if line is not None and line > 0)
        todo.extend(const for const in current.co_consts if isinstance(const, types.CodeType))
    return lines


def statement_lines(text: str, executable: set[int]) -> dict[int, int]:
    """For each line of a statement, or of a block's header, the first of its lines that holds code."""
    mapping: dict[int, int] = {}
    for node in ast.walk(ast.parse(text)):
        if not isinstance(node, ast.stmt):
            continue
        body = [child.lineno for child in getattr(node, "body", []) if isinstance(child, ast.stmt)]
        end = min(body) - 1 if body else node.end_lineno
        code = [line for line in range(node.lineno, end + 1) if line in executable]
        for line in range(node.lineno, end + 1):
            if code:
                mapping[line] = code[0]
    return mapping


def changed_code_lines(text: str, name: str, numbers: list[int]) -> list[int]:
    """The lines with code that the changed lines `numbers` belong to. Raises SyntaxError."""
    executable = executable_lines(text, name)
    statements = statement_lines(text, executable)
    found = {number if number in executable else statements.get(number) for number in numbers}
    return sorted(found - {None})


def line_ranges(numbers: list[int]) -> str:
    """[3, 4, 7] -> "3-4, 7"."""
    parts, start = [], None
    for index, number in enumerate(numbers):
        if start is None:
            start = number
        if index + 1 == len(numbers) or numbers[index + 1] != number + 1:
            parts.append(str(start) if start == number else f"{start}-{number}")
            start = None
    return ", ".join(parts)


def classify_changes(changes: list[dict], source_dir: str) -> tuple[dict, list[dict], list[str]]:
    """Which changed lines to measure in each version, what cannot be measured, and why that matters."""
    prefix = source_dir.rstrip("/") + "/"
    wanted: dict[str, dict[str, list[int]]] = {version: {} for version in VERSIONS}
    not_measured, reasons = [], []
    for change in changes:
        names = [name for name in (change["old"], change["new"]) if name]
        shown = change["new"] or change["old"]
        if any(name.startswith('"') for name in names):
            not_measured.append({"path": shown, "reason": "git quoted its name, so it cannot be matched to a file"})
            reasons.append(f"{shown} changed, and its name cannot be matched to a file")
            continue
        if not any(name.startswith(prefix) for name in names):
            not_measured.append({"path": shown, "reason": f"not in the source folder {prefix}"})
            continue
        if change["binary"] or not all(name.endswith(".py") for name in names):
            not_measured.append({"path": shown, "reason": "in the source folder, but not Python, so line coverage cannot measure it"})
            reasons.append(f"{shown} changed in the source folder, and line coverage cannot measure it")
            continue
        if change["old"] and change["new"] and change["old"] != change["new"]:
            not_measured.append({"path": shown, "reason": f"renamed from {change['old']}"})
            reasons.append(f"{shown} was renamed, and line coverage cannot measure what a rename changes")
            continue
        if change["old"] and change["removed"]:
            wanted["before"][change["old"]] = change["removed"]
        if change["new"] and change["added"]:
            wanted["after"][change["new"]] = change["added"]
    return wanted, sorted(not_measured, key=lambda item: item["path"]), reasons


def planned_run_finished(investigation, version: str) -> bool:
    processes = investigation.get("processes") if isinstance(investigation, dict) else None
    planned = [
        process for process in processes or [] if isinstance(process, dict)
        and (process.get("version"), process.get("mode"), process.get("order")) == (version, "run", "planned")
    ]
    return len(planned) == 1 and planned[0].get("outcome") == "finished"


def read_lines(bundle: Path, version: str, source_dir: str, investigation) -> tuple[dict | None, str | None]:
    """The lines that ran in `version`, by file, or None and the reason they cannot be trusted."""
    name = f"observe/{version}/lines.json"
    if not planned_run_finished(investigation, version):
        return None, f"{version}'s planned run did not finish, so {name} is not trusted"
    try:
        record = json.loads((bundle / name).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None, f"{name} is missing, so it is not known which changed lines of {version} ran"
    except (OSError, UnicodeDecodeError, ValueError) as error:
        return None, f"{name} could not be read ({type(error).__name__})"
    if not (isinstance(record, dict) and record.get("type") == "lines" and record.get("label") == version
            and record.get("source_dir") == source_dir and isinstance(record.get("files"), dict)):
        return None, f"{name} is not a lines record of {version}'s {source_dir} folder"
    for lines in record["files"].values():
        if not isinstance(lines, list) or not all(type(number) is int for number in lines):
            return None, f"{name} holds a line number that is not a whole number"
    return {path: set(lines) for path, lines in record["files"].items()}, None


def measure(bundle: Path, source_dir: str = "src") -> dict:
    bundle = Path(bundle)
    reasons: list[str] = []
    unknown = False
    try:
        changes = parse_diff((bundle / "change.diff").read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError) as error:
        changes, unknown = [], True
        reasons.append(f"change.diff could not be read ({type(error).__name__}), so the changed lines are not known")
    wanted, not_measured, problems = classify_changes(changes, source_dir)
    reasons += problems
    try:
        investigation = json.loads((bundle / "observe" / "investigation.json").read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError):
        investigation = None

    files = []
    for version in VERSIONS:
        if not wanted[version]:
            continue
        ran, problem = read_lines(bundle, version, source_dir, investigation)
        if problem:
            reasons.append(problem)
        for path, numbers in sorted(wanted[version].items()):
            shown = f"{version}/{path}"
            try:
                changed = changed_code_lines((bundle / version / path).read_text(encoding="utf-8"), shown, numbers)
            except (OSError, UnicodeDecodeError, SyntaxError, ValueError) as error:
                reasons.append(f"{shown} could not be read as Python ({type(error).__name__}), so its changed lines are not known")
                unknown = True
                continue
            if not changed:
                continue
            if ran is None:
                unknown = True
                files.append({"path": shown, "version": version, "changed": changed, "reached": None, "unreached": None})
                continue
            reached = sorted(set(changed) & ran.get(path, set()))
            unreached = sorted(set(changed) - set(reached))
            files.append({"path": shown, "version": version, "changed": changed, "reached": reached, "unreached": unreached})

    totals = {
        "changed": sum(len(item["changed"]) for item in files),
        "reached": sum(len(item["reached"] or []) for item in files),
        "unreached": sum(len(item["unreached"] or []) for item in files),
    }
    if totals["unreached"]:
        result = "some_unreached"
    elif unknown:
        result = "not_known"
    else:
        result = "all_reached" if totals["changed"] else "no_executable_changes"
    return {
        "type": "changed_line_coverage", "format": FORMAT,
        "status": "incomplete" if reasons else "complete", "reasons": reasons,
        "result": result, "source_dir": source_dir, "totals": totals,
        "files": files, "not_measured": not_measured,
        "lines_files": {version: f"observe/{version}/lines.json" for version in VERSIONS},
        "method": METHOD, "limitations": LIMITATIONS,
    }


def no_change_blockers(coverage) -> list[str]:
    """Why this coverage record does not allow concluding no_change_detected. Empty if it does."""
    if coverage is None:
        return ["coverage.json is missing, so it is not known whether the changed lines ran"]
    if not isinstance(coverage, dict) or coverage.get("type") != "changed_line_coverage":
        return ["coverage.json is not a changed-line coverage record"]
    files = coverage.get("files")
    if not isinstance(files, list) or not all(isinstance(item, dict) and isinstance(item.get("path"), str) for item in files):
        return ["coverage.json has no readable list of changed files"]
    blockers = []
    complete = coverage.get("status") == "complete"
    if not complete:
        reasons = coverage.get("reasons") if isinstance(coverage.get("reasons"), list) else []
        blockers.append("coverage is incomplete: " + ("; ".join(map(str, reasons)) or "no reason given"))
    for item in files:
        unreached = item.get("unreached")
        if unreached is None:
            if complete:
                blockers.append(f"{item['path']}: it is not recorded which changed lines ran")
        elif not isinstance(unreached, list) or not all(type(number) is int for number in unreached):
            blockers.append(f"{item['path']}: the changed lines that did not run are not readable")
        elif unreached:
            blockers.append(f"{len(unreached)} changed lines of {item['path']} did not run while it was observed: "
                            f"lines {line_ranges(unreached)}")
    return blockers


def classification_when_nothing_differs(coverage) -> tuple[str, list[str]]:
    """The deterministic answer when the comparison found no difference: no_change_detected only if
    every changed executable line ran. Otherwise needs_clarification, with the reasons."""
    blockers = no_change_blockers(coverage)
    return ("needs_clarification" if blockers else "no_change_detected"), blockers


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Measure which changed lines ran while a case was observed.")
    parser.add_argument("--bundle", type=Path, required=True, help="a bundle prepared by prepare_case.py")
    parser.add_argument("--settings", type=Path, default=SETTINGS_PATH, help="defaults to our evals/observe.json")
    args = parser.parse_args(argv)
    if not args.bundle.is_dir():
        print(json.dumps({"type": "failed", "reason": "the bundle folder does not exist"}))
        return 2
    try:
        source_dir = json.loads(args.settings.read_text(encoding="utf-8"))["source_dir"]
        if not isinstance(source_dir, str) or not source_dir:
            raise ValueError("source_dir is not a folder name")
    except (OSError, UnicodeDecodeError, ValueError, KeyError, TypeError) as error:
        print(json.dumps({"type": "failed", "reason": f"the settings could not be read: {type(error).__name__}"}))
        return 2
    coverage = measure(args.bundle, source_dir)
    text = json.dumps(coverage, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    (args.bundle / "coverage.json").write_text(text, encoding="utf-8", newline="\n")
    print(json.dumps({"type": "coverage", "status": coverage["status"], "result": coverage["result"],
                      "file": "coverage.json"}))
    return 0 if coverage["status"] == "complete" else 1


if __name__ == "__main__":
    sys.exit(main())
