"""Tests for the request planner.

Most tests use a tiny OpenAPI document written for that test, so the input and
the expected result fit on one screen. The last section runs the planner
against the real Skerry document and dataset.

The sections follow the planner's four questions: what can we call, with which
values, as whom, and what could we not plan.
"""

import json
import os
import subprocess
import sys
from collections import Counter
from importlib import resources

import build_case
import plan_requests
import pytest
from plan_requests import PlanError, find_endpoints, plan
from skerry.auth import FAKE_TOKENS

ROOT = build_case.ROOT


def document(paths, schemas=None):
    """The smallest OpenAPI document that holds `paths`."""
    return {"openapi": "3.1.0", "paths": paths, "components": {"schemas": schemas or {}}}


def parameter(location, name, schema, required=False):
    return {"name": name, "in": location, "required": required, "schema": schema}


def query(name, schema, required=False):
    return parameter("query", name, schema, required)


def path_parameter(name):
    return parameter("path", name, {"type": "string"}, required=True)


def enum(*values):
    return {"type": "string", "enum": list(values)}


def get(*parameters):
    return {"get": {"parameters": list(parameters)}}


def json_body(schema, required=True, content_type="application/json"):
    return {"requestBody": {"required": required, "content": {content_type: {"schema": schema}}}}


def object_with(properties, required=()):
    return {"type": "object", "properties": properties, "required": list(required)}


def make_plan(before, after=None, identities=("admin",), known_values=None, **options):
    """Plan for two documents. `after` defaults to "the PR changed nothing"."""
    return plan(
        before, after or before,
        identities=identities, known_values=known_values or {}, **options,
    )


def ids(*args, **kwargs):
    return [request.id for request in make_plan(*args, **kwargs).requests]


# 1. What can we call?

READ = {"summary": "read"}


def test_an_endpoint_in_both_versions_is_found_once():
    spec = document({"/findings": {"get": READ}})
    assert find_endpoints(spec, spec) == ["GET /findings"]


def test_an_endpoint_removed_by_the_change_is_found():
    before = document({"/findings": {"get": READ, "patch": READ}})
    after = document({"/findings": {"get": READ}})
    assert find_endpoints(before, after) == ["GET /findings", "PATCH /findings"]


def test_an_endpoint_added_by_the_change_is_found():
    before = document({"/findings": {"get": READ}})
    after = document({"/findings": {"get": READ}, "/exports": {"get": READ}})
    assert find_endpoints(before, after) == ["GET /exports", "GET /findings"]


def test_keys_that_are_not_http_methods_are_not_endpoints():
    spec = document({"/findings": {"get": READ, "summary": "Findings", "parameters": []}})
    assert find_endpoints(spec, spec) == ["GET /findings"]


@pytest.mark.parametrize(
    ("in_before", "in_after", "expected"),
    [(True, True, ["before", "after"]), (True, False, ["before"]), (False, True, ["after"])],
    ids=["both", "removed", "added"],
)
def test_coverage_says_which_version_an_endpoint_came_from(in_before, in_after, expected):
    present = document({"/things": get()})
    absent = document({})
    result = make_plan(present if in_before else absent, present if in_after else absent)
    assert result.endpoints[0].found_in == expected


# 2. With which values?


def test_an_optional_parameter_is_tried_absent_and_with_each_value():
    spec = document({"/f": get(query("size", enum("s", "l")))})
    requests = ids(spec)
    assert "GET /f as admin" in requests
    assert "GET /f?size=s as admin" in requests
    assert "GET /f?size=l as admin" in requests


def test_a_required_parameter_is_never_left_out():
    spec = document({"/f": get(query("size", enum("s", "l"), required=True))})
    assert "GET /f as admin" not in ids(spec)


def test_a_parameter_that_became_required_is_still_tried_absent():
    before = document({"/f": get(query("size", enum("s")))})
    after = document({"/f": get(query("size", enum("s"), required=True))})
    assert "GET /f as admin" in ids(before, after)


def test_query_parameters_are_combined():
    spec = document({"/f": get(query("a", enum("1", "2")), query("b", enum("x", "y")))})
    valid = [r for r in ids(spec) if "not-an-allowed-value" not in r]
    assert sorted(valid) == sorted([
        "GET /f as admin",
        "GET /f?a=1 as admin",
        "GET /f?a=2 as admin",
        "GET /f?b=x as admin",
        "GET /f?b=y as admin",
        "GET /f?a=1&b=x as admin",
        "GET /f?a=1&b=y as admin",
        "GET /f?a=2&b=x as admin",
        "GET /f?a=2&b=y as admin",
    ])


