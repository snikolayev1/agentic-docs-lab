"""Send planned requests to one version of the API, in memory, and record what happens.

Two modes:

  describe  records what a version is: its generated and committed OpenAPI
            documents, its own seed data and the shared dataset as it loads
            them. Sends no request.
  run       sends every planned request and writes one observation for each.
            With --lines, it also records which lines of the version's own
            source ran, from import to the last request, and writes them
            after the last request.

Started once for each version folder, normally by the supervisor. Every input
and the output are file paths given on the command line. No environment
variable is read. The settings come from our evals/observe.json (or
--settings), never from the version folder.

Isolation: none. Loading a version runs its code with the user's permissions.
This is only for our own synthetic versions of the API.

Exit codes: 0 finished; 2 an input was refused and no code from the version
folder ran; 3 the version could not be loaded and no request was sent; 4 the
runner stopped itself during the run. Any other code means the process died.
"""

import argparse
import hashlib
import importlib
import json
import os
import re
import sys
from contextlib import ExitStack
from pathlib import Path
from urllib.parse import unquote

# Imported before the version folder is put on the path, so a version cannot
# replace the test client or the planner with its own module of the same name.
from plan_requests import READ_ONLY_METHODS, read_json
from starlette.testclient import TestClient

# Importing a version must not write anything into its folder.
sys.dont_write_bytecode = True

SETTINGS_PATH = Path(__file__).resolve().parents[1] / "evals" / "observe.json"
FORMAT = 1
ISOLATION = "none"
SHUFFLE_SEED = "agentic-docs-lab order check 1"
MIN_SECRET_LENGTH = 8
ORDERS = ["planned", "reversed", "shuffled"]
SETTINGS_KEYS = [
    "source_dir", "app", "state_module", "state_collections", "committed_openapi",
    "allow_state_changing",
]
OUTSIDE_SCOPE = (
    "Only these collections are reset before each request and captured after it. "
    "Any other state the version keeps, such as other module variables, caches or files, "
    "is neither reset nor captured, so observations cannot show it."
)
EXIT_CODES = {"checking_inputs": 2, "loading_version": 3, "loading_dataset": 3, "running": 4}

# One segment that a placeholder may take: unreserved characters, sub-delims,
# ":" and "@", or a percent-encoded byte (RFC 3986 "pchar").
SEGMENT = re.compile(r"(?:[A-Za-z0-9\-._~!$&'()*+,;=:@]|%[0-9A-Fa-f]{2})+")
PLACEHOLDER = re.compile(r"\{[^{}/]+\}")
# A Python repr such as "<object object at 0x0000017E36F61660>".
ADDRESS = re.compile(r"(?<= at )0x[0-9A-Fa-f]+")


class Stop(Exception):
    """The run cannot go on. Becomes one `failed` record and an exit code."""

    def __init__(self, outcome: str, stage: str, reason: str):
        super().__init__(reason)
        self.outcome, self.stage, self.reason = outcome, stage, reason


def refuse(reason: str) -> Stop:
    return Stop("tool_error", "checking_inputs", reason)


def describe_error(error: BaseException) -> str:
    return f"{type(error).__name__}: {error}"


