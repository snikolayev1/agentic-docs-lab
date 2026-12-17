"""Plan the requests that will be sent to two versions of an API.

    python scripts/plan_requests.py before-openapi.json after-openapi.json dataset.json
    python scripts/plan_requests.py before-openapi.json after-openapi.json dataset.json --output plan.json

This script only plans. It does not import the API, run it or send anything.
It answers four questions, in the four sections below:

    1. What can we call?      Every endpoint in either OpenAPI document.
    2. With which values?     Allowed values from the documents, IDs from the dataset,
                              and a few deliberately invalid inputs.
    3. As whom?               Every identity in evals/observe.json. A plan contains
                              identity names and never tokens.
    4. What could we not do?  Anything we cannot plan is reported with a reason.

OpenAPI is much larger than what this planner reads. It works from a short list
of keywords it understands and reports every other keyword it meets by name.
"planned" therefore means that nothing declared for an endpoint was beyond the
planner. It never means that every valid input will be tried.
"""

import argparse
import itertools
import json
import math
import re
import sys
from dataclasses import asdict, dataclass, field
from pathlib import Path
from urllib.parse import quote, urlencode

CONFIG_PATH = Path(__file__).resolve().parents[1] / "evals" / "observe.json"

HTTP_METHODS = {"get", "head", "options", "post", "put", "patch", "delete", "trace"}
READ_ONLY_METHODS = {"GET", "HEAD", "OPTIONS"}

# An allowlist of what the planner understands. Any other keyword it meets is
# reported by name, so a keyword it has never heard of becomes a visible gap in
# the coverage report and not a silent one. Keys that start with "x-" are
# extensions, which tools are free to ignore.
ANNOTATIONS = {
    "title", "summary", "description", "default", "example", "examples", "deprecated",
    "externalDocs",
}
VALUE_KEYWORDS = ANNOTATIONS | {"type", "enum", "nullable"}
OBJECT_KEYWORDS = VALUE_KEYWORDS | {"properties", "required", "additionalProperties"}
PARAMETER_KEYWORDS = ANNOTATIONS | {"name", "in", "required", "schema"}
ENDPOINT_KEYWORDS = ANNOTATIONS | {
    "operationId", "tags", "responses", "security", "parameters", "requestBody",
}
# The two objects between an endpoint and the schema of its JSON body.
REQUEST_BODY_KEYWORDS = ANNOTATIONS | {"required", "content"}
MEDIA_TYPE_KEYWORDS = ANNOTATIONS | {"schema"}
PATH_KEYWORDS = ANNOTATIONS | HTTP_METHODS | {"$ref", "parameters"}
# The top-level properties of an OpenAPI 3.1 document, except `servers`. Only
# `paths`, `webhooks` and the schemas in `components` are read. The others do
# not change which requests can be planned. `servers` is left off on purpose:
# a server URL can put a prefix in front of every path, and the planner plans
# the paths as they are written. A Swagger 2.0 `basePath` or an OpenAPI 3.2
# `$self` is not on this list either, so all three are reported.
DOCUMENT_KEYWORDS = {
    "openapi", "info", "jsonSchemaDialect", "paths", "webhooks", "components",
    "security", "tags", "externalDocs",
}

UNKNOWN_ID = "does-not-exist"
INVALID_VALUE = "not-an-allowed-value"
MALFORMED_JSON = "{"

# Stands for "leave this parameter or field out of the request".
ABSENT = object()


class PlanError(Exception):
    """No plan can be made at all."""


class CannotPlan(Exception):
    """One endpoint cannot be planned. The message is the reason, for the report."""


class TooManyRequests(Exception):
    pass