def test_an_optional_enum_behind_a_reference_is_understood():
    # This is the shape FastAPI produces for `severity: Severity | None = None`.
    schema = {"anyOf": [{"$ref": "#/components/schemas/Severity"}, {"type": "null"}]}
    spec = document({"/f": get(query("severity", schema))}, {"Severity": enum("low", "high")})
    assert "GET /f?severity=high as admin" in ids(spec)


def test_enum_values_are_the_union_of_both_versions():
    # Both documents use the same reference name. Each must be resolved against
    # its own components, or one version's values replace the other's.
    paths = {"/f": get(query("status", {"$ref": "#/components/schemas/Status"}))}
    before = document(paths, {"Status": enum("open", "suppressed")})
    after = document(paths, {"Status": enum("open", "snoozed")})
    requests = ids(before, after)
    assert "GET /f?status=suppressed as admin" in requests  # removed by the change
    assert "GET /f?status=snoozed as admin" in requests  # added by the change


def test_a_parameter_added_by_the_change_is_tried():
    before = document({"/f": get()})
    after = document({"/f": get(query("size", enum("s")))})
    assert "GET /f?size=s as admin" in ids(before, after)


def test_a_parameter_removed_by_the_change_is_tried():
    before = document({"/f": get(query("size", enum("s")))})
    after = document({"/f": get()})
    assert "GET /f?size=s as admin" in ids(before, after)


def test_a_path_parameter_uses_the_known_ids_and_one_that_does_not_exist():
    spec = document({"/things/{thing_id}": get(path_parameter("thing_id"))})
    assert ids(spec, known_values={"thing_id": ["t-2", "t-1"]}) == [
        "GET /things/t-1 as admin",
        "GET /things/t-2 as admin",
        "GET /things/does-not-exist as admin",
    ]


def test_an_id_cannot_change_which_path_is_called():
    spec = document({"/things/{thing_id}": get(path_parameter("thing_id"))})
    requests = ids(spec, known_values={"thing_id": ["a/b?admin=true"]})
    assert "GET /things/a%2Fb%3Fadmin%3Dtrue as admin" in requests


def test_values_in_a_url_are_written_the_way_the_document_lists_them():
    # The document lists true and 2. Python would write the first one as True.
    spec = document({"/f": get(
        query("archived", {"type": "boolean", "enum": [True, False]}),
        query("page", {"type": "integer", "enum": [2]}),
    )})
    result = make_plan(spec)
    assert "GET /f?archived=true&page=2 as admin" in [request.id for request in result.requests]
    assert all(isinstance(value, str) for request in result.requests for _, value in request.query)


def test_a_parameter_declared_on_the_path_applies_to_its_methods():
    item = {"parameters": [path_parameter("thing_id")], "get": {}}
    spec = document({"/things/{thing_id}": item})
    assert "GET /things/t-1 as admin" in ids(spec, known_values={"thing_id": ["t-1"]})


def status_update():
    schema = object_with({"status": enum("open", "resolved")}, required=["status"])
    return document({"/f": {"patch": json_body(schema)}})


@pytest.mark.parametrize(
    "expected",
    [
        'PATCH /f as admin body={"status":"open"}',
        'PATCH /f as admin body={"status":"resolved"}',
        "PATCH /f as admin",
        "PATCH /f as admin body={",
        "PATCH /f as admin body={}",
        'PATCH /f as admin body={"status":"not-an-allowed-value"}',
        'PATCH /f as admin body={"status":"open","unexpected_field":"x"}',
    ],
    ids=["valid-open", "valid-resolved", "no-body", "malformed-json", "missing-field",
         "invalid-value", "extra-field"],
)
def test_request_bodies(expected):
    assert expected in ids(status_update(), allow_state_changing=["PATCH /f"])


def test_no_other_request_bodies_are_planned():
    assert len(ids(status_update(), allow_state_changing=["PATCH /f"])) == 7