def canonical(value) -> str:
    """The same text for the same data, whatever order its keys were in."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def fingerprint(value) -> str:
    return hashlib.sha256(canonical(value).encode("utf-8")).hexdigest()


# Cleaning text before it is stored. The supervisor uses this class too.


class Cleaner:
    """Replaces secrets, known locations and memory addresses in text.

    A secret becomes "[credential: <identity>]", and the identity is added to
    the `redacted` set the caller passes in. A known location becomes its
    placeholder, such as "<version folder>", only where it is a whole path:
    C:/work/before is replaced in C:/work/before/src but not in
    C:/work/before-notes. A location that is not known is left as it is.
    """

    def __init__(self):
        self.secrets: list[tuple[str, str]] = []  # (secret, identity), longest first
        self.forms: dict[str, str] = {}  # a written form of a location -> its placeholder
        self.locations: list[tuple[re.Pattern, str]] = []  # longest form first

    def know_secrets(self, identities: dict) -> None:
        found = {
            (secret, name)
            for name, entry in identities.items() if isinstance(entry, dict)
            for secret in entry.get("secrets", []) if isinstance(secret, str) and secret
        }
        # Longest first, so a secret that contains another is replaced whole.
        self.secrets = sorted(found, key=lambda pair: (-len(pair[0]), pair))

    def know_location(self, placeholder: str, *paths: Path) -> None:
        for path in paths:
            if path.parent == path:
                continue  # A root such as C:\ or / would replace every path.
            for form in (str(path), path.as_posix()):
                self.forms[form] = placeholder
                # Windows writes the drive letter in either case: c:\ and C:\.
                if len(form) > 1 and form[1] == ":":
                    self.forms[form[0].swapcase() + form[1:]] = placeholder
        self.locations = [
            # Not followed by a character that would continue a file or folder name.
            (re.compile(re.escape(form) + r"(?![\w.-])"), self.forms[form])
            for form in sorted(self.forms, key=lambda form: (-len(form), form))
        ]

    @property
    def longest(self) -> int:
        """The length of the longest secret or location form."""
        return max([len(secret) for secret, _ in self.secrets] + [len(form) for form in self.forms] + [0])

    def clean_text(self, text: str, redacted: set) -> str:
        for secret, identity in self.secrets:
            if secret in text:
                text = text.replace(secret, f"[credential: {identity}]")
                redacted.add(identity)
        for pattern, placeholder in self.locations:
            text = pattern.sub(placeholder, text)
        return ADDRESS.sub("<address>", text)

    def clean(self, value, redacted: set):
        if isinstance(value, str):
            return self.clean_text(value, redacted)
        if isinstance(value, dict):
            return {self.clean(k, redacted): self.clean(v, redacted) for k, v in value.items()}
        if isinstance(value, list | tuple):
            return [self.clean(item, redacted) for item in value]
        return value


# Writing records. This is the only place output is produced, so redaction and
# the replacement of paths and addresses cannot be skipped.


class Writer:
    def __init__(self, path: Path):
        self.file = path.open("w", encoding="utf-8", newline="\n")
        self.cleaner = Cleaner()
        self.stage = "checking_inputs"  # for a fault in the runner itself

    def write(self, record: dict) -> dict:
        redacted: set = set()
        cleaned = self.cleaner.clean(record, redacted)
        if redacted:
            cleaned["redacted"] = sorted(redacted)
        self.file.write(canonical(cleaned) + "\n")
        self.file.flush()
        return cleaned

    def close(self) -> None:
        self.file.close()


# Checking the inputs. Nothing from the version folder has run yet.


def read_input(path: Path, what: str):
    try:
        return read_json(path)
    except (OSError, ValueError) as error:
        raise refuse(f"cannot read the {what} file: {type(error).__name__}") from None


def check_settings(settings) -> dict:
    if not isinstance(settings, dict):
        raise refuse("the settings file does not hold an object")
    for key in SETTINGS_KEYS:
        if key not in settings:
            raise refuse(f"the settings file has no '{key}'")
    return settings


def check_credentials(credentials) -> dict:
    identities = credentials.get("identities") if isinstance(credentials, dict) else None
    if not isinstance(identities, dict):
        raise refuse("the credentials file has no 'identities' object")
    for name, entry in identities.items():
        headers = entry.get("headers") if isinstance(entry, dict) else None
        secrets = entry.get("secrets") if isinstance(entry, dict) else None
        if not isinstance(headers, dict) or not isinstance(secrets, list):
            raise refuse(f"identity '{name}' needs 'headers' and 'secrets' in the credentials file")
        if not all(isinstance(secret, str) for secret in secrets):
            raise refuse(f"identity '{name}' has a secret that is not text")
        if any(len(secret) < MIN_SECRET_LENGTH for secret in secrets):
            raise refuse(f"identity '{name}' has a secret shorter than {MIN_SECRET_LENGTH} characters")
        for header, value in headers.items():
            # The value is never quoted: it may be a secret nobody declared.
            if not isinstance(value, str) or not any(secret in value for secret in secrets):
                raise refuse(f"identity '{name}': header '{header}' contains none of its secrets")
    return identities


def fully_decoded(segment: str) -> str:
    """Decode until nothing changes, so that %252e%252e is caught as well as %2e%2e."""
    for _ in range(10):
        decoded = unquote(segment)
        if decoded == segment:
            break
        segment = decoded
    return segment


def path_problem(path: str, template: str) -> str | None:
    """Why `path` does not fit `template`, or None if it does."""
    if not path.startswith("/") or path.startswith("//"):
        return "it must start with exactly one '/'"
    if any(character in path for character in "\\?#"):
        return "it contains '\\', '?' or '#'"
    if any(character.isspace() or ord(character) < 32 or ord(character) == 127 for character in path):
        return "it contains whitespace or a control character"
    segments, expected = path.split("/")[1:], template.split("/")[1:]
    if len(segments) != len(expected):
        return "it has a different number of segments"
    for segment, pattern in zip(segments, expected, strict=True):
        if not PLACEHOLDER.fullmatch(pattern):
            if segment != pattern:
                return f"'{segment}' is not '{pattern}'"
            continue
        if not SEGMENT.fullmatch(segment):
            return f"the value for {pattern} is empty or not a properly encoded segment"
        decoded = fully_decoded(segment)
        if decoded in (".", "..") or "/" in decoded or "\\" in decoded:
            return f"the value for {pattern} is a dot segment or contains a separator once decoded"
        if any(ord(character) < 32 or ord(character) == 127 for character in decoded):
            return f"the value for {pattern} contains a control character once decoded"
    return None


def all_strings(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for key, item in value.items():
            yield from all_strings(key)
            yield from all_strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from all_strings(item)


def check_plan(plan, identities: dict, allowed: list[str]) -> list[dict]:
    requests = plan.get("requests") if isinstance(plan, dict) else None
    if not isinstance(requests, list):
        raise refuse("the plan has no 'requests' list")
    for secret, name in ((s, n) for n, e in identities.items() for s in e["secrets"]):
        if any(secret in text for text in all_strings(plan)):
            raise refuse(f"the plan contains a secret of identity '{name}'")
    seen = set()
    for request in requests:
        if not isinstance(request, dict) or not all(
            isinstance(request.get(key), str) for key in ("id", "endpoint", "method", "path", "identity")
        ):
            raise refuse("a request in the plan lacks id, endpoint, method, path or identity")
        rid = request["id"]
        if rid in seen:
            raise refuse(f"request ID appears more than once: '{rid}'")
        seen.add(rid)
        query, body = request.get("query", []), request.get("body")
        if not isinstance(query, list) or not all(
            isinstance(pair, list) and len(pair) == 2 and all(isinstance(part, str) for part in pair)
            for pair in query
        ):
            raise refuse(f"request '{rid}': the query must be a list of name and value pairs")
        if body is not None and not isinstance(body, str):
            raise refuse(f"request '{rid}': the body must be text or null")
        if request["identity"] not in identities:
            raise refuse(f"identity '{request['identity']}' has no entry in the credentials file")
        method, _, template = request["endpoint"].partition(" ")
        if request["method"] != method:
            raise refuse(f"request '{rid}': its method is not the method of {request['endpoint']}")
        if method not in READ_ONLY_METHODS and request["endpoint"] not in allowed:
            raise refuse(f"request '{rid}': {request['endpoint']} changes state and is not on allow_state_changing")
        problem = path_problem(request["path"], template)
        if problem:
            raise refuse(f"request '{rid}': the path does not fit {request['endpoint']}: {problem}")
    return requests


# Which lines of the version's own source ran.


class LineRecorder:
    """Records each line of the version's source folder the first time it runs.

    Uses the standard library's sys.monitoring. Each place in the code reports
    once and is then switched off, so code that runs again costs nothing more.
    """

    def __init__(self, tree: Path, source: Path):
        self.tree = tree
        self.source = os.path.normcase(str(source.resolve())) + os.sep
        self.ran: dict[str, set[int]] = {}
        self.names: dict[str, str | None] = {}  # file name as Python gives it -> path in the version, or None

    def name_of(self, filename: str) -> str | None:
        if filename not in self.names:
            try:
                path = Path(filename).resolve()
            except (OSError, ValueError):
                path = None
            inside = path is not None and os.path.normcase(str(path)).startswith(self.source)
            self.names[filename] = path.relative_to(self.tree).as_posix() if inside else None
        return self.names[filename]

    def on_line(self, code, line: int):
        name = self.name_of(code.co_filename)
        if name is not None and line > 0:
            self.ran.setdefault(name, set()).add(line)
        return sys.monitoring.DISABLE

    def __enter__(self):
        monitoring = sys.monitoring
        monitoring.use_tool_id(monitoring.COVERAGE_ID, "run_requests")
        monitoring.register_callback(monitoring.COVERAGE_ID, monitoring.events.LINE, self.on_line)
        monitoring.set_events(monitoring.COVERAGE_ID, monitoring.events.LINE)
        return self

    def __exit__(self, *exc):
        monitoring = sys.monitoring
        monitoring.set_events(monitoring.COVERAGE_ID, 0)
        monitoring.register_callback(monitoring.COVERAGE_ID, monitoring.events.LINE, None)
        monitoring.free_tool_id(monitoring.COVERAGE_ID)
        return False

    def record(self, label: str, source_dir: str) -> dict:
        return {
            "type": "lines", "format": FORMAT, "label": label, "source_dir": source_dir,
            "files": {name: sorted(lines) for name, lines in sorted(self.ran.items())},
        }


def write_lines(path: Path, record: dict) -> None:
    try:
        path.write_text(json.dumps(record, sort_keys=True) + "\n", encoding="utf-8", newline="\n")
    except OSError as error:
        raise Stop("tool_error", "running", f"the lines file could not be written: {type(error).__name__}") from None


# Loading the version.


class Version:
    """One version of the API, loaded in this process."""

    def __init__(self, tree: Path, settings: dict, stack: ExitStack):
        source = tree / settings["source_dir"]
        sys.path.insert(0, str(source))
        module_name, _, attribute = settings["app"].partition(":")
        app_module = self.import_from(module_name, source, settings["source_dir"])
        self.state = self.import_from(settings["state_module"], source, settings["source_dir"])
        if not attribute or not hasattr(app_module, attribute):
            raise self.cannot_load(f"module '{module_name}' has no attribute '{attribute}'")
        self.app = getattr(app_module, attribute)
        self.names = list(settings["state_collections"])
        try:
            # Entering the client runs the app's startup, which may fill state.
            self.client = stack.enter_context(
                TestClient(self.app, raise_server_exceptions=True, follow_redirects=False)
            )
        except Exception as error:
            raise self.cannot_load(f"the app could not start: {describe_error(error)}") from None
        self.models = {name: self.model_of(name) for name in self.names}

    @staticmethod
    def cannot_load(reason: str) -> Stop:
        return Stop("could_not_start", "loading_version", reason)

    def import_from(self, name: str, source: Path, source_dir: str):
        try:
            module = importlib.import_module(name)
        except Exception as error:
            raise self.cannot_load(f"importing '{name}' failed: {describe_error(error)}") from None
        location = getattr(module, "__file__", None)
        if not location or not Path(location).resolve().is_relative_to(source.resolve()):
            raise self.cannot_load(
                f"module '{name}' was imported from outside the version folder's "
                f"'{source_dir}' directory"
            )
        return module

    def collection(self, name: str) -> dict:
        return getattr(self.state, name)

    def model_of(self, name: str):
        collection = getattr(self.state, name, None)
        if not isinstance(collection, dict):
            raise self.cannot_load(f"the state module has no collection '{name}'")
        if not collection:
            raise self.cannot_load(
                f"runner limitation: collection '{name}' is empty when the version loads, so the "
                "runner cannot tell what type its records are. This is not a fault in the application."
            )
        model = type(next(iter(collection.values())))
        if not hasattr(model, "model_validate") or not hasattr(model, "model_dump"):
            raise self.cannot_load(
                f"runner limitation: records in collection '{name}' are not Pydantic models"
            )
        return model

    def snapshot(self) -> dict:
        return {
            name: {str(key): record.model_dump(mode="json") for key, record in self.collection(name).items()}
            for name in self.names
        }

    def reset(self, dataset: dict) -> None:
        """Replace each configured collection with the dataset's records."""
        loaded = {}
        for name in self.names:
            if name not in dataset or not isinstance(dataset[name], list):
                raise ValueError(f"the dataset has no collection '{name}'")
            loaded[name] = {
                record["id"]: self.models[name].model_validate(record) for record in dataset[name]
            }
        for name, records in loaded.items():
            # In place, so code that holds a reference to the dict sees the reset.
            self.collection(name).clear()
            self.collection(name).update(records)

    def openapi(self, tree: Path, committed_path: str) -> dict:
        try:
            generated = json.loads(json.dumps(self.app.openapi()))
        except Exception as error:
            raise self.cannot_load(f"the OpenAPI document could not be generated: {describe_error(error)}") from None
        path = tree / committed_path
        if not path.exists():
            return {"generated": generated, "committed": None, "equal": False}
        try:
            committed = read_json(path)
        except (OSError, ValueError) as error:
            raise self.cannot_load(f"the committed OpenAPI document cannot be read: {type(error).__name__}") from None
        return {"generated": generated, "committed": committed, "equal": generated == committed}


