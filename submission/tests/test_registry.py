"""Feature 1: tool registry, plus the basics (health, request IDs in logs). Brief check 8."""
import json

import httpx

from conftest import ADMIN, call, new_agent, sql, stub_stats


def test_health(gateway):
    assert httpx.get(f"{gateway.url}/health").json() == {"status": "ok"}


def test_an_agent_lists_only_its_own_tools_with_schemas_but_not_urls(gateway):
    agent = new_agent(gateway, "t_echo")
    tools = httpx.get(f"{gateway.url}/tools", headers={"X-Agent-Id": agent}).json()["tools"]
    assert [tool["name"] for tool in tools] == ["t_echo"]
    assert tools[0]["input_schema"]["required"] == ["text"] and "url" not in tools[0]
    assert httpx.get(f"{gateway.url}/tools").status_code == 401


def test_the_request_id_follows_a_call_through_the_logs(gateway):
    agent, request_id = new_agent(gateway, "t_echo"), "trace-me-123"
    response = httpx.post(f"{gateway.url}/tools/t_echo/calls", json={"input": {"text": "hi"}},
                          headers={"X-Agent-Id": agent, "Idempotency-Key": request_id, "X-Request-Id": request_id})
    assert response.headers["X-Request-Id"] == request_id
    lines = [json.loads(line) for line in gateway.log_path.read_text().splitlines() if request_id in line]
    assert {line["msg"] for line in lines} >= {"tool attempt", "request"}


def test_input_postgres_cannot_store_is_422_not_500(gateway):
    agent = new_agent(gateway, "t_echo")
    assert call(gateway.url, agent, "t_echo", {"text": "nul \u0000 inside"}).status_code == 422


def test_registering_needs_the_admin_token(gateway):
    body = {"name": "sneaky", "url": "http://169.254.169.254/", "input_schema": {}}
    assert httpx.post(f"{gateway.url}/tools", json=body).status_code == 401


def test_an_invalid_json_schema_is_refused(gateway):
    body = {"name": "bad", "url": "http://example.test/", "input_schema": {"type": "not-a-type"}}
    response = httpx.post(f"{gateway.url}/tools", json=body, headers=ADMIN)
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "invalid_schema"


def test_bad_input_is_422_naming_the_field_and_the_tool_is_never_called(gateway, stubs):  # check 8
    agent = new_agent(gateway, "t_echo")
    before = stub_stats(stubs, "echo")["attempts"]

    wrong_type = call(gateway.url, agent, "t_echo", {"text": 5})
    missing = call(gateway.url, agent, "t_echo", {})

    assert (wrong_type.status_code, wrong_type.json()["error"]["field"]) == (422, "/text")
    assert (missing.status_code, missing.json()["error"]["field"]) == (422, "/text")
    assert sql("SELECT count(*) AS n FROM calls WHERE agent_id = $1", agent)[0]["n"] == 0
    assert stub_stats(stubs, "echo")["attempts"] == before