def test_invalid_input_is_tried_once_and_not_for_every_id():
    spec = document({"/t/{thing_id}": get(path_parameter("thing_id"), query("size", enum("s")))})
    requests = ids(spec, known_values={"thing_id": ["t-1", "t-2", "t-3"]})
    assert [r for r in requests if "not-an-allowed-value" in r] == [
        "GET /t/t-1?size=not-an-allowed-value as admin"
    ]


# The number of requests is bounded.


def test_exceeding_the_cap_is_an_error_and_not_a_shorter_plan():
    spec = document({"/f": get(query("a", enum("1", "2")), query("b", enum("x", "y")))})
    with pytest.raises(PlanError, match="more than 5 requests"):
        make_plan(spec, max_requests=5)


def test_the_cap_is_checked_before_combinations_are_generated():
    # 30 parameters with 2 values each, or absent: about 200 trillion
    # combinations. This test only finishes if the planner counts first.
    parameters = [query(f"p{n}", enum("a", "b")) for n in range(30)]
    with pytest.raises(PlanError, match="more than 10000 requests"):
        make_plan(document({"/f": get(*parameters)}))


def test_the_cap_applies_to_the_whole_plan():
    spec = document({"/a": get(), "/b": get(), "/c": get()})
    with pytest.raises(PlanError, match="more than 2 requests"):
        make_plan(spec, max_requests=2)


# 3. As whom?


def test_each_request_is_planned_once_per_identity():
    spec = document({"/f": get()})
    assert ids(spec, identities=["Viewer", "SecurityAdmin"]) == [
        "GET /f as Viewer",
        "GET /f as SecurityAdmin",
    ]


@pytest.mark.parametrize("identity", ["anonymous", "invalid-token"])
def test_endpoints_are_tried_without_valid_credentials_even_if_they_look_public(identity):
    # This document declares no security at all. Whether an endpoint is
    # protected is something we want to observe, so we do not take its word.
    spec = document({"/health": get()})
    identities = plan_requests.load_config()["identities"]
    assert f"GET /health as {identity}" in ids(spec, identities=identities)


def test_no_identities_is_an_error():
    with pytest.raises(PlanError, match="no identities"):
        make_plan(document({"/f": get()}), identities=[])


# Nothing that can change or delete data is planned unless it is allowed by name.


@pytest.mark.parametrize("method", ["delete", "post", "put", "patch", "trace"])
def test_methods_that_are_not_read_only_are_not_planned_by_default(method):
    result = make_plan(document({"/things": {method: {}}}))
    assert result.requests == []
    assert result.endpoints[0].status == "not planned"
    assert "not listed in allow_state_changing" in result.endpoints[0].not_planned[0]


@pytest.mark.parametrize("method", ["get", "head", "options"])
def test_read_only_methods_are_planned_by_default(method):
    result = make_plan(document({"/things": {method: {}}}))
    assert [r.id for r in result.requests] == [f"{method.upper()} /things as admin"]


def test_allowing_one_endpoint_does_not_allow_another():
    spec = document({"/things": {"patch": {}, "delete": {}}})
    assert ids(spec, allow_state_changing=["PATCH /things"]) == ["PATCH /things as admin"]


def test_a_delete_endpoint_added_by_a_change_is_reported_and_not_planned():
    before = document({"/things": get()})
    after = document({"/things": {"get": {}, "delete": {}}})
    result = make_plan(before, after)
    delete = result.endpoints[0]
    assert (delete.endpoint, delete.found_in, delete.requests) == ("DELETE /things", ["after"], 0)


# 4. What could we not plan?

REQUIRED_STRING = object_with({"note": {"type": "string"}}, required=["note"])
SELF_REFERENCE = {"$ref": "#/components/schemas/Loop"}


