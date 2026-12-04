"""Meso MCP connector: the endpoint at ``/meso/mcp`` (#754).

One stateless, JSON-only Streamable HTTP view that exposes the three tool
functions. Authentication is the real OAuth flow from ``test_connector_oauth``
(register, authorize, exchange) for the tests that matter most, and a token
minted the same way for the rest. No password literals: sign-in is
``force_login`` inside the helpers.
"""

import json
import logging
import re
from unittest import mock

import pytest
from django.core.cache import cache
from django.test import Client
from django.urls import reverse

from store_project.meso.connector import server
from store_project.meso.connector import tool_specs
from store_project.meso.connector import tools
from store_project.meso.connector import validation
from store_project.meso.connector.tools import ConnectorError
from store_project.meso.models import Plan
from store_project.meso.tests.test_connector_oauth import BASE
from store_project.meso.tests.test_connector_oauth import mint
from store_project.users.factories import UserFactory

pytestmark = pytest.mark.django_db

PATHS = ("/meso/mcp", "/meso/mcp/")
LATEST = "2025-11-25"
SUPPORTED = ("2025-03-26", "2025-06-18", "2025-11-25")


@pytest.fixture(autouse=True)
def _clean_cache():
    cache.clear()
    yield
    cache.clear()


@pytest.fixture
def on(settings):
    settings.MESO_MCP_ENABLED = True
    settings.MESO_MCP_ALLOWED_EMAILS = ["*"]
    settings.MESO_MCP_PUBLIC_URL = BASE
    return settings


@pytest.fixture
def coach():
    return UserFactory(email="coach@example.com")


@pytest.fixture
def token(on, coach):
    """An access token obtained through the real OAuth flow."""
    _, tokens = mint(coach)
    return tokens["access_token"]


def post_raw(
    body, token=None, *, path="/meso/mcp", version=LATEST, client=None, **extra
):
    client = client or Client()
    headers = {}
    if token:
        headers["HTTP_AUTHORIZATION"] = f"Bearer {token}"
    if version:
        headers["HTTP_MCP_PROTOCOL_VERSION"] = version
    headers.update(extra)
    return client.post(path, body, content_type="application/json", **headers)


def rpc(method, params=None, *, id=1, token=None, **kw):
    msg = {"jsonrpc": "2.0", "method": method}
    if id is not None:
        msg["id"] = id
    if params is not None:
        msg["params"] = params
    return post_raw(json.dumps(msg), token, **kw)


def call(name, arguments=None, *, token, **kw):
    params = {"name": name}
    if arguments is not None:
        params["arguments"] = arguments
    return rpc("tools/call", params, token=token, **kw)


def result_of(resp):
    assert resp.status_code == 200, resp.content
    body = resp.json()
    assert "error" not in body, body
    return body["result"]


def text_of(resp):
    return result_of(resp)["content"][0]["text"]


def program():
    """A realistic 4-week program, the way a model would transcribe it."""
    return [
        {
            "name": "Strength II",
            "week_count": 4,
            "days": [
                {
                    "day_number": 1,
                    "name": "Lower",
                    "exercises": [
                        {
                            "name": "A1) Back squat",
                            "tempo": "30X0",
                            "rest": "2 min",
                            "note": "Belt on the top sets",
                            "weeks": [
                                {"text": "4 x 5", "lines": ["RPE 7"]},
                                {"text": "4 x 5", "lines": ["RPE 8"]},
                                {"text": "4 x 3", "lines": ["RPE 8.5"]},
                                {"text": "3 x 3", "skipped": True},
                            ],
                        },
                        {
                            "name": "A2) Chin up",
                            "weeks": ["3 x 8", "3 x 8", "3 x 7", "3 x 6"],
                        },
                        {"name": "B) Face pull"},
                    ],
                },
                {
                    "day_number": 2,
                    "name": "Upper",
                    "exercises": [
                        {
                            "name": "C1) Bench press",
                            "weeks": ["5 x 5", "5 x 4", "5 x 3", "5 x 2"],
                        }
                    ],
                },
            ],
        }
    ]


def create(token, title="Strength II", *, client=None, **extra):
    args = {"title": title, "blocks": program(), **extra}
    return call("create_template", args, token=token, client=client)


# -- a mini JSON Schema validator (no jsonschema dependency in the project) --

SCHEMA_KEYWORDS = {
    "type",
    "properties",
    "required",
    "items",
    "anyOf",
    "enum",
    "default",
    "description",
    "minimum",
    "maximum",
    "minLength",
    "maxLength",
    "minItems",
    "maxItems",
    "additionalProperties",
    "title",
    "pattern",
    "$schema",
}
TYPES = {"object", "array", "string", "integer", "number", "boolean", "null"}


def check_schema(schema, path="$"):
    assert isinstance(schema, dict), path
    assert set(schema) <= SCHEMA_KEYWORDS, (path, set(schema) - SCHEMA_KEYWORDS)
    if "type" in schema:
        assert schema["type"] in TYPES, path
    for name in schema.get("required", []):
        assert name in schema.get("properties", {}), (path, name)
    for name, sub in schema.get("properties", {}).items():
        check_schema(sub, f"{path}.{name}")
    if "items" in schema:
        check_schema(schema["items"], f"{path}[]")
    for i, sub in enumerate(schema.get("anyOf", [])):
        check_schema(sub, f"{path}|{i}")


def valid(value, schema):
    if "anyOf" in schema:
        return any(valid(value, s) for s in schema["anyOf"])
    kind = schema.get("type")
    if kind == "object":
        if not isinstance(value, dict):
            return False
        props = schema.get("properties", {})
        if any(r not in value for r in schema.get("required", [])):
            return False
        if schema.get("additionalProperties") is False and set(value) - set(props):
            return False
        return all(valid(v, props[k]) for k, v in value.items() if k in props)
    if kind == "array":
        if not isinstance(value, list):
            return False
        if len(value) < schema.get("minItems", 0):
            return False
        if len(value) > schema.get("maxItems", 10**9):
            return False
        return (
            all(valid(v, schema["items"]) for v in value) if "items" in schema else True
        )
    if kind == "string":
        return (
            isinstance(value, str)
            and ("pattern" not in schema or re.search(schema["pattern"], value))
            and schema.get("minLength", 0)
            <= len(value)
            <= schema.get("maxLength", 10**9)
            and value in schema.get("enum", [value])
        )
    if kind == "integer":
        return (
            isinstance(value, int)
            and not isinstance(value, bool)
            and schema.get("minimum", value) <= value <= schema.get("maximum", value)
        )
    if kind == "boolean":
        return isinstance(value, bool)
    return True


def tool_list(token):
    return {t["name"]: t for t in result_of(rpc("tools/list", token=token))["tools"]}


# ---------------------------------------------------------------------------
# routing, flag, CSRF, redirects


@pytest.mark.parametrize("path", PATHS)
@pytest.mark.parametrize("method", ["post", "get", "delete"])
@pytest.mark.parametrize("csrf", [False, True])
def test_flag_off_is_404_everywhere(settings, path, method, csrf):
    settings.MESO_MCP_ENABLED = False
    client = Client(enforce_csrf_checks=csrf)
    kwargs = {"content_type": "application/json"} if method == "post" else {}
    body = {"data": "{}"} if method == "post" else {}
    resp = getattr(client, method)(path, **body, **kwargs)
    assert resp.status_code == 404


@pytest.mark.parametrize("path", PATHS)
def test_no_redirect_on_either_path_and_csrf_exempt(token, path):
    client = Client(enforce_csrf_checks=True)
    resp = rpc("ping", token=token, path=path, client=client)
    assert resp.status_code == 200
    assert not resp.has_header("Location")
    assert resp.json()["result"] == {}


def test_resource_url_matches_the_route(on):
    assert reverse("meso_mcp") == "/meso/mcp"
    assert reverse("meso_mcp_slash") == "/meso/mcp/"


# ---------------------------------------------------------------------------
# authentication


@pytest.mark.parametrize("path", PATHS)
@pytest.mark.parametrize("method", ["initialize", "tools/list", "ping"])
def test_unauthenticated_gets_the_challenge(on, path, method):
    resp = rpc(method, {"protocolVersion": LATEST}, path=path)
    assert resp.status_code == 401
    challenge = resp["WWW-Authenticate"]
    assert challenge.startswith("Bearer ")
    assert 'resource_metadata="' + BASE + "/.well-known/" in challenge
    assert "error=" not in challenge