def state_changes(start: dict, end: dict, names: list[str]) -> list[dict]:
    changes = []
    for name in names:
        for key in sorted(set(start[name]) | set(end[name])):
            old, new = start[name].get(key), end[name].get(key)
            if old == new:
                continue
            change = {"collection": name, "id": key}
            if old is None:
                change |= {"change": "added", "record": new}
            elif new is None:
                change |= {"change": "removed"}
            else:
                fields = sorted(set(old) | set(new))
                change |= {"change": "modified", "fields": {
                    field: {"from": old.get(field), "to": new.get(field)}
                    for field in fields if old.get(field) != new.get(field)
                }}
            changes.append(change)
    return changes


def is_json(content_type: str) -> bool:
    media_type = content_type.split(";")[0].strip().lower()
    return media_type == "application/json" or media_type.endswith("+json")


def send(client: TestClient, request: dict, identity: dict) -> dict:
    record = {"type": "observation", "id": request["id"]}
    headers = dict(identity["headers"])
    if request.get("body") is not None:
        headers["Content-Type"] = "application/json"
    # The client keeps cookies between requests. They would be hidden state.
    client.cookies.clear()
    try:
        response = client.request(
            request["method"], request["path"],
            params=[tuple(pair) for pair in request.get("query", [])] or None,
            headers=headers,
            content=None if request.get("body") is None else request["body"].encode("utf-8"),
        )
    except Exception as error:  # an unhandled error in the application
        return record | {
            "outcome": "application_exception",
            "exception": {"type": type(error).__name__, "message": str(error)},
        }
    # content-length changes with formatting alone, so it is left out.
    recorded = {name: value for name, value in response.headers.items() if name.lower() != "content-length"}
    record |= {"outcome": "response", "status": response.status_code, "headers": recorded}
    if is_json(response.headers.get("content-type", "")):
        try:
            return record | {"body": json.loads(response.content)}
        except ValueError:
            pass
    return record | {"body_text": response.text}