@pytest.mark.parametrize(
    ("path", "item", "reason"),
    [
        ("/t/{thing_id}", get(path_parameter("thing_id")),
         "no values for path parameter 'thing_id'"),
        ("/t/{thing_id}", get(),
         "path parameter 'thing_id' is not declared"),
        ("/t/{thing-id}", get(),
         "path parameter 'thing-id' is not declared"),
        ("/t", get(query("q", {"type": "string"}, required=True)),
         "no values for query parameter 'q'"),
        ("/t", get(parameter("header", "X-Tenant", {}, required=True)),
         "required header parameter 'X-Tenant' is not supported"),
        ("/t", get(parameter("cookie", "session", {}, required=True)),
         "required cookie parameter 'session' is not supported"),
        ("/t", get({"$ref": "#/components/parameters/Page"}),
         "a parameter is defined by reference"),
        ("/t", get(query("q", {"$ref": "#/components/schemas/Missing"})),
         "cannot be resolved"),
        ("/t", get(query("q", SELF_REFERENCE)),
         "refers to itself"),
        ("/t", get(query("q", False)),
         "a schema is written as false"),
        ("/t", {"get": json_body({}, content_type="multipart/form-data")},
         "only application/json is supported"),
        ("/t", {"get": json_body({"type": "array"})},
         "not a JSON object with named fields"),
        ("/t", {"get": json_body(REQUIRED_STRING)},
         "no values for required body field 'note'"),
        ("/t", {"get": {"requestBody": {"$ref": "#/components/requestBodies/Thing"}}},
         "the request body is defined by reference"),
    ],
    ids=["path-without-ids", "undeclared-path-parameter", "undeclared-hyphenated-parameter",
         "required-query-without-values",
         "required-header", "required-cookie", "parameter-reference", "missing-schema",
         "circular-schema", "boolean-schema", "file-upload", "array-body", "required-field-without-values",
         "body-reference"],
)
def test_an_endpoint_we_cannot_call_properly_is_reported_with_a_reason(path, item, reason):
    result = make_plan(document({path: item}, {"Loop": SELF_REFERENCE}))
    assert result.requests == []
    [endpoint] = result.endpoints
    assert endpoint.status == "not planned"
    assert reason in " ".join(endpoint.not_planned)


@pytest.mark.parametrize(
    ("item", "reason"),
    [
        (get(query("limit", {"type": "integer"})),
         "query parameter 'limit' is always left out: no known values"),
        (get(parameter("header", "X-Trace", {})),
         "header parameter 'X-Trace' is always left out: not supported"),
        ({"get": json_body({}, required=False, content_type="text/plain")},
         "only application/json is supported"),
        ({"get": json_body(object_with({"note": {"type": "string"}}))},
         "body field 'note' is always left out: no known values"),
    ],
    ids=["optional-query", "optional-header", "optional-non-json-body", "optional-body-field"],
)
def test_an_endpoint_we_can_only_partly_call_is_planned_and_the_gap_is_reported(item, reason):
    result = make_plan(document({"/t": item}))
    [endpoint] = result.endpoints
    assert endpoint.requests > 0
    assert endpoint.status == "partly planned"
    assert reason in " ".join(endpoint.not_planned)


def test_one_unsupported_endpoint_does_not_stop_the_others():
    spec = document({"/ok": get(), "/broken": get({"$ref": "#/components/parameters/Page"})})
    assert ids(spec) == ["GET /ok as admin"]


# OpenAPI is larger than what the planner understands. An endpoint must not be
# reported as planned just because the planner found some values for it.

SIZES = enum("s", "l")


def size_parameter(schema, **extra):
    return get(query("size", schema) | extra)


def size_body(more_content=None, **extra):
    schema = object_with({"size": SIZES}, required=["size"]) | extra
    body = json_body(schema)
    body["requestBody"]["content"] |= more_content or {}
    return {"get": body}