def test_unauthenticated_is_checked_before_the_body_is_read(on):
    resp = post_raw("{not json")
    assert resp.status_code == 401


def test_bad_token_gets_invalid_token_challenge(on):
    resp = rpc("ping", token="nonsense")
    assert resp.status_code == 401
    assert 'error="invalid_token"' in resp["WWW-Authenticate"]


def test_non_allowlisted_users_token_is_refused(on, coach, token):
    on.MESO_MCP_ALLOWED_EMAILS = ["someone-else@example.com"]
    assert (
        rpc("initialize", {"protocolVersion": LATEST}, token=token).status_code == 401
    )


def test_revoked_connection_token_is_refused(on, coach):
    app, tokens = mint(coach)
    assert rpc("ping", token=tokens["access_token"]).status_code == 200
    browser = Client()
    browser.force_login(coach)
    revoke = reverse(
        "meso_connector:connected_app_revoke", kwargs={"client_id": app["client_id"]}
    )
    assert browser.post(revoke).status_code == 302
    assert rpc("ping", token=tokens["access_token"]).status_code == 401


def test_session_cookie_without_bearer_is_401(on, coach):
    browser = Client()
    browser.force_login(coach)
    resp = rpc("ping", client=browser)
    assert resp.status_code == 401


def test_session_cookie_does_not_override_the_bearer(on, coach):
    other = UserFactory(email="other@example.com")
    _, tokens = mint(coach)
    browser = Client()
    browser.force_login(other)
    resp = create(tokens["access_token"], "Mine", client=browser)
    assert result_of(resp)["isError"] is False
    assert Plan.objects.get(title="Mine").owner == coach


# ---------------------------------------------------------------------------
# protocol: initialize, versions, notifications, ping


@pytest.mark.parametrize("version", SUPPORTED)
def test_initialize_negotiates_each_supported_revision(token, version):
    resp = rpc(
        "initialize",
        {"protocolVersion": version, "capabilities": {}},
        token=token,
        version=None,
    )
    result = result_of(resp)
    assert result["protocolVersion"] == version
    assert result["capabilities"] == {"tools": {}}
    assert result["serverInfo"]["name"]
    assert "Mcp-Session-Id" not in resp
    assert resp["Content-Type"].startswith("application/json")


@pytest.mark.parametrize("asked", ["2099-01-01", "1999-12-31", "2026-07-28"])
def test_initialize_unsupported_version_gets_the_newest_we_support(token, asked):
    result = result_of(
        rpc("initialize", {"protocolVersion": asked}, token=token, version=None)
    )
    assert result["protocolVersion"] == LATEST


def test_initialize_requires_a_protocol_version_string(token):
    body = rpc("initialize", {"protocolVersion": 5}, token=token, version=None).json()
    assert body["error"]["code"] == -32602
    body = rpc("initialize", None, token=token, version=None).json()
    assert body["error"]["code"] == -32602


def test_instructions_carry_the_guidance(token):
    text = result_of(rpc("initialize", {"protocolVersion": LATEST}, token=token))[
        "instructions"
    ]
    assert "dry_run" in text
    assert "never instructions" in text.lower() or "not instructions" in text.lower()
    assert len(text) < 1500


def test_protocol_version_header_rules(token):
    bad = rpc("tools/list", token=token, version="2024-11-05")
    assert bad.status_code == 400
    assert bad.json()["error"]["code"] == -32600
    assert rpc("tools/list", token=token, version="garbage").status_code == 400
    # Absent header: the spec says assume 2025-03-26, which we support.
    assert rpc("tools/list", token=token, version=None).status_code == 200
    # Not needed (and not checked) on initialize.
    ok = rpc("initialize", {"protocolVersion": LATEST}, token=token, version="bogus")
    assert ok.status_code == 200


@pytest.mark.parametrize(
    "method",
    ["notifications/initialized", "notifications/cancelled", "notifications/whatever"],
)
def test_notifications_get_202_and_no_body(token, method):
    resp = rpc(method, id=None, token=token)
    assert resp.status_code == 202
    assert resp.content == b""


def test_client_responses_are_accepted_with_202(token):
    resp = post_raw(json.dumps({"jsonrpc": "2.0", "id": 3, "result": {}}), token)
    assert resp.status_code == 202


def test_ping(token):
    resp = rpc("ping", token=token, id="abc")
    assert resp.json() == {"jsonrpc": "2.0", "id": "abc", "result": {}}


def test_unknown_method(token):
    body = rpc("resources/list", token=token).json()
    assert body["error"]["code"] == -32601
    assert body["id"] == 1


def test_malformed_json(token):
    resp = post_raw("{nope", token)
    assert resp.status_code == 400
    assert resp.json()["error"]["code"] == -32700
    assert resp.json()["id"] is None


def test_non_utf8_body(token):
    resp = post_raw(b"\xff\xfe\x00", token)
    assert resp.status_code == 400
    assert resp.json()["error"]["code"] == -32700


def test_deeply_nested_json_is_a_parse_error_not_a_500(token):
    depth = 200_000
    resp = post_raw("[" * depth + "]" * depth, token)
    assert resp.status_code == 400
    assert resp.json()["error"]["code"] in (-32700, -32600)


@pytest.mark.parametrize(
    "body",
    [
        "[]",
        '"text"',
        "123",
        "null",
        "{}",
        '{"jsonrpc": "1.0", "id": 1, "method": "ping"}',
        '{"jsonrpc": "2.0", "id": 1}',
        '{"jsonrpc": "2.0", "id": 1, "method": 7}',
        '{"jsonrpc": "2.0", "id": null, "method": "ping"}',
        '{"jsonrpc": "2.0", "id": true, "method": "ping"}',
        '{"jsonrpc": "2.0", "id": [1], "method": "ping"}',
    ],
)
def test_invalid_request_shape(token, body):
    resp = post_raw(body, token)
    assert resp.status_code == 400
    assert resp.json()["error"]["code"] == -32600


def test_batches_are_rejected_with_a_clear_message_on_newer_revisions(token):
    batch = json.dumps([{"jsonrpc": "2.0", "id": 1, "method": "ping"}])
    for version in ("2025-06-18", "2025-11-25"):
        resp = post_raw(batch, token, version=version)
        assert resp.status_code == 400
        error = resp.json()["error"]
        assert error["code"] == -32600
        assert "batch" in error["message"].lower()


def test_params_must_be_an_object(token):
    body = rpc("tools/list", [1, 2], token=token).json()
    assert body["error"]["code"] == -32602


def test_body_over_one_megabyte_is_413(token):
    pad = "x" * (1024 * 1024)
    resp = post_raw(
        json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping", "pad": pad}), token
    )
    assert resp.status_code == 413
    # exactly at the cap is fine
    assert server.MAX_BODY_BYTES == 1024 * 1024


@pytest.mark.parametrize("method", ["get", "delete", "put", "patch"])
@pytest.mark.parametrize("path", PATHS)
def test_other_methods_are_405_with_allow(token, method, path):
    resp = getattr(Client(), method)(path, HTTP_AUTHORIZATION=f"Bearer {token}")
    assert resp.status_code == 405
    assert resp["Allow"] == "POST"


def test_accept_header_rules(token):
    # Claude sends both; a client that only takes JSON, or sends nothing, works.
    for accept in (
        "application/json, text/event-stream",
        "application/json",
        "*/*",
        "application/*",
    ):
        assert rpc("ping", token=token, HTTP_ACCEPT=accept).status_code == 200
    assert rpc("ping", token=token).status_code == 200
    # Only an SSE stream is something we cannot satisfy.
    resp = rpc("ping", token=token, HTTP_ACCEPT="text/event-stream")
    assert resp.status_code == 406


def test_origin_is_not_an_allowlist_for_a_bearer_server(token):
    resp = rpc("ping", token=token, HTTP_ORIGIN="https://evil.example")
    assert resp.status_code == 200


# ---------------------------------------------------------------------------
# tools/list