def ordered(requests: list[dict], order: str) -> list[dict]:
    if order == "reversed":
        return list(reversed(requests))
    if order == "shuffled":
        # Depends only on the IDs and a fixed seed: the same on any machine.
        return sorted(requests, key=lambda r: hashlib.sha256(f"{SHUFFLE_SEED}\n{r['id']}".encode()).hexdigest())
    return list(requests)


# The two modes.


def load(options, stack: ExitStack, writer: Writer):
    """Check every input, then load the version and the shared dataset."""
    settings = check_settings(read_input(options.settings, "settings"))
    credentials = read_input(options.credentials, "credentials")
    if isinstance(credentials, dict) and isinstance(credentials.get("identities"), dict):
        writer.cleaner.know_secrets(credentials["identities"])
    identities = check_credentials(credentials)
    tree = options.tree.resolve()
    if not tree.is_dir():
        raise refuse("the version folder does not exist")
    writer.cleaner.know_location("<version folder>", options.tree.absolute(), tree)
    requests = None
    if options.mode == "run":
        requests = check_plan(read_input(options.plan, "plan"), identities, settings["allow_state_changing"])
    dataset = read_input(options.dataset, "dataset")
    dataset_sha256 = hashlib.sha256(options.dataset.read_bytes()).hexdigest()

    writer.stage = "loading_version"
    recorder = None
    if getattr(options, "lines", None) is not None:
        # Started before the version is imported, so lines that run at import count.
        recorder = stack.enter_context(LineRecorder(tree, tree / settings["source_dir"]))
    version = Version(tree, settings, stack)
    own_seed = version.snapshot()

    writer.stage = "loading_dataset"
    try:
        if not isinstance(dataset, dict):
            raise ValueError("the dataset does not hold an object")
        version.reset(dataset)
    except Exception as error:
        raise Stop(
            "could_not_start", "loading_dataset",
            f"the dataset does not load into this version: {describe_error(error)}",
        ) from None
    return settings, identities, requests, dataset, dataset_sha256, tree, version, own_seed, recorder