@dataclass(frozen=True)
class Request:
    endpoint: str  # as the document names it: GET /v1/assets/{asset_id}
    method: str
    path: str  # with IDs filled in: /v1/assets/ast-001
    query: tuple[tuple[str, str], ...]
    identity: str  # a name such as Viewer. The runner will look up the token
    body: str | None  # the exact text to send, so that it can be invalid JSON

    @property
    def id(self) -> str:
        url = self.path + ("?" + urlencode(self.query) if self.query else "")
        body = "" if self.body is None else f" body={self.body}"
        return f"{self.method} {url} as {self.identity}{body}"


@dataclass
class EndpointCoverage:
    endpoint: str
    found_in: list[str]  # "before", "after" or both
    requests: int = 0
    not_planned: list[str] = field(default_factory=list)  # reasons

    @property
    def status(self) -> str:
        if self.requests == 0:
            return "not planned"
        return "partly planned" if self.not_planned else "planned"


@dataclass
class Plan:
    identities: list[str]
    endpoints: list[EndpointCoverage]
    requests: list[Request]
    # Things in a document that never became an endpoint, so they have no row
    # in `endpoints` to carry a reason.
    not_examined: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "identities": self.identities,
            "coverage": [asdict(e) | {"status": e.status} for e in self.endpoints],
            "not_examined": self.not_examined,
            "requests": [{"id": r.id} | asdict(r) for r in self.requests],
        }


def uninterpreted(thing: dict, understood: set[str]) -> list[str]:
    """The keys of `thing` that the planner does not understand."""
    return sorted(key for key in thing if key not in understood and not key.startswith("x-"))


def not_interpreted(label: str, keys: list[str]) -> list[str]:
    return [f"{label} uses '{key}', which the planner does not interpret" for key in keys]


# 1. What can we call?


def paths_of(document: dict) -> dict:
    """The paths of a document. Every path starts with "/".

    OpenAPI allows extensions under `paths` too, and an extension can hold an
    object that looks exactly like a path. Any other key is reported by
    find_unexamined.
    """
    return {path: item for path, item in document.get("paths", {}).items() if path.startswith("/")}


def find_endpoints(before: dict, after: dict) -> list[str]:
    endpoints = set()

    # Both documents, or we would never call an endpoint that the change removed.
    for document in [before, after]:
        for path, methods in paths_of(document).items():
            for method in methods:
                if method in HTTP_METHODS:
                    endpoints.add(method.upper() + " " + path)

    return sorted(endpoints)


def find_unexamined(before: dict, after: dict) -> list[str]:
    """Things in either document that can never become an endpoint in the plan."""
    found: dict[str, list[str]] = {}
    for version, document in [("before", before), ("after", after)]:
        messages = not_interpreted(
            "the top level of the document", uninterpreted(document, DOCUMENT_KEYWORDS)
        )
        paths = paths_of(document)
        messages += not_interpreted(
            "the paths object", uninterpreted(document.get("paths", {}), set(paths))
        )
        for path, item in paths.items():
            if "$ref" in item:
                messages.append(
                    f"{path} is defined by reference ({item['$ref']}), "
                    "so its endpoints were not discovered"
                )
            messages += not_interpreted(path, uninterpreted(item, PATH_KEYWORDS))
        for name in document.get("webhooks", {}):
            messages.append(
                f"webhook '{name}' is a request the API sends to someone else, and is not tested"
            )
        for message in messages:
            found.setdefault(message, []).append(version)
    return [
        f"{message} (in {' and '.join(versions)})" for message, versions in sorted(found.items())
    ]


# 2. With which values?


@dataclass
class Choice:
    """A parameter or body field, and the values we will try for it."""

    values: list
    enum: bool = False
    optional: bool = False

    def options(self) -> list:
        return [ABSENT, *self.values] if self.optional else self.values