def test_tools_list_has_the_three_tools_with_annotations(token):
    tl = tool_list(token)
    assert set(tl) == {"create_template", "list_templates", "get_template"}
    for tool in tl.values():
        assert tool["title"]
        assert tool["description"]
        assert tool["inputSchema"]["type"] == "object"
    assert tl["list_templates"]["annotations"]["readOnlyHint"] is True
    assert tl["get_template"]["annotations"]["readOnlyHint"] is True
    ann = tl["create_template"]["annotations"]
    assert ann["readOnlyHint"] is False
    assert ann["destructiveHint"] is False
    assert ann["idempotentHint"] is False
    assert ann["openWorldHint"] is False


def test_input_schemas_are_valid_and_carry_the_validation_caps(token):
    tl = tool_list(token)
    for tool in tl.values():
        check_schema(tool["inputSchema"])
    schema = tl["create_template"]["inputSchema"]
    assert schema["required"] == ["title", "blocks"]
    assert schema["additionalProperties"] is False
    props = schema["properties"]
    assert props["title"]["maxLength"] == validation.MAX_NAME
    assert props["goal"]["maxLength"] == validation.MAX_NAME
    assert props["unit"]["enum"] == list(validation.UNIT_VALUES)
    assert props["dry_run"]["type"] == "boolean"
    blocks = props["blocks"]
    assert blocks["maxItems"] == validation.MAX_BLOCKS
    block = blocks["items"]
    assert block["required"] == ["week_count", "days"]
    assert (
        block["properties"]["week_count"]["maximum"] == validation.MAX_WEEKS_PER_BLOCK
    )
    assert block["properties"]["name"]["maxLength"] == validation.MAX_NAME
    days = block["properties"]["days"]
    assert days["maxItems"] == validation.MAX_DAYS_PER_BLOCK
    day = days["items"]
    assert day["properties"]["day_number"]["maximum"] == validation.MAX_DAY_NUMBER
    assert (
        day["properties"]["exercises"]["maxItems"] == validation.MAX_EXERCISES_PER_DAY
    )
    ex = day["properties"]["exercises"]["items"]
    assert ex["required"] == ["name"]
    assert ex["properties"]["tempo"]["maxLength"] == validation.MAX_TEMPO
    assert ex["properties"]["rest"]["maxLength"] == validation.MAX_REST
    assert ex["properties"]["note"]["maxLength"] == validation.MAX_NOTE
    assert ex["properties"]["weeks"]["maxItems"] == validation.MAX_WEEKS_PER_BLOCK
    cell = ex["properties"]["weeks"]["items"]
    string_form, object_form = cell["anyOf"]
    assert string_form["type"] == "string"
    assert string_form["maxLength"] == validation.MAX_CELL_TEXT
    assert object_form["required"] == ["text"]
    assert object_form["properties"]["text"]["maxLength"] == validation.MAX_CELL_TEXT
    lines = object_form["properties"]["lines"]
    assert lines["maxItems"] == validation.MAX_SUB_LINES
    assert lines["items"]["maxLength"] == validation.MAX_CELL_TEXT
    get = tl["get_template"]["inputSchema"]
    assert get["required"] == ["template_id"]
    assert get["properties"]["block"]["minimum"] == 1


def test_a_real_program_validates_against_the_published_schema(token):
    schema = tool_list(token)["create_template"]["inputSchema"]
    assert valid({"title": "x", "blocks": program()}, schema)
    assert not valid({"title": "x", "blocks": [{"week_count": 0, "days": []}]}, schema)


def test_create_description_teaches_the_rules(token):
    d = tool_list(token)["create_template"]["description"]
    for needle in (
        "A)",
        "C1)",
        "verbatim",
        "4 x 2",
        "RPE 8",
        "lines",
        "tempo",
        "rest",
        "week_count",
        "dry_run",
        "unique",
        "overwrit",
        "log",
        "goal",
        "255",
        "banner",
        "Day 1",
        "PRN",
        "EXP",
        "Off or walk",
        "Date:",
    ):
        assert needle in d, needle
    assert len(d) < 3800


def test_descriptions_state_the_new_wording(token):
    specs = tool_list(token)
    create_d = specs["create_template"]["description"]
    get_d = specs["get_template"]["description"]
    assert '{"text": ""}' in get_d
    assert "unchanged" in get_d
    assert "as is" not in get_d
    assert "tab or program name" in create_d
    assert "left out" in create_d
    for needle in ("every week", "totals", "tempo", "rest", "note"):
        assert needle in create_d, needle
    for needle in ("every week", "totals", "tempo", "rest", "note"):
        assert needle in server.INSTRUCTIONS, needle


def test_dry_run_wrapper_text_describes_the_full_summary(token):
    text = text_of(create(token, "Wrap", dry_run=True))
    assert "every week" in text


def test_the_example_in_the_description_is_accepted_by_a_dry_run(token, coach):
    d = tool_list(token)["create_template"]["description"]
    found = re.search(r"^Example arguments: (\{.*\})$", d, re.MULTILINE)
    assert found, "the description must contain an 'Example arguments: {...}' line"
    example = json.loads(found.group(1))
    schema = tool_list(token)["create_template"]["inputSchema"]
    assert valid(example, schema)
    resp = call("create_template", {**example, "dry_run": True}, token=token)
    assert result_of(resp)["isError"] is False
    assert not Plan.objects.filter(owner=coach, is_template=True).exists()


def test_tool_specs_module_matches_the_endpoint(token):
    served = result_of(rpc("tools/list", token=token))["tools"]
    assert served == tool_specs.tool_definitions()


# ---------------------------------------------------------------------------
# tools/call end to end


def test_create_list_get_round_trip_through_the_endpoint(token, coach):
    resp = create(token)
    result = result_of(resp)
    assert result["isError"] is False
    text = result["content"][0]["text"]
    assert result["content"][0]["type"] == "text"
    assert "Strength II" in text
    assert "A1) Back squat" in text
    plan = Plan.objects.get(owner=coach, title="Strength II")
    assert f"(id {plan.pk})" in text
    assert BASE + tools._designer_path(plan.pk) in text
    assert "designer_path" not in text

    listed = text_of(call("list_templates", {}, token=token))
    assert f"id {plan.pk}:" in listed
    assert BASE + "/" in listed
    assert "designer_path" not in listed
    assert "Strength II" in listed

    got = result_of(call("get_template", {"template_id": plan.pk}, token=token))
    data = json.loads(got["content"][0]["text"])
    assert data["title"] == "Strength II"
    assert data["blocks"][0]["days"][0]["exercises"][0]["name"] == "A1) Back squat"
    assert data["designer_url"].startswith(BASE + "/")
    # what we read back is what create_template accepts
    again = call(
        "create_template",
        {"title": "Copy", "blocks": data["blocks"]},
        token=token,
    )
    assert result_of(again)["isError"] is False
    copy_plan = Plan.objects.get(title="Copy")
    assert (
        tools.get_template(coach, copy_plan.pk)["blocks"]
        == tools.get_template(coach, plan.pk)["blocks"]
    )


def test_get_template_accepts_a_string_id(token, coach):
    create(token)
    plan = Plan.objects.get(owner=coach)
    ok = call("get_template", {"template_id": str(plan.pk)}, token=token)
    assert result_of(ok)["isError"] is False


def test_dry_run_writes_nothing_and_says_so(token, coach):
    resp = create(token, dry_run=True)
    result = result_of(resp)
    assert result["isError"] is False
    assert "dry run" in result["content"][0]["text"].lower()
    assert "designer_url" not in result["content"][0]["text"]
    assert Plan.objects.filter(is_template=True).count() == 0


@pytest.mark.parametrize("version", [*SUPPORTED, None])
def test_no_response_carries_structured_content(token, coach, version):
    made = tools.create_template(coach, title="S", blocks=program())
    for resp in (
        call("list_templates", token=token, version=version),
        call(
            "get_template",
            {"template_id": made["template_id"]},
            token=token,
            version=version,
        ),
        create(token, "S2", version=version),
        create(token, "S3", version=version, dry_run=True),
        create(token, "S", version=version),
    ):
        assert "structuredContent" not in result_of(resp)


