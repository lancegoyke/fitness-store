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


def test_batches_are_rejected_with_a_clear_message(token):
    batch = json.dumps([{"jsonrpc": "2.0", "id": 1, "method": "ping"}])
    for version in SUPPORTED + (None,):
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
    ):
        assert needle in d, needle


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
    structured = result["structuredContent"]
    plan = Plan.objects.get(owner=coach, title="Strength II")
    assert structured["template_id"] == plan.pk
    assert "designer_path" not in structured
    assert structured["designer_url"].startswith(BASE + "/")
    assert structured["designer_url"] in text

    listed = result_of(call("list_templates", {}, token=token))["structuredContent"]
    assert [t["template_id"] for t in listed["templates"]] == [plan.pk]
    assert listed["templates"][0]["designer_url"].startswith(BASE + "/")
    assert "designer_path" not in listed["templates"][0]
    assert "Strength II" in text_of(call("list_templates", token=token))

    got = result_of(call("get_template", {"template_id": plan.pk}, token=token))
    data = got["structuredContent"]
    assert data["title"] == "Strength II"
    assert data["blocks"][0]["days"][0]["exercises"][0]["name"] == "A1) Back squat"
    assert json.loads(got["content"][0]["text"]) == data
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
    assert "designer_url" not in result["structuredContent"]
    assert Plan.objects.filter(is_template=True).count() == 0


def test_structured_content_only_for_revisions_that_define_it(token):
    old = result_of(call("list_templates", token=token, version="2025-03-26"))
    assert "structuredContent" not in old
    absent = result_of(call("list_templates", token=token, version=None))
    assert "structuredContent" not in absent
    new = result_of(call("list_templates", token=token, version="2025-06-18"))
    assert new["structuredContent"] == {"templates": []}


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
    listed = result_of(call("list_templates", token=token))["structuredContent"]
    assert listed["templates"] == []


def test_designer_url_is_absolute_and_uses_the_configured_public_url(token, coach):
    made = result_of(create(token, "Linked"))["structuredContent"]
    plan = Plan.objects.get(title="Linked")
    assert made["designer_url"] == BASE + tools._designer_path(plan.pk)
    with mock.patch.object(
        server, "public_base_url", return_value="https://x.example.org"
    ):
        got = result_of(call("get_template", {"template_id": plan.pk}, token=token))
        listed = result_of(call("list_templates", token=token))
    assert got["structuredContent"]["designer_url"] == (
        "https://x.example.org" + tools._designer_path(plan.pk)
    )
    assert listed["structuredContent"]["templates"][0]["designer_url"].startswith(
        "https://x.example.org/"
    )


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
    assert "structuredContent" not in result

    part = result_of(
        call("get_template", {"template_id": tid, "block": 2}, token=token)
    )
    assert part["isError"] is False
    data = part["structuredContent"]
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
    assert result["structuredContent"]["block"] == 1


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