def state_scope(settings: dict) -> dict:
    return {"collections": list(settings["state_collections"]), "outside_scope": OUTSIDE_SCOPE}


def describe(options, stack: ExitStack, writer: Writer) -> None:
    settings, _, _, _, dataset_sha256, tree, version, own_seed, _ = load(options, stack, writer)
    starting = version.snapshot()
    writer.write({
        "type": "description", "format": FORMAT, "label": options.label, "isolation": ISOLATION,
        "state_scope": state_scope(settings),
        "openapi": version.openapi(tree, settings["committed_openapi"]),
        "own_seed": {"state": own_seed, "sha256": fingerprint(own_seed)},
        "shared_dataset": {
            "dataset_sha256": dataset_sha256, "state": starting,
            "starting_state_sha256": fingerprint(starting),
        },
    })


def run(options, stack: ExitStack, writer: Writer) -> None:
    settings, identities, requests, dataset, dataset_sha256, _, version, _, recorder = load(options, stack, writer)
    starting = version.snapshot()
    starting_sha256 = fingerprint(starting)
    started = {
        "type": "run_started", "format": FORMAT, "label": options.label, "order": options.order,
        "requests": len(requests), "dataset_sha256": dataset_sha256,
        "starting_state_sha256": starting_sha256, "isolation": ISOLATION,
        "state_scope": state_scope(settings),
    }
    if options.order == "shuffled":
        started["shuffle_seed"] = SHUFFLE_SEED
    writer.stage = "running"
    writer.write(started)

    for request in ordered(requests, options.order):
        try:
            version.reset(dataset)
            same = fingerprint(version.snapshot()) == starting_sha256
        except Exception as error:
            raise Stop("tool_error", "running", f"the reset before '{request['id']}' failed: {describe_error(error)}") from None
        if not same:
            raise Stop(
                "tool_error", "running",
                f"after the reset before '{request['id']}', the state is not the starting state. "
                "The same data does not load the same way twice, so requests would not start from equal conditions.",
            )
        writer.write({"type": "request_started", "id": request["id"]})
        observation = send(version.client, request, identities[request["identity"]])
        try:
            observation["state_changes"] = state_changes(starting, version.snapshot(), version.names)
        except Exception as error:
            raise Stop("tool_error", "running", f"the state after '{request['id']}' could not be captured: {describe_error(error)}") from None
        writer.write(observation)
    if recorder is not None:
        # Written only when every request was sent, before the run is declared finished.
        write_lines(options.lines, recorder.record(options.label, settings["source_dir"]))
    writer.write({"type": "run_finished", "observations": len(requests)})