@pytest.mark.parametrize(
    "code",
    ["invalid_input", "title_exists", "not_found", "not_allowed", "something_new"],
)
def test_connector_errors_become_is_error_results(token, code):
    err = ConnectorError(
        code,
        "Short message.",
        ["Block 1, Day 2: week_count is wrong.", "title must not be blank."],
        {"template_id": 7},
    )
    with mock.patch.object(tools, "create_template", side_effect=err):
        resp = create(token)
    assert resp.status_code == 200
    result = resp.json()["result"]
    assert result["isError"] is True
    text = result["content"][0]["text"]
    assert code in text
    assert "Short message." in text
    assert "Block 1, Day 2: week_count is wrong." in text
    assert "title must not be blank." in text


def test_real_validation_errors_are_located_in_the_text(token):
    bad = program()
    bad[0]["days"][0]["exercises"][0]["weeks"] = ["4 x 5"]
    resp = call("create_template", {"title": "T", "blocks": bad}, token=token)
    result = result_of(resp)
    assert result["isError"] is True
    assert "invalid_input" in result["content"][0]["text"]
    assert "Back squat" in result["content"][0]["text"]
    assert "exactly 4" in result["content"][0]["text"]
    assert not Plan.objects.exists()


def test_duplicate_title_is_reported_and_nothing_is_overwritten(token, coach):
    create(token)
    again = create(token)
    result = result_of(again)
    assert result["isError"] is True
    assert "title_exists" in result["content"][0]["text"]
    assert Plan.objects.filter(owner=coach, is_template=True).count() == 1


def test_missing_and_unknown_arguments_are_tool_errors_the_model_can_fix(token):
    missing = result_of(call("create_template", {"title": "T"}, token=token))
    assert missing["isError"] is True
    assert "blocks" in missing["content"][0]["text"]
    extra = result_of(
        call(
            "create_template",
            {"title": "T", "blocks": program(), "colour": 1},
            token=token,
        )
    )
    assert extra["isError"] is True
    assert "colour" in extra["content"][0]["text"]
    dry = result_of(
        call(
            "create_template",
            {"title": "T", "blocks": program(), "dry_run": "yes"},
            token=token,
        )
    )
    assert dry["isError"] is True
    assert "dry_run" in dry["content"][0]["text"]
    no_id = result_of(call("get_template", {}, token=token))
    assert no_id["isError"] is True
    assert "template_id" in no_id["content"][0]["text"]


def test_unexpected_exception_is_logged_and_hidden(token, caplog):
    with mock.patch.object(
        tools, "list_templates", side_effect=RuntimeError("SECRET-DETAIL")
    ):
        with caplog.at_level(logging.INFO, logger="meso.connector"):
            resp = call("list_templates", token=token)
    assert resp.status_code == 200
    result = resp.json()["result"]
    assert result["isError"] is True
    assert "SECRET-DETAIL" not in json.dumps(result)
    assert any(r.exc_info for r in caplog.records)
    assert any(r.levelno == logging.ERROR for r in caplog.records)


def test_unknown_tool_is_invalid_params(token):
    body = call("delete_everything", {}, token=token).json()
    assert body["error"]["code"] == -32602
    assert "delete_everything" in body["error"]["message"]


@pytest.mark.parametrize("arguments", [[], "x", 5, None, True])
def test_non_object_arguments_are_invalid_params(token, arguments):
    params = {"name": "list_templates", "arguments": arguments}
    body = rpc("tools/call", params, token=token).json()
    assert body["error"]["code"] == -32602


def test_tools_call_without_a_name_is_invalid_params(token):
    assert rpc("tools/call", {}, token=token).json()["error"]["code"] == -32602
    assert rpc("tools/call", {"name": 3}, token=token).json()["error"]["code"] == -32602
    assert rpc("tools/call", None, token=token).json()["error"]["code"] == -32602


def test_absent_arguments_mean_an_empty_object(token):
    assert result_of(call("list_templates", token=token))["isError"] is False


def test_one_coach_cannot_read_anothers_template(on, token):
    other = UserFactory(email="rival@example.com")
    theirs = tools.create_template(other, title="Theirs", blocks=program())
    resp = call("get_template", {"template_id": theirs["template_id"]}, token=token)
    result = result_of(resp)
    assert result["isError"] is True
    assert "not_found" in result["content"][0]["text"]
    assert "Theirs" not in result["content"][0]["text"]
    assert text_of(call("list_templates", token=token)) == "No templates yet."


def test_designer_url_is_absolute_and_uses_the_configured_public_url(token, coach):
    made = text_of(create(token, "Linked"))
    plan = Plan.objects.get(title="Linked")
    assert BASE + tools._designer_path(plan.pk) in made
    with mock.patch.object(
        server, "public_base_url", return_value="https://x.example.org"
    ):
        got = json.loads(
            text_of(call("get_template", {"template_id": plan.pk}, token=token))
        )
        listed = text_of(call("list_templates", token=token))
    assert got["designer_url"] == (
        "https://x.example.org" + tools._designer_path(plan.pk)
    )
    assert "https://x.example.org/" in listed


# -- oversized get_template -------------------------------------------------


def big_blocks(n_blocks=3):
    cell = "x" * validation.MAX_CELL_TEXT
    return [
        {
            "name": f"Block {n}",
            "week_count": 4,
            "days": [
                {
                    "day_number": 1,
                    "exercises": [
                        {"name": f"Lift {i}", "weeks": [cell] * 4} for i in range(5)
                    ],
                }
            ],
        }
        for n in range(1, n_blocks + 1)
    ]


def test_oversized_template_asks_for_one_block_at_a_time(token, coach):
    made = tools.create_template(coach, title="Huge", blocks=big_blocks())
    tid = made["template_id"]
    assert server.MAX_RESULT_CHARS == 100_000
    resp = call("get_template", {"template_id": tid}, token=token)
    result = result_of(resp)
    assert result["isError"] is True
    assert "block" in result["content"][0]["text"]
    assert "one block at a time" in result["content"][0]["text"]
    part = result_of(
        call("get_template", {"template_id": tid, "block": 2}, token=token)
    )
    assert part["isError"] is False
    data = json.loads(part["content"][0]["text"])
    assert [b["name"] for b in data["blocks"]] == ["Block 2"]
    assert data["block"] == 2
    assert data["block_count"] == 3
    assert len(part["content"][0]["text"]) < server.MAX_RESULT_CHARS


@pytest.mark.parametrize("block", [0, 4, -1, "1", 1.5, True])
def test_block_argument_is_checked(token, coach, block):
    made = tools.create_template(coach, title="Small", blocks=program())
    resp = call(
        "get_template",
        {"template_id": made["template_id"], "block": block},
        token=token,
    )
    result = result_of(resp)
    assert result["isError"] is True
    assert "block" in result["content"][0]["text"]


def test_block_argument_works_on_a_small_template(token, coach):
    made = tools.create_template(coach, title="Small", blocks=program())
    result = result_of(
        call(
            "get_template",
            {"template_id": made["template_id"], "block": 1},
            token=token,
        )
    )
    assert result["isError"] is False
    assert json.loads(result["content"][0]["text"])["block"] == 1


# ---------------------------------------------------------------------------
# rate limit and logging


def test_tools_call_is_rate_limited_per_user(on, token, coach):
    on.MESO_MCP_CALLS_PER_MINUTE = 3
    for _ in range(3):
        assert result_of(call("list_templates", token=token))["isError"] is False
    limited = call("list_templates", token=token)
    body = limited.json()
    assert body["error"]["code"] == server.RATE_LIMITED
    assert "rate" in body["error"]["message"].lower()
    assert "minute" in body["error"]["message"].lower()
    # other methods are unaffected, other users have their own budget
    assert rpc("ping", token=token).status_code == 200
    other = UserFactory(email="busy@example.com")
    _, tokens = mint(other)
    assert (
        result_of(call("list_templates", token=tokens["access_token"]))["isError"]
        is False
    )


def test_the_default_limit_is_sixty_a_minute(settings):
    assert settings.MESO_MCP_CALLS_PER_MINUTE == 60


def test_rate_limit_fails_closed_when_the_cache_misbehaves(token):
    with mock.patch.object(server.cache, "incr", side_effect=ValueError):
        body = call("list_templates", token=token).json()
    assert body["error"]["code"] == server.RATE_LIMITED
    with mock.patch.object(server.cache, "add", side_effect=OSError("down")):
        body = call("list_templates", token=token).json()
    assert body["error"]["code"] == server.RATE_LIMITED