def leaves(
    schema, document: dict, understood: set[str], unknown: set[str], visited: tuple = ()
) -> list[dict]:
    """The concrete schemas behind `schema`, following $ref and anyOf.

    Everything met on the way that the planner does not understand is added to
    `unknown`, worded so that it can follow the name of a parameter or field:
    "uses 'pattern', which the planner does not interpret".
    """
    if schema is True:
        schema = {}  # In JSON Schema, `true` means "anything".
    if not isinstance(schema, dict):
        raise CannotPlan(
            f"a schema is written as {json.dumps(schema)}, which the planner does not interpret"
        )

    combiners = [keyword for keyword in ("$ref", "anyOf") if keyword in schema]
    if not combiners:
        unknown.update(
            f"uses '{key}', which the planner does not interpret"
            for key in uninterpreted(schema, understood)
        )
        return [schema]

    # Next to $ref or anyOf, only descriptive keywords are understood. Any
    # other keyword, even one the planner reads elsewhere such as `enum`, would
    # narrow the schema in a way the planner does not work out.
    next_to = " and ".join(f"'{keyword}'" for keyword in combiners)
    unknown.update(
        f"uses '{key}' next to {next_to}, a combination the planner does not interpret"
        for key in uninterpreted(schema, ANNOTATIONS | {"$ref", "anyOf"})
    )
    found = []
    if "$ref" in schema:
        reference = schema["$ref"]
        if reference in visited:
            raise CannotPlan(f"schema {reference} refers to itself")
        name = reference.removeprefix("#/components/schemas/")
        schemas = document.get("components", {}).get("schemas", {})
        if name not in schemas:
            raise CannotPlan(f"schema {reference} cannot be resolved")
        found += leaves(schemas[name], document, understood, unknown, (*visited, reference))
    for option in schema.get("anyOf", []):
        found += leaves(option, document, understood, unknown, visited)
    return found


def types_of(schema: dict) -> list:
    declared = schema.get("type")
    return declared if isinstance(declared, list) else [declared]


def accepts_null(schema: dict) -> bool:
    return (
        "null" in types_of(schema)
        or schema.get("nullable") is True
        or None in schema.get("enum", [])
    )


@dataclass
class Value:
    """What the documents say about the values of one parameter or body field."""

    listed: list = field(default_factory=list)  # from enum lists
    open: bool = False  # also accepts values that are in no list
    null: bool = False
    structured: bool = False  # an enum lists objects or arrays
    unknown: set = field(default_factory=set)  # what `leaves` did not understand

    def read(self, schema, document: dict) -> None:
        for leaf in leaves(schema, document, VALUE_KEYWORDS, self.unknown):
            for value in leaf.get("enum", []):
                if isinstance(value, (dict, list)):
                    self.structured = True
                elif value is not None:
                    self.listed.append(value)
            self.null = self.null or accepts_null(leaf)
            if "enum" not in leaf and types_of(leaf) != ["null"]:
                self.open = True

    def gaps(self, label: str, null_is_a_value: bool) -> list[str]:
        gaps = [f"{label} {problem}" for problem in sorted(self.unknown)]
        if self.structured:
            gaps.append(f"{label} lists values that are objects or arrays, which are not tried")
        if self.listed and self.open:
            gaps.append(
                f"{label} also accepts values that are not listed, and only the listed ones are tried"
            )
        if self.null and null_is_a_value:
            gaps.append(f"{label} may be null, which is not tried")
        return gaps


def unique_sorted(values: list) -> list:
    """Each value once, in an order that does not depend on where it came from."""
    return sorted(dict.fromkeys(values), key=str)


def url_text(value) -> str:
    """A value as it is written in a URL: true and 2, where Python would write True."""
    return value if isinstance(value, str) else json.dumps(value)


def combinations(choices: dict[str, Choice], limit: int) -> list[dict]:
    """Every way to pick one option per choice, after checking there are not too many."""
    if math.prod(len(choice.options()) for choice in choices.values()) > limit:
        raise TooManyRequests
    names = sorted(choices)
    picks = itertools.product(*(choices[name].options() for name in names))
    return [
        {name: value for name, value in zip(names, pick) if value is not ABSENT}
        for pick in picks
    ]


