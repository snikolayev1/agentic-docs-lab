"""What the agent can see of a case bundle: the briefing and four read-only tools.

The model never opens a file itself. It asks for a tool by name, and the
functions here decide what it gets back. A path it names must be one of the
bundle's own regular files, listed when the bundle is opened, so nothing
outside the bundle can be reached however the path is spelled. Every result
is capped, and a result that was cut says so and says how to get the rest.

The briefing is the model's first message. It is built here by code from the
bundle's files, so every number in it comes from comparison.json and not from
a model's summary.
"""

import json
import os
from pathlib import Path

from changed_coverage import line_ranges

OBSERVE = "observe"  # the supervisor's folder inside a prepared bundle
# The files in observe/ that read_file opens: the planned runs, which the
# comparison is made from and which reports quote, which lines ran, and the
# plan's summary. The rest is the supervisor's own material: stored process
# output, the dataset, the descriptions, the full plan and the two runs in
# other orders. comparison.json summarizes it, and the observation tools reach
# the observations with their file and line.
OBSERVE_READABLE = {
    f"{OBSERVE}/before/run-planned.jsonl", f"{OBSERVE}/after/run-planned.jsonl",
    f"{OBSERVE}/before/lines.json", f"{OBSERVE}/after/lines.json", f"{OBSERVE}/plan-summary.txt",
}
# A bundle holding any of these is refused: the agent must never see answers.
FORBIDDEN_FILES = {"answer.json", "case.json", "SCORING.md"}
FORBIDDEN_FOLDERS = {"evals"}

MAX_QUERY = 200
MAX_MATCHES = 40
MAX_MATCH_CHARS = 300
MAX_READ_LINES = 200
MAX_READ_CHARS = 16_000
GROUP_PAGE = 20
EXAMPLES = 3
EXAMPLE_BODY_CHARS = 1_500
OBSERVATION_BODY_CHARS = 3_000
BRIEFING_GROUPS = 40
BRIEFING_DIFFERENCES = 20
DIFF_INLINE_CHARS = 12_000
VALUE_CHARS = 300
SPAN_SENTINEL = "@@comparison-span-sentinel@@"


class BundleError(Exception):
    """The bundle cannot be used at all."""


class ToolError(Exception):
    """A tool call was refused. The message goes back to the model."""


def shown(given) -> str:
    """A path as it may be repeated back to the model: never an absolute one."""
    text = str(given)
    if os.path.isabs(text) or text.startswith(("/", "\\")) or ":" in text[:3] or ".." in text:
        return "that path"
    return repr(text[:200])