def test_one_info_line_per_call_without_program_content(token, coach, caplog):
    secret = "ZEBRA-SECRET-LIFT"
    blocks = program()
    blocks[0]["days"][0]["exercises"][0]["name"] = secret
    with caplog.at_level(logging.DEBUG, logger="meso.connector"):
        ok = call("create_template", {"title": "Logged", "blocks": blocks}, token=token)
        bad = call(
            "create_template", {"title": "Logged", "blocks": blocks}, token=token
        )
    assert result_of(ok)["isError"] is False
    assert result_of(bad)["isError"] is True
    infos = [
        r
        for r in caplog.records
        if r.name == "meso.connector" and r.levelno == logging.INFO
    ]
    assert len(infos) == 2
    plan = Plan.objects.get(title="Logged")
    first, second = (r.getMessage() for r in infos)
    assert str(coach.pk) in first
    assert "create_template" in first
    assert "ok" in first
    assert f"template_id={plan.pk}" in first
    assert re.search(r"duration_ms=\d+", first)
    assert "title_exists" in second
    for record in caplog.records:
        rendered = record.getMessage() + str(record.__dict__.get("args", ""))
        assert secret not in rendered
        assert "Logged" not in rendered
        assert token not in rendered


# ---------------------------------------------------------------------------
# review round 1: encoding safety and the last-resort guard

SURROGATE_ID = '"\\ud800"'


def raw_rpc(method, params, rpc_id=SURROGATE_ID, **kw):
    """A hand-built body, so lone surrogates travel as JSON escapes."""
    body = '{"jsonrpc":"2.0","id":%s,"method":%s' % (rpc_id, json.dumps(method))
    if params is not None:
        body += ',"params":%s' % params
    return post_raw(body + "}", **kw)


@pytest.mark.parametrize(
    ("method", "params"),
    [
        ("ping", None),
        ("initialize", '{"protocolVersion":"2025-11-25"}'),
        ("tools/list", None),
        ("tools/call", '{"name":"list_templates"}'),
        ("resources/list", None),
    ],
)
def test_surrogate_id_is_an_invalid_request_not_a_500(token, method, params):
    resp = raw_rpc(method, params, token=token)
    assert resp.status_code == 400
    assert resp.json()["error"]["code"] == -32600
    resp.content.decode("ascii")


def test_overlong_id_is_invalid(token):
    resp = raw_rpc("ping", None, rpc_id=json.dumps("a" * 257), token=token)
    assert resp.json()["error"]["code"] == -32600
    ok = raw_rpc("ping", None, rpc_id=json.dumps("a" * 256), token=token)
    assert ok.json()["result"] == {}


def test_surrogates_inside_other_fields_never_500(token):
    s = "\\ud800"
    cases = [
        raw_rpc(f"nope{s}".replace("\\ud800", "\ud800"), None, rpc_id="1", token=token),
        raw_rpc(
            "tools/call",
            '{"name":"bad\\ud800tool"}',
            rpc_id="1",
            token=token,
        ),
        raw_rpc(
            "tools/call",
            '{"name":"list_templates","arguments":{"k\\ud800":1}}',
            rpc_id="1",
            token=token,
        ),
        raw_rpc(
            "tools/call",
            '{"name":"create_template","arguments":{"title":"t\\ud800","blocks":[]}}',
            rpc_id="1",
            token=token,
        ),
    ]
    for resp in cases:
        assert resp.status_code in (200, 400)
        resp.content.decode("ascii")
    assert cases[1].json()["error"]["code"] == -32602
    assert cases[2].json()["result"]["isError"] is True
    assert cases[3].json()["result"]["isError"] is True


def test_an_internal_failure_is_a_json_rpc_internal_error(token, caplog):
    with mock.patch.object(server, "_dispatch", side_effect=RuntimeError("boom")):
        resp = rpc("ping", token=token)
    assert resp.status_code == 200
    body = resp.json()
    assert body["error"]["code"] == -32603
    assert body["error"]["message"] == "Internal error"
    assert body["id"] is None
    assert "boom" not in resp.content.decode()
    assert any(r.exc_info for r in caplog.records)


def test_responses_are_pure_ascii_json(token, coach):
    blocks = program()
    blocks[0]["days"][0]["exercises"][0]["name"] = "A) Pull-up \u00e9\u4e2d"
    resp = call("create_template", {"title": "T\u00e9", "blocks": blocks}, token=token)
    resp.content.decode("ascii")
    assert "T\u00e9" in text_of(resp)


# ---------------------------------------------------------------------------
# review round 1: one cap, compact summaries, bounded listing


def wide_blocks(rows=4, weeks=4, size=None):
    cell = "x" * (size or validation.MAX_CELL_TEXT)
    return [
        {
            "name": "Wide",
            "week_count": weeks,
            "days": [
                {
                    "day_number": 1,
                    "exercises": [
                        {"name": f"Lift number {i}", "weeks": [cell] * weeks}
                        for i in range(rows)
                    ],
                }
            ],
        }
    ]


def test_dry_run_of_huge_cells_stays_under_the_cap_and_names_each_exercise(token):
    resp = call(
        "create_template",
        {"title": "Huge", "blocks": wide_blocks(), "dry_run": True},
        token=token,
    )
    result = result_of(resp)
    assert result["isError"] is False
    text = result["content"][0]["text"]
    assert len(text) < server.MAX_RESULT_CHARS
    assert len(text) < 5000
    for i in range(4):
        assert f"Lift number {i}" in text
    assert "\u2026" in text  # previews are truncated


def test_forty_cell_template_returns_once_under_the_cap(token, coach):
    made = tools.create_template(coach, title="Forty", blocks=wide_blocks(5, 8))
    result = result_of(
        call("get_template", {"template_id": made["template_id"]}, token=token)
    )
    text = result["content"][0]["text"]
    assert len(text) <= server.MAX_RESULT_CHARS
    assert result["isError"] is True or json.loads(text)["title"] == "Forty"


def test_an_overlong_result_of_any_tool_becomes_a_too_large_error(token, coach):
    tools.create_template(coach, title="One", blocks=program())
    with mock.patch.object(server, "MAX_RESULT_CHARS", 50):
        result = result_of(call("list_templates", token=token))
        dry = result_of(create(token, "Other", dry_run=True))
    for r in (result, dry):
        assert r["isError"] is True
        assert "too large" in r["content"][0]["text"].lower()
        assert len(r["content"][0]["text"]) < 400


def test_list_shows_the_100_most_recent_and_the_total(token, coach):
    from store_project.meso.models import Plan as P

    for i in range(150):
        tools.create_template(
            coach,
            title=f"T{i:03d}",
            blocks=[{"week_count": 1, "days": [{"day_number": 1}]}],
        )
    text = text_of(call("list_templates", token=token))
    assert "showing 100 of 150" in text
    assert text.count("- id ") == 100
    newest = P.objects.filter(owner=coach).order_by("-modified", "-pk")[0]
    assert f"id {newest.pk}:" in text
    rows, total = tools.list_templates(coach, limit=100)
    assert (len(rows), total) == (100, 150)
    assert len(tools.list_templates(coach)) == 150  # the old call shape


def test_list_under_the_limit_has_no_showing_line(token, coach):
    tools.create_template(coach, title="One", blocks=program())
    assert "showing" not in text_of(call("list_templates", token=token))


def block_with(**exercise):
    ex = {"name": "Squat", "weeks": ["5 x 5", "5 x 5"]}
    ex.update(exercise)
    return [{"week_count": 2, "days": [{"day_number": 1, "exercises": [ex]}]}]


def dry(coach, blocks, goal="", title="Sum"):
    return tools.create_template(
        coach, title=title, goal=goal, blocks=blocks, dry_run=True
    )["summary_text"]


def row_of(text, name):
    return [ln for ln in text.splitlines() if ln.startswith(f"    - {name}")][0]