def main(arguments: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    modes = parser.add_subparsers(dest="mode", required=True)
    for mode in ("describe", "run"):
        sub = modes.add_parser(mode)
        sub.add_argument("--tree", type=Path, required=True, help="the version folder")
        sub.add_argument("--label", required=True, help="a name for the version, such as before or after")
        sub.add_argument("--dataset", type=Path, required=True, help="the shared dataset, a JSON file")
        sub.add_argument("--credentials", type=Path, required=True, help="the credentials file")
        sub.add_argument("--settings", type=Path, default=SETTINGS_PATH, help="defaults to our evals/observe.json")
        sub.add_argument("--output", type=Path, required=True, help="the file to write")
        if mode == "run":
            sub.add_argument("--plan", type=Path, required=True, help="the plan written by plan_requests.py")
            sub.add_argument("--order", choices=ORDERS, required=True)
            sub.add_argument("--lines", type=Path, help="also write which lines of the version's source ran")
    options = parser.parse_args(arguments)

    try:
        writer = Writer(options.output)
    except OSError as error:
        print(f"error: cannot write the output file: {type(error).__name__}", file=sys.stderr)
        return 2
    try:
        with ExitStack() as stack:
            (describe if options.mode == "describe" else run)(options, stack, writer)
    except Stop as stop:
        failed = writer.write({"type": "failed", "outcome": stop.outcome, "stage": stop.stage, "reason": stop.reason})
        print(json.dumps(failed, ensure_ascii=True))
        return EXIT_CODES[stop.stage]
    except Exception as error:  # anything not handled above
        stage = writer.stage
        outcome = "could_not_start" if stage.startswith("loading") else "tool_error"
        failed = writer.write({
            "type": "failed", "outcome": outcome, "stage": stage,
            "reason": f"unexpected error: {describe_error(error)}",
        })
        print(json.dumps(failed, ensure_ascii=True))
        return EXIT_CODES[stage]
    finally:
        writer.close()
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
