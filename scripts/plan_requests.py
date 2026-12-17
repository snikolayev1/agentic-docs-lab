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

UNKNOWN_ID = "does-not-exist"
INVALID_VALUE = "not-an-allowed-value"
MALFORMED_JSON = "{"

# Stands for "leave this parameter or field out of the request".
ABSENT = object()


class PlanError(Exception):
    """No plan can be made at all."""


class CannotPlan(Exception):
    """One endpoint cannot be planned. The message is the reason, for the report."""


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

    def to_dict(self) -> dict:
        return {
            "identities": self.identities,
            "coverage": [asdict(e) | {"status": e.status} for e in self.endpoints],
            "requests": [{"id": r.id} | asdict(r) for r in self.requests],
        }


# 1. What can we call?


def find_endpoints(before: dict, after: dict) -> list[str]:
    endpoints = set()

    # Both documents, or we would never call an endpoint that the change removed.
    for document in [before, after]:
        for path, methods in document["paths"].items():
            for method in methods:
                if method in HTTP_METHODS:
                    endpoints.add(method.upper() + " " + path)

    return sorted(endpoints)


# 2. With which values?


@dataclass
class Choice:
    """A parameter or body field, and the values we will try for it."""

    values: list
    enum: bool = False
    optional: bool = False

    def options(self) -> list:
        return [ABSENT, *self.values] if self.optional else self.values


def resolve(schema: dict, document: dict, visited: tuple = ()) -> list[dict]:
    """The concrete schemas behind `schema`, following $ref and anyOf."""
    if "$ref" in schema:
        reference = schema["$ref"]
        if reference in visited:
            raise CannotPlan(f"schema {reference} refers to itself")
        name = reference.removeprefix("#/components/schemas/")
        schemas = document.get("components", {}).get("schemas", {})
        if name not in schemas:
            raise CannotPlan(f"schema {reference} cannot be resolved")
        return resolve(schemas[name], document, (*visited, reference))
    if "anyOf" in schema:
        return [
            found for option in schema["anyOf"] for found in resolve(option, document, visited)
        ]
    return [schema]


def enum_values(schema: dict, document: dict) -> list:
    return [value for found in resolve(schema, document) for value in found.get("enum", [])]


def unique_sorted(values: list) -> list:
    """Each value once, in an order that does not depend on where it came from."""
    return sorted(dict.fromkeys(values), key=str)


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


class TooManyRequests(Exception):
    pass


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
        required = len(versions) == len(definitions) and all(
            parameter.get("required", False) for parameter, _ in versions
        )
        if location not in ("path", "query"):
            if required:
                raise CannotPlan(f"required {location} parameter '{name}' is not supported")
            gaps.append(f"{location} parameter '{name}' is always left out: not supported")
            continue

        enums = [v for p, d in versions for v in enum_values(p.get("schema", {}), d)]
        known = known_values.get(name, [])
        values = unique_sorted([*enums, *known])
        if known:
            values.append(UNKNOWN_ID)

        if not values:
            if location == "path" or required:
                raise CannotPlan(f"no values for {location} parameter '{name}'")
            gaps.append(f"{location} parameter '{name}' is always left out: no known values")
        elif location == "path":
            path_choices[name] = Choice(values)
        else:
            query_choices[name] = Choice(values, enum=bool(enums), optional=not required)

    return path_choices, query_choices


def body_choices(
    definitions: list[tuple[dict, dict, dict]], gaps: list[str]
) -> dict[str, Choice] | None:
    """The fields of the JSON body, from both versions. None if there is no body to send."""
    schemas = []
    for operation, _, document in definitions:
        body = operation.get("requestBody")
        if body is None:
            continue
        if "$ref" in body:
            raise CannotPlan(f"the request body is defined by reference ({body['$ref']})")

        content = body.get("content", {})
        problem = None
        if "application/json" not in content:
            problem = f"request body is {', '.join(sorted(content))}, and only application/json is supported"
        else:
            found = [
                schema
                for schema in resolve(content["application/json"].get("schema", {}), document)
                if schema.get("type") != "null"
            ]
            if len(found) != 1 or "properties" not in found[0]:
                problem = "request body is not a JSON object with named fields"

        if problem is None:
            schemas.append((found[0], document))
        elif body.get("required", False):
            raise CannotPlan(problem)
        else:
            gaps.append(f"optional body is always left out: {problem}")

    if not schemas:
        return None

    choices = {}
    for name in sorted({name for schema, _ in schemas for name in schema["properties"]}):
        values = unique_sorted([
            value
            for schema, document in schemas
            if name in schema["properties"]
            for value in enum_values(schema["properties"][name], document)
        ])
        required = all(name in schema.get("required", []) for schema, _ in schemas)
        if values:
            choices[name] = Choice(values, enum=True, optional=not required)
        elif required:
            raise CannotPlan(f"no values for required body field '{name}'")
        else:
            gaps.append(f"body field '{name}' is always left out: no known values")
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
            path_item = document["paths"].get(template, {})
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

    return Plan(list(identities), endpoints, requests)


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
    lines.append(f"Identities: {', '.join(result.identities)}")
    lines.append(f"{len(result.requests)} requests planned. Nothing was sent.")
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