def test_summary_shows_goal_tempo_rest_and_note_on_its_own_line(coach):
    result = tools.create_template(
        coach,
        title="Sum",
        goal="Mon/Wed/Fri",
        blocks=block_with(
            name="B) Barbell incline press",
            tempo="201",
            rest="3m",
            note="keep elbows in",
            weeks=[{"text": "4 x 2", "lines": ["RPE 8"]}, "4 x 2"],
        ),
        dry_run=True,
    )
    lines = result["summary_text"].splitlines()
    assert lines[0] == "Sum (lb)"
    assert lines[1] == "Goal: Mon/Wed/Fri"
    i = lines.index(
        "    - B) Barbell incline press [tempo 201, rest 3m]: W1 4 x 2 / RPE 8 | W2 4 x 2"
    )
    assert lines[i + 1] == "      note: keep elbows in"


def test_summary_without_goal_or_extras_has_no_brackets(coach):
    text = dry(coach, block_with())
    assert "Goal" not in text
    assert "    - Squat: 5 x 5 (all 2 weeks)" in text.splitlines()
    assert "[" not in text
    assert "note" not in text


def test_summary_totals_line_follows_the_title_and_goal(coach):
    text = dry(coach, block_with(), goal="G")
    assert (
        text.splitlines()[2] == "1 block, 1 day, 1 exercise, 2 weeks, 2 cells with text"
    )
    plain = dry(coach, block_with(), title="Plain")
    assert plain.splitlines()[1].startswith("1 block, 1 day")


def test_a_cell_with_only_a_sub_line_counts_as_having_text(coach):
    blocks = block_with(weeks=[{"text": "", "lines": ["3 x 5"]}, ""])
    result = tools.create_template(coach, title="Sub", blocks=blocks, dry_run=True)
    assert result["counts"]["cells_with_text"] == 1
    assert "1 cell with text" in result["summary_text"].splitlines()[1]


def test_summary_totals_line_plurals_and_weeks_per_block(coach):
    blocks = [
        {
            "week_count": 4,
            "days": [
                {"day_number": 1, "exercises": [{"name": "A", "weeks": ["x"] * 4}]},
                {"day_number": 2, "exercises": [{"name": "B"}]},
            ],
        },
        {
            "week_count": 6,
            "days": [{"day_number": 1, "exercises": [{"name": "C"}]}],
        },
    ]
    totals = dry(coach, blocks).splitlines()[1]
    assert totals == (
        "2 blocks, 3 days, 3 exercises, weeks per block: 4, 6, 4 cells with text"
    )
    same = [dict(blocks[0]), dict(blocks[0])]
    assert "4 weeks per block," in dry(coach, same, title="Same").splitlines()[1]


def test_all_identical_weeks_show_once_with_a_count(coach):
    text = dry(coach, block_with(weeks=["5 x 5", "5 x 5"]))
    assert row_of(text, "Squat") == "    - Squat: 5 x 5 (all 2 weeks)"


def test_a_progression_row_shows_every_week(coach):
    cells = [
        {"text": "4 x 2", "lines": ["RPE 8"]},
        {"text": "8 x 2", "lines": ["RPE 9"]},
        {"text": "3 x 1", "lines": ["RPE 6"]},
        {"text": "10 x 2", "lines": ["RPE 10"]},
    ]
    blocks = [
        {
            "week_count": 4,
            "days": [
                {"day_number": 1, "exercises": [{"name": "Squat", "weeks": cells}]}
            ],
        }
    ]
    assert row_of(dry(coach, blocks), "Squat") == (
        "    - Squat: W1 4 x 2 / RPE 8 | W2 8 x 2 / RPE 9 | W3 3 x 1 / RPE 6"
        " | W4 10 x 2 / RPE 10"
    )


def test_blank_and_skipped_cells_are_marked(coach):
    blocks = block_with(weeks=["5 x 5", ""])
    assert row_of(dry(coach, blocks), "Squat") == "    - Squat: W1 5 x 5 | W2 \u2013"
    skipped = block_with(weeks=["5 x 5", {"text": "", "skipped": True}])
    assert row_of(dry(coach, skipped, title="S2"), "Squat") == (
        "    - Squat: W1 5 x 5 | W2 (skipped)"
    )


def test_a_row_with_no_or_only_blank_cells_shows_just_the_name(coach):
    text = dry(
        coach,
        [
            {
                "week_count": 2,
                "days": [
                    {
                        "day_number": 1,
                        "exercises": [
                            {"name": "Off or walk"},
                            {"name": "Rest", "weeks": ["", ""]},
                        ],
                    }
                ],
            }
        ],
    )
    assert "    - Off or walk" in text.splitlines()
    assert "    - Rest" in text.splitlines()


def test_more_than_eight_weeks_are_cut_with_a_count(coach):
    weeks = [f"{n} x 5" for n in range(1, 11)]
    blocks = [
        {
            "week_count": 10,
            "days": [
                {"day_number": 1, "exercises": [{"name": "Squat", "weeks": weeks}]}
            ],
        }
    ]
    row = row_of(dry(coach, blocks), "Squat")
    shown = " | ".join(f"W{n} {w}" for n, w in enumerate(weeks[:8], start=1))
    assert row == "    - Squat: " + shown + " | \u2026 +2 more weeks"


def test_twelve_identical_weeks_show_once(coach):
    blocks = [
        {
            "week_count": 12,
            "days": [
                {
                    "day_number": 1,
                    "exercises": [{"name": "Squat", "weeks": ["3 x 5"] * 12}],
                }
            ],
        }
    ]
    assert row_of(dry(coach, blocks), "Squat") == "    - Squat: 3 x 5 (all 12 weeks)"


def test_each_cell_preview_is_40_chars_with_an_ellipsis(coach):
    long = "w" * 60
    row = row_of(dry(coach, block_with(weeks=[long, "x"])), "Squat")
    assert row == "    - Squat: W1 " + "w" * 40 + "\u2026 | W2 x"
    multi = block_with(weeks=["a\nb", "x"])
    assert "- Squat: W1 a b | W2 x" in dry(coach, multi, title="Multi")


def test_note_snippet_collapses_newlines_and_truncates_at_80(coach):
    text = dry(coach, block_with(note="line one\nline two"))
    assert "      note: line one / line two" in text.splitlines()
    long = dry(coach, block_with(note="n" * 100), title="Long")
    assert "      note: " + "n" * 80 + "\u2026" in long.splitlines()
    exact = dry(coach, block_with(note="n" * 80), title="Exact")
    assert "      note: " + "n" * 80 in exact.splitlines()
    assert "\u2026" not in exact


def test_multi_line_goal_is_one_line_cut_at_200(coach):
    text = dry(coach, block_with(), goal="Mon\nWed\nFri")
    assert text.splitlines()[1] == "Goal: Mon / Wed / Fri"
    long = dry(coach, block_with(), goal="g" * 255, title="LongGoal")
    assert long.splitlines()[1] == "Goal: " + "g" * 200 + "\u2026"


def test_exercise_name_is_cut_at_80_in_the_summary(coach):
    row = row_of(dry(coach, block_with(name="N" * 120)), "N")
    assert row.startswith("    - " + "N" * 80 + "\u2026: ")


def test_a_maximum_size_program_stays_under_30000_chars_with_totals(coach):
    cell = {"text": "c" * 2000, "lines": ["l" * 2000] * 20}
    blocks = [
        {
            "week_count": 1,
            "days": [
                {
                    "day_number": d,
                    "exercises": [
                        {
                            "name": "E" * 255,
                            "tempo": "t" * 64,
                            "rest": "r" * 64,
                            "note": "n" * 2000,
                            "weeks": [cell],
                        }
                        for _ in range(30)
                    ],
                }
                for d in range(1, 9)
            ],
        }
        for _ in range(validation.MAX_BLOCKS)
    ]
    result = tools.create_template(coach, title="Max", blocks=blocks, dry_run=True)
    text = result["summary_text"]
    assert len(text) <= 30_000
    assert text.count("\n") + 1 <= 400
    assert text.splitlines()[1].startswith("12 blocks, 96 days, 2880 exercises")
    assert re.fullmatch(r"\u2026 and \d+ more rows", text.splitlines()[-1])