def parameter_choices(
    definitions: list[tuple[dict, dict, dict]],
    known_values: dict[str, list[str]],
    gaps: list[str],
) -> tuple[dict[str, Choice], dict[str, Choice]]:
    """The path parameters and query parameters of one endpoint, from both versions."""
    seen: dict[tuple[str, str], list[tuple[dict, dict]]] = {}
    for operation, path_item, document in definitions:
        declared = {}
        # A method's own parameters override those declared for the whole path.
        for parameter in [*path_item.get("parameters", []), *operation.get("parameters", [])]:
            if "$ref" in parameter:
                raise CannotPlan(f"a parameter is defined by reference ({parameter['$ref']})")
            declared[parameter["in"], parameter["name"]] = parameter
        for key, parameter in declared.items():
            seen.setdefault(key, []).append((parameter, document))

    path_choices, query_choices = {}, {}
    for (location, name), versions in sorted(seen.items()):
        label = f"{location} parameter '{name}'"
        required = len(versions) == len(definitions) and all(
            parameter.get("required", False) for parameter, _ in versions
        )
        if location not in ("path", "query"):
            if required:
                raise CannotPlan(f"required {label} is not supported")
            gaps.append(f"{label} is always left out: not supported")
            continue

        value = Value()
        for parameter, document in versions:
            gaps += not_interpreted(label, uninterpreted(parameter, PARAMETER_KEYWORDS))
            value.read(parameter.get("schema", {}), document)
        # For a parameter, null means "left out", and leaving it out is tried.
        gaps += value.gaps(label, null_is_a_value=False)

        known = known_values.get(name, [])
        values = unique_sorted([url_text(found) for found in [*value.listed, *known]])
        if known:
            values.append(UNKNOWN_ID)

        if not values:
            if location == "path" or required:
                raise CannotPlan(f"no values for {label}")
            gaps.append(f"{label} is always left out: no known values")
        elif location == "path":
            path_choices[name] = Choice(values)
        else:
            query_choices[name] = Choice(values, enum=bool(value.listed), optional=not required)

    return path_choices, query_choices


def body_choices(
    definitions: list[tuple[dict, dict, dict]], gaps: list[str]
) -> dict[str, Choice] | None:
    """The fields of the JSON body, from both versions. None if there is no body to send."""
    objects = []
    for operation, _, document in definitions:
        body = operation.get("requestBody")
        if body is None:
            continue
        if "$ref" in body:
            raise CannotPlan(f"the request body is defined by reference ({body['$ref']})")
        gaps += not_interpreted(
            "the endpoint's requestBody", uninterpreted(body, REQUEST_BODY_KEYWORDS)
        )

        content = body.get("content", {})
        problem, unknown, found = None, set(), []
        if "application/json" not in content:
            problem = f"request body is {', '.join(sorted(content))}, and only application/json is supported"
        else:
            media_type = content["application/json"]
            gaps += not_interpreted(
                "the requestBody's application/json entry",
                uninterpreted(media_type, MEDIA_TYPE_KEYWORDS),
            )
            schema = media_type.get("schema", {})
            found = leaves(schema, document, OBJECT_KEYWORDS, unknown)
            objects_found = [leaf for leaf in found if types_of(leaf) != ["null"]]
            if len(objects_found) != 1 or "properties" not in objects_found[0]:
                problem = "request body is not a JSON object with named fields"

        if problem is None:
            objects.append((objects_found[0], document))
            for other in sorted(set(content) - {"application/json"}):
                gaps.append(f"request body can also be sent as {other}, which is not tried")
            gaps += [f"request body {problem}" for problem in sorted(unknown)]
            if isinstance(objects_found[0].get("additionalProperties"), dict):
                gaps.append(
                    "request body accepts fields that are not named in the document, "
                    "and only one such field is tried"
                )
            if any(accepts_null(leaf) for leaf in found):
                gaps.append("request body may be null, which is not tried")
        elif body.get("required", False):
            raise CannotPlan(problem)
        else:
            gaps.append(f"optional body is always left out: {problem}")

    if not objects:
        return None

    choices = {}
    for name in sorted({name for schema, _ in objects for name in schema["properties"]}):
        label = f"body field '{name}'"
        value = Value()
        for schema, document in objects:
            if name in schema["properties"]:
                value.read(schema["properties"][name], document)
        gaps += value.gaps(label, null_is_a_value=True)

        values = unique_sorted(value.listed)
        required = all(name in schema.get("required", []) for schema, _ in objects)
        if values:
            choices[name] = Choice(values, enum=True, optional=not required)
        elif required:
            raise CannotPlan(f"no values for required {label}")
        else:
            gaps.append(f"{label} is always left out: no known values")
    return choices