@pytest.mark.parametrize(
    ("item", "reason"),
    [
        (size_parameter({"anyOf": [SIZES, {"type": "integer"}]}),
         "query parameter 'size' also accepts values that are not listed"),
        (size_parameter(SIZES | {"pattern": "^s"}),
         "query parameter 'size' uses 'pattern'"),
        (size_parameter({"$ref": "#/components/schemas/Size", "not": {"const": "l"}}),
         "query parameter 'size' uses 'not' next to '$ref', a combination the planner does not interpret"),
        (size_parameter(SIZES, style="pipeDelimited"),
         "query parameter 'size' uses 'style'"),
        (size_body(allOf=[{"required": ["reason"]}]),
         "request body uses 'allOf'"),
        (size_body(oneOf=[{"required": ["a"]}, {"required": ["b"]}]),
         "request body uses 'oneOf'"),
        (size_body(dependentRequired={"size": ["reason"]}),
         "request body uses 'dependentRequired'"),
        (size_body(additionalProperties={"type": "string"}),
         "request body accepts fields that are not named"),
        (size_body(more_content={"multipart/form-data": {}}),
         "request body can also be sent as multipart/form-data"),
        ({"get": json_body(object_with({"size": {"anyOf": [SIZES, {"type": "null"}]}}))},
         "body field 'size' may be null"),
        ({"get": json_body(object_with({"size": {"anyOf": [SIZES, {"type": "integer"}]}}))},
         "body field 'size' also accepts values that are not listed"),
        ({"get": {"callbacks": {"done": {}}}},
         "the endpoint uses 'callbacks'"),
        # The same idea as "may be null", written the OpenAPI 3.1 and 3.0 ways.
        ({"get": json_body(object_with({"size": {"type": ["string", "null"], "enum": ["s", None]}}))},
         "body field 'size' may be null"),
        ({"get": json_body(object_with({"size": SIZES | {"nullable": True}}))},
         "body field 'size' may be null"),
        ({"get": json_body({"anyOf": [object_with({"size": SIZES}), {"type": "null"}]})},
         "request body may be null"),
        # The planner does read `enum`. What it does not work out is how an
        # enum written next to anyOf narrows the options inside the anyOf.
        (size_parameter({"anyOf": [SIZES], "enum": ["s"]}),
         "query parameter 'size' uses 'enum' next to 'anyOf', a combination the planner does not interpret"),
        (size_parameter({"enum": ["s", {"width": 1}, ["a", "b"]]}),
         "query parameter 'size' lists values that are objects or arrays, which are not tried"),
    ],
    ids=["parameter-enum-or-integer", "parameter-pattern", "keyword-next-to-reference",
         "parameter-style", "body-allOf", "body-oneOf", "body-dependentRequired",
         "body-additional-properties", "body-second-content-type", "body-field-nullable",
         "body-field-enum-or-integer", "callbacks", "body-field-type-list",
         "body-field-nullable-keyword", "body-nullable", "constraint-next-to-anyOf",
         "enum-of-objects"],
)
def test_a_schema_pattern_we_do_not_fully_understand_is_reported(item, reason):
    result = make_plan(document({"/t": item}, {"Size": SIZES}))
    [endpoint] = result.endpoints
    assert endpoint.requests > 0
    assert endpoint.status == "partly planned"
    assert reason in " ".join(endpoint.not_planned)


def test_a_known_id_does_not_hide_a_constraint_we_do_not_understand():
    schema = {"type": "string", "format": "uuid"}
    spec = document({"/t": get(query("thing_id", schema))})
    result = make_plan(spec, known_values={"thing_id": ["t-1"]})
    assert result.endpoints[0].not_planned == [
        "query parameter 'thing_id' uses 'format', which the planner does not interpret"
    ]


def test_a_pattern_introduced_by_the_change_is_reported():
    before = document({"/t": size_parameter(SIZES)})
    after = document({"/t": size_parameter(SIZES | {"pattern": "^s"})})
    assert make_plan(before, after).endpoints[0].status == "partly planned"


def test_descriptions_and_vendor_extensions_are_not_gaps():
    schema = SIZES | {"title": "Size", "description": "How big", "default": "s", "x-owner": "platform"}
    result = make_plan(document({"/t": size_parameter(schema, description="How big")}))
    assert result.endpoints[0].status == "planned"


# The allowlist is general. "sparkle" is made up: no version of OpenAPI has it,
# so no code in the planner can have been written with it in mind.


def with_keyword(level, key):
    """A fully planned document, with `key` added at one of the levels the planner reads."""
    schema, field_schema = dict(SIZES), dict(SIZES)
    size = query("size", schema)
    body_schema = object_with({"size": field_schema}, required=["size"])
    endpoint = {"parameters": [size]} | json_body(body_schema)
    request_body = endpoint["requestBody"]
    path = {"get": endpoint}
    spec = document({"/t": path})
    targets = {
        "document": spec, "paths": spec["paths"], "path": path, "endpoint": endpoint,
        "parameter": size, "parameter schema": schema, "request body object": request_body,
        "media type": request_body["content"]["application/json"],
        "body": body_schema, "body field": field_schema,
    }
    if level is not None:
        targets[level][key] = True
    return spec