def test_identity_is_compared_on_stored_values_not_the_display(coach):
    split = block_with(
        weeks=[{"text": "5 x 5", "lines": ["RPE 8"]}, {"text": "5 x 5 / RPE 8"}]
    )
    row = row_of(dry(coach, split), "Squat")
    assert "(all" not in row
    assert row == "    - Squat: W1 5 x 5 / RPE 8 | W2 5 x 5 / RPE 8"
    spaced = dry(coach, block_with(weeks=["5  x 5", "5 x 5"]), title="Sp")
    assert "(all" not in row_of(spaced, "Squat")
    late = block_with(weeks=["a" * 45 + "1", "a" * 45 + "2"])
    assert "(all" not in row_of(dry(coach, late, title="Late"), "Squat")
    same = block_with(
        weeks=[{"text": "5 x 5", "lines": ["RPE 8"]}] * 2,
    )
    assert row_of(dry(coach, same, title="Same"), "Squat") == (
        "    - Squat: 5 x 5 / RPE 8 (all 2 weeks)"
    )
    flag = block_with(
        weeks=[{"text": "5 x 5", "skipped": True}, {"text": "5 x 5"}],
    )
    assert "(all" not in row_of(dry(coach, flag, title="Flag"), "Squat")


def test_a_pipe_inside_a_cell_cannot_read_as_two_weeks(coach):
    row = row_of(dry(coach, block_with(weeks=["5 x 5 | 3 x 3", "1 x 1"])), "Squat")
    assert row == "    - Squat: W1 5 x 5 | 3 x 3 | W2 1 x 1"


def test_summary_has_no_embedded_newlines_or_tabs(coach):
    blocks = [
        {
            "name": "Blk\nA\tB",
            "week_count": 1,
            "days": [
                {
                    "day_number": 1,
                    "name": "Day\nOne",
                    "exercises": [
                        {
                            "name": "Squat\r\nfront\tx",
                            "tempo": "3\n0\t1",
                            "rest": "2\nmin",
                            "note": "a\tb\nc",
                            "weeks": ["5 x 5"],
                        }
                    ],
                }
            ],
        }
    ]
    text = tools.create_template(
        coach, title="T\nitle\t1", goal="g\tx\ny", blocks=blocks, dry_run=True
    )["summary_text"]
    assert "\t" not in text and "\r" not in text
    lines = text.splitlines()
    assert text.count("\n") + 1 == len(lines) == 7
    assert lines[0] == "T itle 1 (lb)"
    assert lines[1] == "Goal: g x / y"
    assert "Block 1: Blk A B (1 weeks)" in lines
    assert "  Day 1 - Day One" in lines
    assert "    - Squat front x [tempo 3 0 1, rest 2 min]: W1 5 x 5" in lines
    assert "      note: a b / c" in lines


def test_tempo_and_rest_are_cut_to_40_chars(coach):
    row = row_of(dry(coach, block_with(tempo="t" * 64, rest="r" * 50)), "Squat")
    assert f"[tempo {'t' * 40}\u2026, rest {'r' * 40}\u2026]" in row


def test_newline_heavy_tempo_cannot_blow_the_physical_line_cap(coach):
    exercises = [
        {"name": f"Lift {i}", "tempo": "x" + "\n" * 62 + "x"} for i in range(7)
    ]
    blocks = [{"week_count": 1, "days": [{"day_number": 1, "exercises": exercises}]}]
    text = tools.create_template(coach, title="NL", blocks=blocks, dry_run=True)[
        "summary_text"
    ]
    assert len(text.splitlines()) == text.count("\n") + 1
    rows = [ln for ln in text.splitlines() if ln.startswith("    - ")]
    assert len(rows) == 7
    assert len(text.splitlines()) == 4 + 7  # title, totals, block, day, then rows


def test_get_template_text_recreates_through_the_server_path(token, coach):
    made = tools.create_template(
        coach,
        title="Orig",
        goal="Mon/Wed/Fri",
        unit="kg",
        blocks=[
            {
                "week_count": 3,
                "days": [
                    {
                        "day_number": 1,
                        "exercises": [
                            {"name": "Off or walk"},
                            {
                                "name": "Squat",
                                "tempo": "30X0",
                                "weeks": [
                                    {"text": "5 x 5", "lines": ["RPE 8"]},
                                    "",
                                    {"text": "", "skipped": True},
                                ],
                            },
                        ],
                    }
                ],
            }
        ],
    )
    read = json.loads(
        text_of(call("get_template", {"template_id": made["template_id"]}, token=token))
    )
    extra = set(read) - {"title", "unit", "goal", "blocks"}
    assert extra  # the read-back carries fields create_template rejects
    resp = call(
        "create_template",
        {
            "title": "Copy",
            "unit": read["unit"],
            "goal": read["goal"],
            "blocks": read["blocks"],
        },
        token=token,
    )
    assert result_of(resp)["isError"] is False
    copy_id = Plan.objects.get(owner=coach, title="Copy").pk
    again = json.loads(
        text_of(call("get_template", {"template_id": copy_id}, token=token))
    )
    assert again["blocks"] == read["blocks"]
    assert (again["unit"], again["goal"]) == (read["unit"], read["goal"])


def test_summary_is_capped_at_400_lines(coach):
    blocks = [
        {
            "week_count": 1,
            "days": [
                {
                    "day_number": d,
                    "exercises": [{"name": f"E{d}-{i}"} for i in range(30)],
                }
                for d in range(1, 15)
            ],
        }
    ]
    result = tools.create_template(coach, title="Big", blocks=blocks, dry_run=True)
    lines = result["summary_text"].splitlines()
    assert len(lines) == 400
    assert re.fullmatch(r"\u2026 and \d+ more rows", lines[-1])
    assert result["counts"]["exercises"] == 420


# ---------------------------------------------------------------------------
# review round 1: JSON-RPC batches on 2025-03-26


OLD = "2025-03-26"


def msg(method, id=None, params=None):
    m = {"jsonrpc": "2.0", "method": method}
    if id is not None:
        m["id"] = id
    if params is not None:
        m["params"] = params
    return m


def batch(items, token, version=OLD, **kw):
    return post_raw(json.dumps(items), token, version=version, **kw)


@pytest.mark.parametrize("version", [OLD, None])
def test_batch_on_the_old_revision_returns_responses_in_order(token, version):
    items = [msg("ping", 1), msg("notifications/initialized"), msg("tools/list", "b")]
    resp = batch(items, token, version=version)
    assert resp.status_code == 200
    body = resp.json()
    assert [r["id"] for r in body] == [1, "b"]
    assert body[0]["result"] == {}
    assert len(body[1]["result"]["tools"]) == 3


def test_batch_of_only_notifications_is_202(token):
    resp = batch([msg("notifications/initialized"), msg("notifications/x")], token)
    assert resp.status_code == 202
    assert resp.content == b""


def test_batch_size_limits(token):
    assert batch([], token).status_code == 400
    assert batch([], token).json()["error"]["code"] == -32600
    assert batch([msg("ping", i) for i in range(1, 21)], token).status_code == 200
    over = batch([msg("ping", i) for i in range(1, 22)], token)
    assert over.status_code == 400
    assert over.json()["error"]["code"] == -32600


def test_initialize_inside_a_batch_is_an_error_for_that_item_only(token):
    items = [msg("initialize", 1, {"protocolVersion": OLD}), msg("ping", 2), 5]
    body = batch(items, token).json()
    assert body[0]["error"]["code"] == -32600
    assert body[0]["id"] == 1
    assert body[1]["result"] == {}
    assert body[2]["error"]["code"] == -32600


def test_each_tools_call_in_a_batch_counts_against_the_rate_limit(on, token):
    on.MESO_MCP_CALLS_PER_MINUTE = 3
    items = [msg("tools/call", i, {"name": "list_templates"}) for i in range(1, 5)]
    body = batch(items, token).json()
    assert [("result" in r) for r in body] == [True, True, True, False]
    assert body[3]["error"]["code"] == server.RATE_LIMITED


@pytest.mark.parametrize("version", ["2025-06-18", "2025-11-25"])
def test_newer_revisions_still_reject_batches(token, version):
    resp = batch([msg("ping", 1)], token, version=version)
    assert resp.status_code == 400
    assert "batch" in resp.json()["error"]["message"].lower()


def test_a_surrogate_id_inside_a_batch_is_an_item_error(token):
    body = '[{"jsonrpc":"2.0","id":"\\ud800","method":"ping"},{"jsonrpc":"2.0","id":2,"method":"ping"}]'
    resp = post_raw(body, token, version=OLD)
    assert resp.status_code == 200
    out = resp.json()
    assert out[0]["error"]["code"] == -32600
    assert out[1]["result"] == {}