def to_json(body: dict) -> str:
    return json.dumps(body, separators=(",", ":"))


def bodies(fields: dict[str, Choice] | None, limit: int) -> tuple[list, list]:
    """The valid and the invalid bodies to try. None means "send no body"."""
    if fields is None:
        return [None], []

    valid = [to_json(body) for body in combinations(fields, limit)]
    complete = {name: choice.values[0] for name, choice in fields.items()}
    invalid = [None, MALFORMED_JSON, "{}"]
    invalid += [to_json(complete | {name: INVALID_VALUE}) for name in fields]
    invalid += [to_json(complete | {"unexpected_field": "x"})]
    # If every field is optional, "{}" is already one of the valid bodies.
    return valid, [body for body in invalid if body not in valid]


def requests_without_identity(
    endpoint: str,
    definitions: list[tuple[dict, dict, dict]],
    known_values: dict[str, list[str]],
    gaps: list[str],
    limit: int,
) -> list[tuple[str, dict, str | None]]:
    """Every (path, query, body) to try for one endpoint."""
    template = endpoint.split(" ", 1)[1]
    for operation, _, _ in definitions:
        gaps += not_interpreted("the endpoint", uninterpreted(operation, ENDPOINT_KEYWORDS))

    path_choices, query_choices = parameter_choices(definitions, known_values, gaps)
    for name in re.findall(r"{([^}]+)}", template):
        if name not in path_choices:
            raise CannotPlan(f"path parameter '{name}' is not declared")

    valid_bodies, invalid_bodies = bodies(body_choices(definitions, gaps), limit)
    paths = [
        template.format(**{name: quote(str(value), safe="") for name, value in ids.items()})
        for ids in combinations(path_choices, limit)
    ]
    queries = combinations(query_choices, limit)

    if len(paths) * len(queries) * len(valid_bodies) > limit:
        raise TooManyRequests
    cases = list(itertools.product(paths, queries, valid_bodies))

    # Invalid input is tried one mistake at a time, against one path. If a
    # request had two things wrong with it, we would not know which of them
    # the API reacted to.
    required_query = {n: c.values[0] for n, c in query_choices.items() if not c.optional}
    for name, choice in query_choices.items():
        if choice.enum:
            cases.append((paths[0], required_query | {name: INVALID_VALUE}, valid_bodies[0]))
    cases += [(paths[0], required_query, body) for body in invalid_bodies]
    return cases


# 3. As whom?  and  4. What could we not do?