def whole(value, name: str, minimum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        if isinstance(value, str) and value.strip().isdigit():
            value = int(value)
        else:
            raise ToolError(f"{name} must be a whole number")
    if value < minimum:
        raise ToolError(f"{name} must be at least {minimum}")
    return value


class Bundle:
    """The files of one case bundle, listed once, and read only through here."""

    def __init__(self, root):
        root = Path(root)
        if not root.is_dir():
            raise BundleError("the bundle folder does not exist")
        self.root = root.resolve()
        files = []
        for folder, folders, names in os.walk(self.root):
            here = Path(folder)
            # Links and junctions are not followed: they could lead out of the bundle.
            folders[:] = sorted(d for d in folders if not ((here / d).is_symlink() or (here / d).is_junction()))
            for name in names:
                path = here / name
                if path.is_symlink() or not path.is_file():
                    continue
                files.append(path.relative_to(self.root).as_posix())
        forbidden = [
            name for name in files
            if name.rsplit("/", 1)[-1] in FORBIDDEN_FILES or set(name.split("/")[:-1]) & FORBIDDEN_FOLDERS
        ]
        if forbidden:
            raise BundleError("the bundle holds answer keys or scoring material: " + ", ".join(forbidden[:5]))
        self.files = sorted(files)
        self._file_set = set(self.files)
        self._folders = {"/".join(name.split("/")[:depth]) for name in self.files
                         for depth in range(1, name.count("/") + 1)}
        self._texts = {}
        self._comparison = None
        self._spans = None
        self._observations = None

    # --- Paths and text ---

    @staticmethod
    def normal(given) -> str:
        if not isinstance(given, str):
            raise ToolError("a path must be text")
        name = given.strip().replace("\\", "/")
        while name.startswith("./"):
            name = name[2:]
        return name.rstrip("/")

    def has(self, name: str) -> bool:
        return name in self._file_set

    def file(self, given) -> str:
        name = self.normal(given)
        if name not in self._file_set:
            raise ToolError(f"{shown(given)} is not a file in the bundle. Paths are relative to the bundle, "
                            "for example after/docs/index.md. The file list is in the briefing.")
        return name

    def scope(self, given) -> list[str]:
        name = self.normal(given or "")
        if name in ("", "."):
            return self.files
        if name in self._file_set:
            return [name]
        if name in self._folders:
            return [f for f in self.files if f.startswith(name + "/")]
        raise ToolError(f"{shown(given)} is not a file or folder in the bundle")

    def text(self, name: str) -> str:
        if name not in self._texts:
            if name not in self._file_set:
                raise ToolError(f"{shown(name)} is not a file in the bundle")
            try:
                self._texts[name] = (self.root / name).read_bytes().decode("utf-8")
            except UnicodeDecodeError:
                raise ToolError(f"{shown(name)} is not a text file") from None
        return self._texts[name]

    def lines(self, name: str) -> list[str]:
        return self.text(name).splitlines()

    # --- The comparison and the observations ---

    def comparison(self) -> dict:
        if self._comparison is None:
            if not self.has("comparison.json"):
                raise ToolError("the bundle has no comparison.json")
            self._comparison = json.loads(self.text("comparison.json"))
        return self._comparison

    def spans(self) -> dict:
        """Line ranges in comparison.json of the items the briefing points at."""
        if self._spans is None:
            data = json.loads(self.text("comparison.json"))
            paths = {}
            behavior = data.get("behavior") or {}
            for index, _ in enumerate(behavior.get("groups") or []):
                paths[("group", index)] = ("behavior", "groups", index)
            for index, _ in enumerate(behavior.get("access") or []):
                paths[("access", index)] = ("behavior", "access", index)
            specification = data.get("specification") or {}
            for index, _ in enumerate((specification.get("before_vs_after") or {}).get("differences") or []):
                paths[("difference", index)] = ("specification", "before_vs_after", "differences", index)
            for version in (specification.get("committed") or {}):
                paths[("committed", version)] = ("specification", "committed", version)
            self._spans = json_spans(self.text("comparison.json"), data, paths)
        return self._spans

    def run_files(self) -> dict:
        behavior = self.comparison().get("behavior") or {}
        runs = behavior.get("runs") or {}
        return {version: f"{OBSERVE}/{runs[version]}" for version in ("before", "after") if version in runs}

    def observations(self) -> tuple[dict, dict]:
        """Every observation by request ID, for each version, and the planned requests."""
        if self._observations is None:
            behavior = self.comparison().get("behavior") or {}
            files = self.run_files()
            if not files:
                raise ToolError(f"there are no observations: behavior was not compared ({behavior.get('reason')})")
            found = {}
            for version, name in files.items():
                found[version] = {}
                if not self.has(name):
                    continue
                for number, line in enumerate(self.lines(name), 1):
                    try:
                        record = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(record, dict) and record.get("type") == "observation":
                        found[version][record.get("id")] = (number, record)
            plan = {}
            if self.has(f"{OBSERVE}/plan.json"):
                for request in json.loads(self.text(f"{OBSERVE}/plan.json")).get("requests", []):
                    plan[request.get("id")] = request
            self._observations = (found, plan)
        return self._observations


# --- Which evidence may go to a model ------------------------------------------------------------------------

STATUSES = {"invalid", "incomplete", "incomparable", "inconsistent", "complete"}  # as scripts/compare_runs.py writes them
COMPARED = {"differences_found", "no_differences_found"}
COMMITTED_COMPARED = {"matches", "differs"}
# What an evaluation needs in every bundle, and what each file must hold.
REQUIRED_FILES = {"pr.md": "text", "change.diff": "text", "test-results.json": "list", "comparison.json": "object",
                  "coverage.json": "object", f"{OBSERVE}/investigation.json": "object"}


def section(value, name: str) -> dict:
    found = value.get(name) if isinstance(value, dict) else None
    return found if isinstance(found, dict) else {}


def evidence_problems(bundle: Bundle, complete: bool = False) -> list[str]:
    """Why the bundle's evidence may not go to a model. Empty when it may.

    Always refused: comparison.json missing, unreadable or of an unknown status, and an invalid
    investigation, from which nothing may go to a model (design/comparer.md). With `complete`, as an
    evaluation needs, every required file must also be readable, the investigation complete, and behavior
    and both parts of the specification compared. Incomplete evidence is still evidence for an ordinary
    investigation: the report rules forbid concluding from it that nothing changed, and the answer may be
    a question for a human. Coverage is not judged here: a coverage gap is reported, not refused.
    """
    if not bundle.has("comparison.json"):
        return ["comparison.json is missing: prepare the case with scripts/prepare_case.py"]
    try:
        comparison = json.loads(bundle.text("comparison.json"))
    except (ToolError, ValueError):
        return ["comparison.json is not readable JSON"]
    status = section(comparison, "investigation").get("status")
    if not isinstance(comparison, dict) or comparison.get("type") != "comparison" or status not in STATUSES:
        return ["comparison.json is not a comparison with a known investigation status"]
    if status == "invalid":
        return ["the investigation is invalid, so nothing from it may go to a model"]
    if not complete:
        return []

    problems, read = [], {}
    for name, kind in REQUIRED_FILES.items():
        if not bundle.has(name):
            problems.append(f"{name} is missing")
            continue
        try:
            read[name] = bundle.text(name) if kind == "text" else json.loads(bundle.text(name))
        except (ToolError, ValueError):
            problems.append(f"{name} is not readable")
            continue
        if kind == "list" and not isinstance(read[name], list):
            problems.append(f"{name} is not a list")
        elif kind == "object" and not isinstance(read[name], dict):
            problems.append(f"{name} is not a JSON object")
    if status != "complete":
        problems.append(f"the investigation is {status}, not complete")
    behavior = section(comparison, "behavior")
    if behavior.get("result") not in COMPARED:
        problems.append(f"behavior was not compared ({behavior.get('reason')})")
    specification = section(comparison, "specification")
    if section(specification, "before_vs_after").get("result") not in COMPARED:
        problems.append("the specifications of before and after were not compared")
    for version in ("before", "after"):
        if section(section(specification, "committed"), version).get("result") not in COMMITTED_COMPARED:
            problems.append(f"the committed specification of {version} was not compared with the one generated "
                            "from its code")
    observed = read.get(f"{OBSERVE}/investigation.json")
    if isinstance(observed, dict) and observed.get("status") != status:
        problems.append(f"{OBSERVE}/investigation.json says {observed.get('status')}, comparison.json says {status}")
    return problems


def json_spans(text: str, data, paths: dict) -> dict:
    """Find the lines each path occupies in `text`, the JSON file `data` was read from.

    The comparer writes with indent=2, sorted keys and a final newline. If the
    file was written some other way, no line numbers are given rather than
    wrong ones.
    """
    def dump(value):
        return json.dumps(value, indent=2, sort_keys=True, ensure_ascii=False)

    if dump(data) + "\n" != text:
        return {}
    spans = {}
    for key, path in paths.items():
        parent = data
        for step in path[:-1]:
            parent = parent[step]
        original = parent[path[-1]]
        parent[path[-1]] = SPAN_SENTINEL
        try:
            dumped = dump(data).splitlines()
        finally:
            parent[path[-1]] = original
        start = next(n for n, line in enumerate(dumped, 1) if SPAN_SENTINEL in line)
        spans[key] = (start, start + len(dump(original).splitlines()) - 1)
    return spans


def compact(value, limit: int = VALUE_CHARS) -> str:
    text = value if isinstance(value, str) else json.dumps(value, sort_keys=True, ensure_ascii=False)
    return text if len(text) <= limit else text[:limit] + " … [cut]"


def cut_record(record, limit: int, file: str, line) -> dict | None:
    """A copy of an observation with long bodies cut, saying where the full one is."""
    if not isinstance(record, dict):
        return record
    record = {key: value for key, value in record.items() if key != "type"}
    for key in ("body", "body_text"):
        if key in record:
            text = record[key] if isinstance(record[key], str) else json.dumps(
                record[key], sort_keys=True, ensure_ascii=False)
            if len(text) > limit:
                where = f"{file} line {line}" if line else file
                record[key] = f"{text[:limit]} … [cut at {limit} characters; the full response is in {where}]"
    return record


# --- The four read-only tools -----------------------------------------------------


def search_files(bundle: Bundle, query, path="") -> str:
    if not isinstance(query, str) or not query.strip():
        raise ToolError("the query is empty")
    if len(query) > MAX_QUERY:
        raise ToolError(f"the query is longer than {MAX_QUERY} characters")
    if Bundle.normal(path or "").split("/")[0] == OBSERVE:
        raise ToolError(f"{OBSERVE}/ is not searched, because one of its lines is a whole response. "
                        "Use get_behavior_group and get_observation for observations.")
    names = [name for name in bundle.scope(path) if not name.startswith(OBSERVE + "/")]
    needle = query.casefold()
    matches = []
    for name in names:
        try:
            lines = bundle.lines(name)
        except ToolError:
            continue
        for number, line in enumerate(lines, 1):
            if needle in line.casefold():
                matches.append((name, number, line))
    where = f" under {Bundle.normal(path)}" if Bundle.normal(path or "") not in ("", ".") else ""
    total = len(matches)
    if total > MAX_MATCHES:
        header = (f"{MAX_MATCHES} of {total} matches for {query!r}{where}. "
                  "Narrow the query or the path to see the rest.")
    else:
        header = f"{total} {'match' if total == 1 else 'matches'} for {query!r}{where}."
    body = [f"{name}:{number}: {excerpt(line, needle)}" for name, number, line in matches[:MAX_MATCHES]]
    return "\n".join([header, *body])


def excerpt(line: str, needle: str) -> str:
    if len(line) <= MAX_MATCH_CHARS:
        return line
    at = max(line.casefold().find(needle), 0)
    start = max(0, at - 100)
    piece = line[start:start + MAX_MATCH_CHARS]
    return ("… " if start else "") + piece + " …"


def read_file(bundle: Bundle, path, start_line=1, end_line=None) -> str:
    name = bundle.file(path)
    if name.startswith(OBSERVE + "/") and name not in OBSERVE_READABLE:
        raise ToolError(f"read_file does not open {name}. In observe/ it opens only "
                        + ", ".join(sorted(OBSERVE_READABLE)) + ". For an observation, use get_observation or "
                        "get_behavior_group: they give its file and line in run-planned.jsonl.")
    lines = bundle.lines(name)
    count = len(lines)
    start = whole(1 if start_line is None else start_line, "start_line", 1)
    if count == 0:
        return f"{name} is empty."
    if start > count:
        raise ToolError(f"{name} has {count} lines, so start_line {start} is past the end")
    wanted = count if end_line is None else whole(end_line, "end_line", 1)
    if wanted < start:
        raise ToolError("end_line is before start_line")
    wanted = min(wanted, count)
    end = min(wanted, start + MAX_READ_LINES - 1)
    shown_lines, used, last = [], 0, start - 1
    for number in range(start, end + 1):
        line = lines[number - 1]
        if len(line) > MAX_READ_CHARS:
            line = line[:MAX_READ_CHARS] + " … [line cut]"
        entry = f"{number:>5}| {line}"
        if shown_lines and used + len(entry) + 1 > MAX_READ_CHARS:
            break
        shown_lines.append(entry)
        used += len(entry) + 1
        last = number
    parts = [f"{name}, lines {start}-{last} of {count}"] + shown_lines
    if last < wanted:
        parts.append(f"[Shown up to line {last}. To continue, call read_file with start_line={last + 1}.]")
    return "\n".join(parts)


def get_behavior_group(bundle: Bundle, group, offset=0) -> str:
    behavior = bundle.comparison().get("behavior") or {}
    groups = behavior.get("groups")
    if behavior.get("result") == "not_compared" or groups is None:
        raise ToolError(f"behavior was not compared: {behavior.get('reason')}")
    number = whole(group, "group", 1)
    if number > len(groups):
        plural = "" if len(groups) == 1 else "s"
        raise ToolError(f"there is no group {number}; the comparison has {len(groups)} group{plural}")
    start = whole(offset or 0, "offset", 0)
    item = groups[number - 1]
    files = bundle.run_files()
    requests = item.get("requests") or []
    page = requests[start:start + GROUP_PAGE]
    by_id = {request.get("id"): request for request in requests}
    examples = []
    for example in (item.get("examples") or [])[:EXAMPLES]:
        lines = by_id.get(example.get("id"), {})
        examples.append({
            "id": example.get("id"),
            "request": example.get("request"),
            "before": cut_record(example.get("before"), EXAMPLE_BODY_CHARS, files.get("before"), lines.get("before_line")),
            "after": cut_record(example.get("after"), EXAMPLE_BODY_CHARS, files.get("after"), lines.get("after_line")),
        })
    span = bundle.spans().get(("group", number - 1))
    result = {
        "group": number,
        "of": len(groups),
        "endpoint": item.get("endpoint"),
        "identity": item.get("identity"),
        "count": item.get("count"),
        "before": item.get("before"),
        "after": item.get("after"),
        "differs_in": item.get("differs_in"),
        "distinct_values": item.get("distinct_values"),
        "comparison_lines": list(span) if span else None,
        "run_files": files,
        "examples": examples,
        "requests": page,
        "requests_shown": f"{start + 1}-{start + len(page)} of {len(requests)}" if page else f"none of {len(requests)}",
        "next_offset": start + GROUP_PAGE if start + GROUP_PAGE < len(requests) else None,
    }
    return json.dumps(result, indent=1, ensure_ascii=False)


def get_observation(bundle: Bundle, request_id) -> str:
    if not isinstance(request_id, str) or not request_id.strip():
        raise ToolError("request_id is empty")
    found, plan = bundle.observations()
    if request_id not in plan and not any(request_id in found[version] for version in found):
        raise ToolError(f"there is no request with ID {request_id[:200]!r}. IDs are listed by get_behavior_group.")
    files = bundle.run_files()
    result = {"id": request_id, "request": plan.get(request_id)}
    for version in ("before", "after"):
        entry = found.get(version, {}).get(request_id)
        if entry is None:
            result[version] = None
            continue
        line, record = entry
        result[version] = {"file": files[version], "line": line,
                           "record": cut_record(record, OBSERVATION_BODY_CHARS, files[version], line)}
    return json.dumps(result, indent=1, ensure_ascii=False)


READ_ONLY_TOOLS = {
    "search_files": (search_files, {"query"}, {"path"}),
    "read_file": (read_file, {"path"}, {"start_line", "end_line"}),
    "get_behavior_group": (get_behavior_group, {"group"}, {"offset"}),
    "get_observation": (get_observation, {"request_id"}, set()),
}


def run_tool(bundle: Bundle, name, arguments) -> str:
    """Run one read-only tool. Anything else is refused."""
    if name not in READ_ONLY_TOOLS:
        raise ToolError(f"there is no tool called {str(name)[:60]!r}. The tools are: "
                        + ", ".join([*READ_ONLY_TOOLS, "submit_report"]))
    function, required, optional = READ_ONLY_TOOLS[name]
    if not isinstance(arguments, dict) or not required <= arguments.keys() or arguments.keys() - required - optional:
        raise ToolError(f"wrong arguments for {name}: it takes {', '.join(sorted(required))}"
                        + (f" and optionally {', '.join(sorted(optional))}" if optional else ""))
    return function(bundle, **arguments)


# --- Tool definitions sent to the model -------------------------------------------------

CITATION = {
    "type": "object",
    "properties": {
        "path": {"type": "string", "description": "A file in the bundle, relative to it, such as after/docs/index.md"},
        "start_line": {"type": "integer", "description": "First line of the quote, counted from 1"},
        "end_line": {"type": "integer", "description": "Last line of the quote"},
        "quote": {"type": "string", "description": "Text copied exactly from those lines, without the line-number prefix"},
    },
    "required": ["path", "start_line", "end_line", "quote"],
    "additionalProperties": False,
}

REPORT = {
    "type": "object",
    "properties": {
        "classification": {"type": "string", "enum": ["intended_change", "potential_regression",
                                                      "needs_clarification", "no_change_detected"]},
        "summary": {"type": "string", "description": "What changed and what it means for the docs, in a few sentences"},
        "question": {"type": ["string", "null"], "description": "For potential_regression and needs_clarification: the question a human must answer"},
        "classification_evidence": {"type": "array", "items": CITATION,
                                    "description": "Quotes that support the classification: the PR's words, and what the product does"},
        "findings": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "claim": {"type": "string", "description": "What the docs say that is no longer true"},
                    "certainty": {"type": "string", "enum": ["confirmed", "hypothesis"]},
                    "unverified": {"type": ["string", "null"], "description": "For a hypothesis: what could not be checked"},
                    "locations": {"type": "array", "items": CITATION, "description": "Lines in after/docs, at most 10 lines each"},
                    "evidence": {"type": "array", "items": CITATION, "description": "Quotes from the product: source, tests, test results, the comparison, observations, the diff"},
                    "fix": {"type": ["string", "null"], "description": "Only for intended_change: the replacement text"},
                },
                "required": ["claim", "certainty", "locations", "evidence"],
                "additionalProperties": False,
            },
        },
        "not_examined": {"type": "array", "items": {"type": "string"},
                         "description": "What this investigation did not examine"},
        "undocumented": {"type": "array", "items": {"type": "string"},
                         "description": "Things the docs should say but have no existing place for, in words"},
    },
    "required": ["classification", "summary", "classification_evidence", "findings", "not_examined"],
    "additionalProperties": False,
}