# Every object the planner passes through between the top of the document and
# a value it sends. A level that is missing from this list is not tested.
WHERE_A_KEYWORD_CAN_APPEAR = {
    "document": "the top level of the document uses 'sparkle'",
    "paths": "the paths object uses 'sparkle'",
    "path": "/t uses 'sparkle'",
    "endpoint": "the endpoint uses 'sparkle'",
    "parameter": "query parameter 'size' uses 'sparkle'",
    "parameter schema": "query parameter 'size' uses 'sparkle'",
    "request body object": "the endpoint's requestBody uses 'sparkle'",
    "media type": "the requestBody's application/json entry uses 'sparkle'",
    "body": "request body uses 'sparkle'",
    "body field": "body field 'size' uses 'sparkle'",
}


def test_the_document_used_below_is_fully_planned_without_the_keyword():
    result = make_plan(with_keyword(None, None))
    assert (result.endpoints[0].status, result.not_examined) == ("planned", [])


@pytest.mark.parametrize(("level", "message"), WHERE_A_KEYWORD_CAN_APPEAR.items())
def test_a_keyword_nobody_has_heard_of_is_reported_wherever_it_appears(level, message):
    result = make_plan(with_keyword(level, "sparkle"))
    reported = result.not_examined + result.endpoints[0].not_planned
    assert len(reported) == 1, reported
    assert f"{message}, which the planner does not interpret" in reported[0]


@pytest.mark.parametrize("level", WHERE_A_KEYWORD_CAN_APPEAR)
def test_an_extension_is_never_reported(level):
    result = make_plan(with_keyword(level, "x-sparkle"))
    assert (result.endpoints[0].status, result.not_examined) == ("planned", [])


# Under `paths`, every path starts with "/". OpenAPI also allows extensions
# there, and an extension can hold anything, including an object that looks
# exactly like a path.


@pytest.mark.parametrize(
    "value",
    [{"get": {}}, {"owner": "platform"}, "internal", ["a", "b"], True],
    ids=["object-that-looks-like-a-path", "object", "text", "list", "true"],
)
def test_an_extension_under_paths_changes_nothing(value):
    plain = document({"/t": get()})
    extended = document({"/t": get(), "x-note": value})
    assert make_plan(extended).to_dict() == make_plan(plain).to_dict()


def test_a_key_under_paths_that_is_not_a_path_is_reported_and_not_called():
    # Not valid OpenAPI. Guessing that it is a path would plan requests to a
    # URL that does not exist, and both versions would answer "not found".
    spec = document({"/t": get(), "sparkle": {"get": {}}})
    result = make_plan(spec)
    assert [row.endpoint for row in result.endpoints] == ["GET /t"]
    assert result.not_examined == [
        "the paths object uses 'sparkle', which the planner does not interpret"
        " (in before and after)"
    ]


def test_a_path_whose_name_contains_x_dash_is_still_an_endpoint():
    spec = document({"/x-ray": get()})
    assert ids(spec) == ["GET /x-ray as admin"]


# The top level of a document. This list is written out from the OpenAPI 3.1
# specification and not imported from the planner, and the next test checks it
# against the official schema.
OPENAPI_31_TOP_LEVEL = {
    "openapi", "info", "jsonSchemaDialect", "servers", "paths", "webhooks", "components",
    "security", "tags", "externalDocs",
}


def test_the_list_above_is_the_official_one():
    import openapi_spec_validator

    schema_file = resources.files(openapi_spec_validator) / "resources/schemas/v3.1/schema.json"
    official = json.loads(schema_file.read_text(encoding="utf-8"))
    assert official["$id"].startswith("https://spec.openapis.org/oas/3.1/schema/")
    assert set(official["properties"]) == OPENAPI_31_TOP_LEVEL


# `servers` is standard too, and is reported all the same: see the two tests
# after the next one.
ACCEPTED_AT_THE_TOP_LEVEL = OPENAPI_31_TOP_LEVEL - {"servers"}


@pytest.mark.parametrize("name", sorted(ACCEPTED_AT_THE_TOP_LEVEL))
def test_a_standard_top_level_property_is_not_reported(name):
    spec = document({"/t": get()})
    spec.setdefault(name, {})
    assert make_plan(spec).not_examined == []


def test_a_server_url_is_reported_because_it_is_not_applied():
    # A server URL such as /api/v2 goes in front of every path in the document.
    # The planner plans the paths as they are written, so the report says so.
    spec = document({"/t": get()}) | {"servers": [{"url": "/api/v2"}]}
    result = make_plan(spec)
    assert [request.path for request in result.requests] == ["/t"]
    assert result.not_examined == [
        "the top level of the document uses 'servers', which the planner does not interpret"
        " (in before and after)"
    ]