def plan(
    before: dict,
    after: dict,
    *,
    identities: list[str] | tuple[str, ...],
    known_values: dict[str, list[str]],
    allow_state_changing: list[str] | tuple[str, ...] = (),
    max_requests: int = 10_000,
) -> Plan:
    if not identities:
        raise PlanError("there are no identities to send requests as")

    endpoints: list[EndpointCoverage] = []
    requests: list[Request] = []
    too_many = PlanError(
        f"the plan would have more than {max_requests} requests. "
        "No plan was made, because a plan cut short would look complete."
    )

    for endpoint in find_endpoints(before, after):
        method, template = endpoint.split(" ", 1)
        definitions, found_in = [], []
        for version, document in [("before", before), ("after", after)]:
            path_item = paths_of(document).get(template, {})
            if method.lower() in path_item:
                definitions.append((path_item[method.lower()], path_item, document))
                found_in.append(version)

        coverage = EndpointCoverage(endpoint, found_in)
        endpoints.append(coverage)

        if method not in READ_ONLY_METHODS and endpoint not in allow_state_changing:
            coverage.not_planned.append(
                f"{method} can change or delete data, and this endpoint is not listed "
                "in allow_state_changing"
            )
            continue

        gaps: list[str] = []
        try:
            cases = requests_without_identity(endpoint, definitions, known_values, gaps, max_requests)
        except CannotPlan as reason:
            coverage.not_planned.append(str(reason))
            continue
        except TooManyRequests:
            raise too_many from None
        coverage.not_planned = list(dict.fromkeys(gaps))

        if len(requests) + len(cases) * len(identities) > max_requests:
            raise too_many
        for path, query, body in cases:
            for identity in identities:
                requests.append(
                    Request(endpoint, method, path, tuple(query.items()), identity, body)
                )
        coverage.requests = len(cases) * len(identities)

    return Plan(list(identities), endpoints, requests, find_unexamined(before, after))


# Reading files and printing the result.


def load_config() -> dict:
    return json.loads(CONFIG_PATH.read_text(encoding="utf-8"))


def plan_from_config(before: dict, after: dict, dataset: dict, config: dict) -> Plan:
    known_values = {
        parameter: [record["id"] for record in dataset[collection]]
        for parameter, collection in config["id_sources"].items()
    }
    return plan(
        before, after,
        identities=config["identities"],
        known_values=known_values,
        allow_state_changing=config["allow_state_changing"],
        max_requests=config["max_requests"],
    )


def summary(result: Plan) -> str:
    lines = ["requests  status          endpoint"]
    for coverage in result.endpoints:
        only = "" if len(coverage.found_in) == 2 else f"  (only in {coverage.found_in[0]})"
        lines.append(f"{coverage.requests:8}  {coverage.status:14}  {coverage.endpoint}{only}")
        lines += [f"{'':28}- {reason}" for reason in coverage.not_planned]
    lines.append("")
    if result.not_examined:
        lines.append("Not examined:")
        lines += [f"  - {message}" for message in result.not_examined]
    else:
        lines.append(
            "Not examined: no declared servers, unknown top-level properties, "
            "non-path keys under paths, referenced paths, unknown path keys "
            "or webhooks were found."
        )
    lines.append("")
    lines.append(f"Identities: {', '.join(result.identities)}")
    lines.append(
        "Authorization coverage is limited to these identities. "
        "A role that is not listed here is not tested."
    )
    lines.append(f"{len(result.requests)} requests planned. Nothing was sent.")
    lines.append(
        '"planned" means the planner understood everything declared for that endpoint. '
        "It does not mean every valid input will be tried."
    )
    return "\n".join(lines)


def read_json(path: Path):
    # utf-8-sig also accepts the byte order mark that Windows PowerShell adds.
    return json.loads(path.read_text(encoding="utf-8-sig"))


def main(arguments: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("before", type=Path, help="OpenAPI document before the change")
    parser.add_argument("after", type=Path, help="OpenAPI document after the change")
    parser.add_argument("dataset", type=Path, help="dataset to take resource IDs from")
    parser.add_argument("--output", type=Path, help="write the full plan to this JSON file")
    options = parser.parse_args(arguments)

    try:
        result = plan_from_config(
            read_json(options.before), read_json(options.after), read_json(options.dataset),
            load_config(),
        )
        if options.output:
            options.output.write_text(
                json.dumps(result.to_dict(), indent=2) + "\n", encoding="utf-8", newline="\n"
            )
    except (OSError, json.JSONDecodeError, KeyError, PlanError) as error:
        print(f"error: {type(error).__name__}: {error}")
        return 1

    print(summary(result))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