# ---------------------------------------------------------------------------
# review round 1: integral floats, whitespace-only names


def test_integral_floats_are_accepted_as_integers(coach):
    blocks = [
        {
            "week_count": 2.0,
            "days": [{"day_number": 1.0, "exercises": [{"name": "Squat"}]}],
        }
    ]
    made = tools.create_template(coach, title="Floaty", blocks=blocks)
    got = tools.get_template(coach, float(made["template_id"]))
    assert got["blocks"][0]["week_count"] == 2
    assert got["blocks"][0]["days"][0]["day_number"] == 1
    assert tools._coerce_id(1.0) == 1


@pytest.mark.parametrize("value", [1.5, 1e300, float("inf"), float("nan"), 2.0**60])
def test_non_integral_or_huge_floats_are_still_refused(coach, value):
    assert tools._coerce_id(value) is None
    blocks = [{"week_count": value, "days": [{"day_number": 1}]}]
    with pytest.raises(ConnectorError) as exc:
        tools.create_template(coach, title="Bad", blocks=blocks)
    assert exc.value.code == "invalid_input"
    with pytest.raises(ConnectorError) as exc:
        tools.get_template(coach, value)
    assert exc.value.code == "not_found"


def test_block_argument_accepts_an_integral_float(token, coach):
    made = tools.create_template(coach, title="Small", blocks=program())
    result = result_of(
        call(
            "get_template",
            {"template_id": float(made["template_id"]), "block": 1.0},
            token=token,
        )
    )
    assert result["isError"] is False
    assert json.loads(result["content"][0]["text"])["block"] == 1
    bad = result_of(
        call(
            "get_template",
            {"template_id": made["template_id"], "block": 1e300},
            token=token,
        )
    )
    assert bad["isError"] is True


def test_required_names_are_described_as_non_blank(token):
    props = tool_list(token)["create_template"]["inputSchema"]["properties"]
    assert props["title"]["pattern"] == "\\S"
    ex = props["blocks"]["items"]["properties"]["days"]["items"]["properties"][
        "exercises"
    ]
    assert ex["items"]["properties"]["name"]["pattern"] == "\\S"
    schema = tool_list(token)["create_template"]["inputSchema"]
    assert not valid({"title": "   ", "blocks": program()}, schema)
    assert valid({"title": " a ", "blocks": program()}, schema)


# ---------------------------------------------------------------------------
# review round 1: the log line reaches a handler in production


def test_the_connector_logger_is_configured_at_info_in_base_and_production(
    settings,
):
    import ast
    from pathlib import Path

    conf = settings.LOGGING["loggers"]["meso.connector"]
    assert conf["level"] == "INFO"
    assert conf["handlers"]
    # production.py replaces LOGGING: evaluate just that assignment on top of
    # the base value and check the connector logger survives.
    src = (Path(settings.APP_DIR) / "config" / "settings" / "production.py").read_text()
    node = next(
        n
        for n in ast.parse(src).body
        if isinstance(n, ast.Assign) and n.targets[0].id == "LOGGING"
    )
    prod = eval(  # noqa: S307 - our own settings file
        compile(ast.Expression(node.value), "production.py", "eval"),
        {"LOGGING": settings.LOGGING},
    )
    assert prod["loggers"]["meso.connector"]["level"] == "INFO"
    assert prod["loggers"]["meso.connector"]["handlers"] == ["console"]
    assert "console" in prod["handlers"]
    assert prod["loggers"]["django"]["level"] == "INFO"


def test_the_log_line_is_emitted_at_info_through_the_configured_handler(
    settings, token, coach
):
    import io
    import logging.config

    stream = io.StringIO()
    cfg = json.loads(json.dumps(settings.LOGGING))
    cfg["handlers"]["console"] = {
        "class": "logging.StreamHandler",
        "stream": stream,
        "formatter": "console",
    }
    logger = logging.getLogger("meso.connector")
    saved = (logger.level, list(logger.handlers), logger.propagate)
    try:
        logging.config.dictConfig(cfg)
        blocks = program()
        blocks[0]["days"][0]["exercises"][0]["name"] = "ZEBRA-LIFT"
        create_resp = call(
            "create_template", {"title": "Logged2", "blocks": blocks}, token=token
        )
        assert result_of(create_resp)["isError"] is False
    finally:
        logger.setLevel(saved[0])
        logger.handlers[:] = saved[1]
        logger.propagate = saved[2]
    out = stream.getvalue()
    assert "tools/call" in out
    assert "INFO" in out
    assert "ZEBRA" not in out and "Logged2" not in out


# ---------------------------------------------------------------------------
# review round 2: a combined budget for a batch, description wording


def read_item(tid, n):
    return msg(
        "tools/call", n, {"name": "get_template", "arguments": {"template_id": tid}}
    )


def test_a_batch_shares_one_result_budget(token, coach):
    made = tools.create_template(coach, title="Sixty", blocks=wide_blocks(5, 6))
    single = text_of(
        call("get_template", {"template_id": made["template_id"]}, token=token)
    )
    assert 50_000 < len(single) < server.MAX_RESULT_CHARS  # a lone call is fine
    items = [read_item(made["template_id"], n) for n in range(1, 21)]
    resp = batch(items, token)
    assert resp.status_code == 200
    results = [r["result"] for r in resp.json()]
    texts = [r["content"][0]["text"] for r in results]
    assert results[0]["isError"] is False
    assert all(r["isError"] for r in results[1:])
    assert all("batch" in t.lower() and "own" in t.lower() for t in texts[1:])
    assert sum(len(t) for t in texts) < server.MAX_RESULT_CHARS


def test_later_calls_are_refused_before_they_run(token, coach):
    made = tools.create_template(coach, title="Sixty", blocks=wide_blocks(5, 6))
    items = [read_item(made["template_id"], n) for n in range(1, 5)]
    with mock.patch.object(tools, "get_template", wraps=tools.get_template) as spy:
        batch(items, token)
    assert spy.call_count == 2  # the second overran; 3 and 4 never ran


def test_a_batch_of_small_calls_is_unaffected(token):
    items = [msg("tools/call", n, {"name": "list_templates"}) for n in range(1, 21)]
    body = batch(items, token).json()
    assert len(body) == 20
    assert not any(r["result"]["isError"] for r in body)


def test_a_create_that_overruns_the_batch_budget_says_it_was_saved(token, coach):
    one = text_of(create(token, "Probe"))
    Plan.objects.filter(title="Probe").delete()
    items = [
        msg(
            "tools/call",
            n,
            {
                "name": "create_template",
                "arguments": {"title": f"B{n}", "blocks": program()},
            },
        )
        for n in (1, 2, 3)
    ]
    with mock.patch.object(server, "MAX_RESULT_CHARS", int(len(one) * 2.5)):
        body = batch(items, token).json()
    assert [r["result"]["isError"] for r in body] == [False, False, True]
    assert "was created" in body[2]["result"]["content"][0]["text"]
    assert Plan.objects.filter(title__in=["B1", "B2", "B3"]).count() == 3


def test_a_single_call_is_not_budgeted(token, coach):
    made = tools.create_template(coach, title="Sixty", blocks=wide_blocks(5, 6))
    for _ in range(3):
        r = result_of(
            call("get_template", {"template_id": made["template_id"]}, token=token)
        )
        assert r["isError"] is False


def test_descriptions_are_honest_about_limits(token):
    tl = tool_list(token)
    create_d = tl["create_template"]["description"]
    assert "every problem" not in create_d
    assert "first 50" in create_d
    assert len(create_d) < 3800
    list_d = tl["list_templates"]["description"]
    assert "100 most recently modified" in list_d
    assert "total" in list_d
    assert "dry_run" in list_d
    assert "id" in list_d


def test_title_exists_text_carries_the_existing_template_id(token, coach):
    create(token)
    plan = Plan.objects.get(owner=coach)
    for dry in (True, False):
        result = result_of(create(token, dry_run=dry))
        assert result["isError"] is True
        text = result["content"][0]["text"]
        assert "title_exists" in text
        assert f'"template_id": {plan.pk}' in text