def test_a_server_added_by_the_change_says_so():
    before = document({"/t": get()})
    after = before | {"servers": [{"url": "/api/v2"}]}
    assert make_plan(before, after).not_examined == [
        "the top level of the document uses 'servers', which the planner does not interpret"
        " (in after)"
    ]


def test_a_swagger_2_document_is_not_mistaken_for_openapi_3():
    # In Swagger 2.0, basePath is put in front of every path, so every request
    # we planned from this document would go to the wrong URL.
    spec = {"swagger": "2.0", "basePath": "/api", "paths": {"/t": get()}}
    reported = " ".join(make_plan(spec).not_examined)
    assert "the top level of the document uses 'swagger'" in reported
    assert "the top level of the document uses 'basePath'" in reported


def test_the_summary_says_what_was_looked_for_when_nothing_was_found():
    text = plan_requests.summary(make_plan(document({"/t": get()})))
    assert (
        "Not examined: no declared servers, unknown top-level properties, "
        "non-path keys under paths," in text
    )


@pytest.mark.parametrize(
    ("spec", "message"),
    [
        (document({"/t": get()}) | {"sparkle": True},
         "the top level of the document uses 'sparkle', which the planner does not interpret"),
        (document({"/t": {"$ref": "#/components/pathItems/Thing"}}),
         "/t is defined by reference (#/components/pathItems/Thing), so its endpoints were not discovered"),
        (document({"/t": {"get": {}, "additionalOperations": {"PURGE": {}}}}),
         "/t uses 'additionalOperations', which the planner does not interpret"),
        (document({"/t": get()}) | {"webhooks": {"findingCreated": {"post": {}}}},
         "webhook 'findingCreated' is a request the API sends to someone else, and is not tested"),
        ({"openapi": "3.1.0", "webhooks": {"findingCreated": {"post": {}}}},
         "webhook 'findingCreated' is a request the API sends to someone else, and is not tested"),
    ],
    ids=["unknown-top-level-property", "path-reference", "unknown-operations", "webhook",
         "document-without-paths"],
)
def test_things_that_never_become_an_endpoint_are_reported(spec, message):
    assert make_plan(spec).not_examined == [f"{message} (in before and after)"]


def test_something_unexaminable_added_by_the_change_says_so():
    before = document({"/t": get()})
    after = before | {"webhooks": {"findingCreated": {"post": {}}}}
    [message] = make_plan(before, after).not_examined
    assert message.endswith("(in after)")


def test_what_was_not_examined_is_in_the_saved_plan_and_the_summary():
    result = make_plan(document({"/t": {"$ref": "#/components/pathItems/Thing"}}))
    assert result.to_dict()["not_examined"] == result.not_examined
    assert "Not examined:" in plan_requests.summary(result)
    assert "/t is defined by reference" in plan_requests.summary(result)


def test_the_summary_explains_what_planned_does_not_mean():
    text = plan_requests.summary(make_plan(document({"/t": get()})))
    assert "It does not mean every valid input will be tried." in text


def test_the_summary_says_authorization_coverage_is_limited_to_the_listed_identities():
    # Roles are not in an OpenAPI document, so the planner cannot discover one
    # that is missing from the configuration. The report has to say so.
    result = make_plan(document({"/t": get()}), identities=["Viewer", "SecurityAdmin"])
    text = plan_requests.summary(result)
    assert "Identities: Viewer, SecurityAdmin" in text
    assert "Authorization coverage is limited to these identities." in text


# Properties of the whole plan.


def test_the_plan_does_not_depend_on_the_order_things_appear_in():
    one = document({
        "/a": get(),
        "/b": get(query("size", enum("s", "l")), query("color", enum("red", "blue"))),
    })
    other = document({
        "/b": get(query("color", enum("blue", "red")), query("size", enum("l", "s"))),
        "/a": get(),
    })
    assert make_plan(one).to_dict() == make_plan(other).to_dict()


def test_request_ids_are_unique_when_a_body_exists_in_only_one_version():
    schema = object_with({"size": enum("s")})
    before = document({"/f": {"get": {}}})
    after = document({"/f": {"get": json_body(schema, required=False)}})
    requests = ids(before, after)
    assert len(requests) == len(set(requests))


# Against the real API.