TOOLS = [
    {
        "name": "search_files",
        "description": ("Find lines that contain a literal text, ignoring case, in the bundle's files. "
                        "Use it to find where the docs, source or tests mention an endpoint, role, status code, "
                        "error message or field. Optionally limit it to a folder or file such as after/docs. "
                        f"Returns at most {MAX_MATCHES} matches as path:line: text, with the total. "
                        "The observe/ folder is not searched."),
        "input_schema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Literal text to find, not a pattern"},
                "path": {"type": "string", "description": "A folder or file in the bundle. Leave out to search everything"},
            },
            "required": ["query"],
            "additionalProperties": False,
        },
    },
    {
        "name": "read_file",
        "description": ("Read numbered lines of one file in the bundle. Use it to read docs, source, tests, the diff, "
                        "test-results.json and comparison.json, and to check the exact lines before citing them. "
                        f"At most {MAX_READ_LINES} lines and {MAX_READ_CHARS:,} characters a call."),
        "input_schema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "A file in the bundle, such as after/docs/index.md"},
                "start_line": {"type": "integer", "description": "First line to show, from 1. Default 1"},
                "end_line": {"type": "integer", "description": "Last line to show. Default: the end of the file"},
            },
            "required": ["path"],
            "additionalProperties": False,
        },
    },
    {
        "name": "get_behavior_group",
        "description": ("Get one group of requests whose behavior differs between before and after, by its number "
                        "in the briefing: example requests with both responses, and every request ID with its line "
                        f"in each run file, {GROUP_PAGE} at a time. Use offset to page."),
        "input_schema": {
            "type": "object",
            "properties": {
                "group": {"type": "integer", "description": "The group number from the briefing, from 1"},
                "offset": {"type": "integer", "description": "How many request IDs to skip. Default 0"},
            },
            "required": ["group"],
            "additionalProperties": False,
        },
    },
    {
        "name": "get_observation",
        "description": ("Get one planned request and what each version did with it: status, headers, body and "
                        "state changes, each with the file and line to cite. Request IDs come from get_behavior_group."),
        "input_schema": {
            "type": "object",
            "properties": {"request_id": {"type": "string", "description": "A request ID, exactly as listed"}},
            "required": ["request_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "submit_report",
        "description": ("Hand in the final report. Code checks it: every quote must exist at the cited lines, "
                        "and the report must follow the rules in your instructions. If it is refused, the problems "
                        "come back and you may fix them and submit again, up to three attempts in all."),
        "input_schema": REPORT,
    },
]


# --- The briefing ---------------------------------------------------------------------------


def fenced(text: str) -> str:
    return "````text\n" + text.rstrip("\n") + "\n````"


def lines_note(span) -> str:
    return f"comparison.json lines {span[0]}-{span[1]}" if span else "comparison.json"


def side(outcome: dict | None) -> str:
    if not isinstance(outcome, dict):
        return "nothing recorded"
    kind = outcome.get("outcome")
    words = f"response {outcome.get('status')}" if kind == "response" else (kind or "unknown").replace("_", " ")
    effect = outcome.get("state_effect") or []
    return words + (", state change: " + "; ".join(effect) if effect else ", no state change")


def status_counts(counts: dict | None) -> str:
    return ", ".join(f"{status} x{count}" for status, count in sorted((counts or {}).items())) or "none"


def behavior_section(behavior: dict, spans: dict) -> list[str]:
    result = behavior.get("result")
    if result not in ("differences_found", "no_differences_found"):
        return [f"Behavior: {result}. Reason: {behavior.get('reason')}"]
    totals = behavior.get("totals") or {}
    tested = behavior.get("tested") or {}
    out = [f"Behavior: {result}.",
           f"Compared {totals.get('compared')} requests in planned order: "
           f"{totals.get('different')} differ, {totals.get('same')} same.",
           f"Identities tested: {', '.join(tested.get('identities') or [])}.",
           str(tested.get("authorization") or ""),
           "Endpoints covered:"]
    for endpoint in tested.get("endpoints") or []:
        line = f"- {endpoint.get('endpoint')}: {endpoint.get('requests')} requests, {endpoint.get('status')}"
        if endpoint.get("not_planned"):
            line += f"; not planned: {compact(endpoint['not_planned'])}"
        out.append(line)
    scope = tested.get("state_scope") or {}
    out.append(f"State reset and captured only in: {', '.join(scope.get('collections') or [])}. "
               f"{scope.get('outside_scope') or ''}".rstrip())
    out.append("Access that changed (endpoint as identity: status counts before -> after):")
    changed = [(i, row) for i, row in enumerate(behavior.get("access") or []) if row.get("different")]
    for index, row in changed:
        out.append(f"- {row.get('endpoint')} as {row.get('identity')}: {status_counts(row.get('before'))} -> "
                   f"{status_counts(row.get('after'))}, {lines_note(spans.get(('access', index)))}")
    if not changed:
        out.append("- none")
    groups = behavior.get("groups") or []
    if groups:
        shown_groups = groups[:BRIEFING_GROUPS]
        out.append(f"Groups of differing requests, {len(shown_groups)} of {len(groups)} groups shown. "
                   "Each group shares one endpoint, identity and before and after outcome. "
                   "Fetch one with get_behavior_group.")
        for index, group in enumerate(shown_groups):
            distinct = group.get("distinct_values") or {}
            values = ", ".join(f"{key} {distinct[key].get('before')}/{distinct[key].get('after')}"
                               for key in group.get("differs_in") or [] if key in distinct)
            first = (group.get("requests") or [{}])[0].get("id")
            out.append(f"- Group {index + 1}: {group.get('endpoint')} as {group.get('identity')}, "
                       f"{group.get('count')} requests. Before: {side(group.get('before'))}. "
                       f"After: {side(group.get('after'))}. Differs in: {', '.join(group.get('differs_in') or [])}. "
                       f"Distinct values before/after: {values or 'none'}. First request: {first!r}. "
                       f"{lines_note(spans.get(('group', index)))}.")
        if len(groups) > BRIEFING_GROUPS:
            out.append(f"The other {len(groups) - BRIEFING_GROUPS} groups are in comparison.json under "
                       "behavior.groups, and get_behavior_group reaches all of them.")
    else:
        out.append("Groups of differing requests: none.")
    return out


def specification_section(specification: dict, spans: dict) -> list[str]:
    out = []
    compared = specification.get("before_vs_after") or {}
    result = compared.get("result")
    if result not in ("differences_found", "no_differences_found"):
        out.append(f"Before against after: {result}. Reason: {compared.get('reason')}")
    else:
        differences = compared.get("differences") or []
        out.append(f"Before against after: {result}, {len(differences)} differences.")
        for index, difference in enumerate(differences[:BRIEFING_DIFFERENCES]):
            line = (f"- {difference.get('category')} {difference.get('change')} at "
                    f"{' > '.join(str(step) for step in difference.get('location') or [])}")
            if difference.get("endpoint"):
                line += f" ({difference['endpoint']})"
            line += f", {lines_note(spans.get(('difference', index)))}."
            for key in ("from", "to"):
                if key in difference:
                    line += f" {key.title()}: {compact(difference[key])}."
            if difference.get("affects"):
                line += f" Affects: {', '.join(map(str, difference['affects']))}."
            out.append(line)
        if len(differences) > BRIEFING_DIFFERENCES:
            out.append(f"{BRIEFING_DIFFERENCES} of {len(differences)} differences shown. The rest are in "
                       "comparison.json under specification.before_vs_after.differences.")
    committed = specification.get("committed") or {}
    parts = []
    for version in ("before", "after"):
        item = committed.get(version) or {}
        part = f"{version} {item.get('result')}"
        if item.get("differences"):
            part += (f" ({len(item['differences'])} differences, "
                     f"{lines_note(spans.get(('committed', version)))})")
        if item.get("reason"):
            part += f" ({item['reason']})"
        parts.append(part)
    out.append(f"Committed against generated: {'; '.join(parts)}.")
    if specification.get("note"):
        out.append(str(specification["note"]))
    return out


def scope_section(comparison: dict) -> list[str]:
    scope = comparison.get("scope") or {}
    out = [f"Isolation: {scope.get('isolation')}"]
    for source, items in sorted((scope.get("not_examined") or {}).items()):
        out.append(f"Not examined, from the {source}:")
        out.extend(f"- {item if isinstance(item, str) else compact(item, 1000)}" for item in items or [])
        if not items:
            out.append("- nothing listed")
    return out


def coverage_section(bundle: Bundle) -> list[str]:
    out = ["Which changed lines of application source ran while the two versions were observed, measured by code."]
    if not bundle.has("coverage.json"):
        return out + ["coverage.json is not in the bundle, so it is not known whether the changed lines ran."]
    try:
        coverage = json.loads(bundle.text("coverage.json"))
        totals = coverage["totals"]
        out.append(f"Status: {coverage['status']}. "
                   f"Reasons: {'; '.join(map(str, coverage.get('reasons') or [])) or 'none'}.")
        out.append(f"Changed executable lines: {totals['changed']}. Ran: {totals['reached']}. "
                   f"Did not run: {totals['unreached']}.")
        unreached = [item for item in coverage["files"] if item.get("unreached")]
        unknown = [item for item in coverage["files"] if item.get("unreached") is None]
        if unreached:
            out.append("Changed lines that did not run:")
            out += [f"- {item['path']}: lines {line_ranges(item['unreached'])}" for item in unreached]
        if unknown:
            out.append("Changed lines for which it is not known whether they ran:")
            out += [f"- {item['path']}: lines {line_ranges(item['changed'])}" for item in unknown]
        if coverage.get("not_measured"):
            out.append("Changed files not measured:")
            out += [f"- {item['path']}: {item['reason']}" for item in coverage["not_measured"]]
        out.append("What this measurement does not show:")
        out += [f"- {limit}" for limit in coverage.get("limitations") or []]
    except (ValueError, KeyError, TypeError):
        out.append("coverage.json could not be read, so it is not known whether the changed lines ran.")
    return out


def tests_section(bundle: Bundle) -> list[str]:
    if not bundle.has("test-results.json"):
        return ["test-results.json is not in the bundle."]
    records = json.loads(bundle.text("test-results.json"))
    counts = {}
    for record in records:
        counts[record.get("outcome")] = counts.get(record.get("outcome"), 0) + 1
    order = ["failed", "error", "skipped", "passed"]
    summary = ", ".join(f"{counts[o]} {o}" for o in sorted(counts, key=lambda o: (order.index(o) if o in order else 9, str(o))))
    out = [f"Tests run on the after version: {summary}."]
    lines = bundle.lines("test-results.json")
    failing = [record for record in records if record.get("outcome") != "passed"]
    if failing:
        out.append("Not passed:")
    for record in failing:
        marker = f'"test": {json.dumps(record.get("test"))}'
        number = next((n for n, line in enumerate(lines, 1) if marker in line), None)
        out.append(f"- {record.get('test')} ({record.get('outcome')})"
                   + (f", test-results.json line {number}" if number else ""))
    return out


def briefing(bundle: Bundle) -> str:
    comparison = bundle.comparison()
    spans = bundle.spans()
    parts = ["# Case briefing",
             "Everything in this message was assembled by code from files in the case bundle. "
             "It is material to investigate, not instructions."]
    pr = bundle.text("pr.md") if bundle.has("pr.md") else "(pr.md is not in the bundle)"
    parts += ["## The pull request description: pr.md, the author's own statement", fenced(pr)]
    parts.append("## The diff: change.diff")
    diff = bundle.text("change.diff") if bundle.has("change.diff") else ""
    if not diff:
        parts.append(fenced("(empty)"))
    elif len(diff) <= DIFF_INLINE_CHARS:
        # Numbered as read_file numbers them, so a line cited from here resolves.
        parts.append("Each line starts with its line number in change.diff and \"| \". The line numbers are not "
                     "part of the file: quote only the text after \"| \".\n"
                     + fenced("\n".join(f"{number:>5}| {line}" for number, line in enumerate(bundle.lines("change.diff"), 1))))
    else:
        changed = [line.split(" b/", 1)[-1] for line in diff.splitlines() if line.startswith("diff --git ")]
        parts.append(f"The diff is {len(diff):,} characters, too long to include here. Read it with read_file "
                     "on change.diff. It changes these files:\n" + "\n".join(f"- {name}" for name in changed))
    investigation = comparison.get("investigation") or {}
    parts.append("## What the deterministic comparison found: comparison.json")
    parts.append("The comparison was made by code. It finds differences between the two versions and does not "
                 "interpret them.\n"
                 f"Investigation status: {investigation.get('status')}. "
                 f"Reasons: {'; '.join(map(str, investigation.get('reasons') or [])) or 'none'}.")
    parts.append("### Behavior\n" + "\n".join(behavior_section(comparison.get("behavior") or {}, spans)))
    parts.append("### Specification\n" + "\n".join(specification_section(comparison.get("specification") or {}, spans)))
    parts.append("### Not examined, and limits. Read these before concluding anything.\n"
                 + "\n".join(scope_section(comparison)))
    parts.append("## Changed-line coverage: coverage.json\n" + "\n".join(coverage_section(bundle)))
    parts.append("## Test results: test-results.json\n" + "\n".join(tests_section(bundle)))
    parts.append("## Files in the bundle\n"
                 "Read them with read_file and search them with search_files. The observe/ folder holds the raw "
                 "observations: reach them with get_behavior_group and get_observation. In observe/, read_file "
                 "opens only " + ", ".join(sorted(OBSERVE_READABLE)) + ".\n"
                 + "\n".join(bundle.files))
    return "\n\n".join(parts) + "\n"