@pytest.fixture(scope="module")
def skerry_plan():
    spec = json.loads((ROOT / "openapi" / "openapi.json").read_text(encoding="utf-8"))
    dataset = json.loads((ROOT / "src/skerry/data/seed.json").read_text(encoding="utf-8"))
    return plan_requests.plan_from_config(spec, spec, dataset, plan_requests.load_config())


def test_skerry_request_counts(skerry_plan):
    assert Counter(request.endpoint for request in skerry_plan.requests) == {
        "GET /health": 5,
        "GET /v1/assets": 5,
        "GET /v1/assets/{asset_id}": 11 * 5,  # 10 assets + 1 unknown
        # 4 severities or absent, 4 statuses or absent, 11 asset IDs or absent,
        # plus one invalid value for each of the two enums.
        "GET /v1/findings": (5 * 5 * 12 + 2) * 5,
        "GET /v1/findings/{finding_id}": 21 * 5,  # 20 findings + 1 unknown
        # 21 IDs x 4 statuses, plus 5 kinds of invalid body.
        "PATCH /v1/findings/{finding_id}": (21 * 4 + 5) * 5,
    }


def test_skerry_has_no_known_gaps(skerry_plan):
    assert {e.endpoint: e.status for e in skerry_plan.endpoints if e.status != "planned"} == {}
    assert skerry_plan.not_examined == []


def test_skerry_request_ids_are_unique(skerry_plan):
    request_ids = [request.id for request in skerry_plan.requests]
    assert len(request_ids) == len(set(request_ids))


def test_skerry_plan_contains_the_case_002_escalation(skerry_plan):
    request_ids = {request.id for request in skerry_plan.requests}
    assert 'PATCH /v1/findings/fnd-001 as SecurityReader body={"status":"suppressed"}' in request_ids


def test_only_the_reviewed_write_endpoint_is_allowed():
    # Widening this list is a decision. Changing it should mean changing a test.
    assert plan_requests.load_config()["allow_state_changing"] == ["PATCH /v1/findings/{finding_id}"]


def test_the_plan_contains_no_credentials(skerry_plan):
    text = json.dumps(skerry_plan.to_dict())
    for token in FAKE_TOKENS:
        assert token not in text


# The command line.


def run_cli(*arguments, hash_seed="0"):
    return subprocess.run(
        [sys.executable, "-B", str(ROOT / "scripts" / "plan_requests.py"), *map(str, arguments)],
        cwd=ROOT, capture_output=True, text=True,
        env=os.environ | {"PYTHONHASHSEED": hash_seed},
    )


SPEC = ROOT / "openapi" / "openapi.json"
DATASET = ROOT / "src" / "skerry" / "data" / "seed.json"


def test_two_separate_runs_write_byte_identical_plans(tmp_path):
    # Different hash seeds make Python iterate over sets in different orders,
    # which is a classic way for output to differ between runs.
    for seed in ("1", "2"):
        result = run_cli(SPEC, SPEC, DATASET, "--output", tmp_path / f"{seed}.json", hash_seed=seed)
        assert result.returncode == 0, result.stdout + result.stderr
    assert (tmp_path / "1.json").read_bytes() == (tmp_path / "2.json").read_bytes()


def test_the_summary_says_that_nothing_was_sent():
    result = run_cli(SPEC, SPEC, DATASET)
    assert result.returncode == 0
    assert "2125 requests planned. Nothing was sent." in result.stdout


def test_a_missing_file_is_a_readable_error(tmp_path):
    result = run_cli(tmp_path / "nope.json", SPEC, DATASET)
    assert result.returncode == 1
    assert result.stdout.startswith("error:")
    assert "Traceback" not in result.stderr


def test_planning_does_not_load_the_api_or_an_http_client():
    check = (
        "import json, sys; sys.path.insert(0, 'scripts'); import plan_requests as p; "
        "spec = json.load(open('openapi/openapi.json', encoding='utf-8')); "
        "data = json.load(open('src/skerry/data/seed.json', encoding='utf-8')); "
        "p.plan_from_config(spec, spec, data, p.load_config()); "
        "print(sorted({'skerry', 'fastapi', 'httpx', 'httpx2', 'requests'} & set(sys.modules)))"
    )
    result = subprocess.run(
        [sys.executable, "-B", "-c", check], cwd=ROOT, capture_output=True, text=True
    )
    assert result.stdout.strip() == "[]", result.stderr
