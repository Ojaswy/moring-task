"""Feature 11: tool credentials. Brief check 19: a tool's credential never shows up in a reply, a log line,
the audit log or the calls table. Also: replacing it without downtime, admin only, and no credential, no header."""
import uuid
from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest

from conftest import ADMIN, TEST_SETTINGS, Server, call, new_agent, sql, start_gateway, stub_stats, wait_for
from gateway import credentials

OLD, NEW = "sk-old-0123456789abcdef", "sk-new-0123456789abcdef"


def register(gateway: Server, stubs: Server, name: str, stub: str, timeout_ms: int | None = None) -> None:
    httpx.post(f"{gateway.url}/tools", headers=ADMIN, json={
        "name": name, "url": f"{stubs.url}/{stub}", "input_schema": {"type": "object"}, "timeout_ms": timeout_ms,
    }).raise_for_status()


def set_credential(gateway: Server, tool: str, credential: str, headers: dict = ADMIN) -> httpx.Response:
    return httpx.put(f"{gateway.url}/tools/{tool}/credential", json={"credential": credential}, headers=headers)


# --- Unit ------------------------------------------------------------------------------------------

def test_scrub_replaces_the_credential_in_every_string_keys_included():
    echoed = {"auth": "Bearer sk-1", "sk-1": ["x sk-1 y sk-1", 7, None, {"deep": "sk-1"}], "other": "sk-2"}
    assert credentials.scrub(echoed, "sk-1") == {
        "auth": "Bearer [credential]", "[credential]": ["x [credential] y [credential]", 7, None,
                                                        {"deep": "[credential]"}], "other": "sk-2"}


def test_a_stored_credential_is_unreadable_without_the_key():
    token = credentials.encrypt(b"key-one", "sk-plain")
    assert b"sk-plain" not in token
    assert credentials.decrypt(b"key-one", token) == "sk-plain"
    with pytest.raises(credentials.InvalidToken):
        credentials.decrypt(b"key-two", token)


# --- End to end ------------------------------------------------------------------------------------

def test_a_credential_never_appears_in_replies_logs_audit_or_calls(gateway, stubs):  # check 19
    secret = f"sk-test-{uuid.uuid4().hex}"
    register(gateway, stubs, "cred_whoami", "whoami")
    register(gateway, stubs, "cred_reject", "flaky")
    replies = [set_credential(gateway, tool, secret) for tool in ("cred_whoami", "cred_reject")]
    agent = new_agent(gateway, "cred_whoami", "cred_reject")

    echoed = call(gateway.url, agent, "cred_whoami", {}, key="echoed")
    replies += [echoed, call(gateway.url, agent, "cred_whoami", {}, key="echoed"),     # a replay
                call(gateway.url, agent, "cred_reject", {"reject": True}),             # an error path
                httpx.get(f"{gateway.url}/tools", headers=ADMIN)]

    assert echoed.status_code == 200 and echoed.json()["result"] == {"authorization": "Bearer [credential]"}
    assert stub_stats(stubs, "whoami", echoed.json()["call_id"])["authorizations"] == [f"Bearer {secret}"]
    assert all(secret not in reply.text for reply in replies)
    log = gateway.log_path.read_text()
    assert echoed.json()["call_id"] in log                     # the right log, and it has this call in it
    assert all(secret not in line for line in log.splitlines())
    audit_rows = [dict(row) for row in sql("SELECT * FROM audit")]
    assert secret not in str(audit_rows)
    assert {"credential_set"} <= {row["event"] for row in audit_rows}      # the change is audited, not the value
    assert secret not in str([dict(row) for row in sql("SELECT * FROM calls")])
    stored = sql("SELECT credential_enc FROM tools WHERE name = 'cred_whoami'")[0]["credential_enc"]
    assert secret.encode() not in stored
    assert credentials.decrypt(TEST_SETTINGS["CREDENTIAL_KEY"].encode(), stored) == secret


def test_replacing_a_credential_keeps_calls_in_flight_on_the_old_one(gateway, stubs):
    register(gateway, stubs, "cred_slow", "slow", timeout_ms=5000)
    set_credential(gateway, "cred_slow", OLD).raise_for_status()
    agent = new_agent(gateway, "cred_slow")

    with ThreadPoolExecutor(1) as background:
        in_flight = background.submit(call, gateway.url, agent, "cred_slow", {"delay_ms": 1500})
        first_id = wait_for(lambda: sql("SELECT id FROM calls WHERE agent_id = $1", agent))[0]["id"]
        wait_for(lambda: stub_stats(stubs, "slow", str(first_id))["attempts"] == 1)   # the tool has the request
        set_credential(gateway, "cred_slow", NEW).raise_for_status()
        later = call(gateway.url, agent, "cred_slow", {"delay_ms": 0})
        first = in_flight.result()

    assert first.status_code == later.status_code == 200
    assert stub_stats(stubs, "slow", str(first_id))["authorizations"] == [f"Bearer {OLD}"]
    assert stub_stats(stubs, "slow", later.json()["call_id"])["authorizations"] == [f"Bearer {NEW}"]


def test_a_retry_after_a_replacement_still_uses_the_credential_its_call_started_with(gateway, stubs):
    """The case that separates per-call from per-attempt: rotate while the call waits to retry."""
    register(gateway, stubs, "cred_flaky", "flaky")
    set_credential(gateway, "cred_flaky", OLD).raise_for_status()
    agent, slow_retries = new_agent(gateway, "cred_flaky"), start_gateway(BACKOFF_BASE_MS="2000")
    try:
        with ThreadPoolExecutor(1) as background:
            retrying = background.submit(call, slow_retries.url, agent, "cred_flaky", {"fail_first": 1})
            call_id = wait_for(lambda: sql("SELECT id FROM calls WHERE agent_id = $1", agent))[0]["id"]
            wait_for(lambda: sql("SELECT state FROM calls WHERE id = $1", call_id)[0]["state"] == "pending")
            set_credential(gateway, "cred_flaky", NEW).raise_for_status()          # during the backoff
            first = retrying.result()
    finally:
        slow_retries.kill()

    assert (first.status_code, first.json()["attempts"]) == (200, 2)
    assert stub_stats(stubs, "flaky", str(call_id))["authorizations"] == [f"Bearer {OLD}"] * 2
    later = call(gateway.url, agent, "cred_flaky", {"fail_first": 0})
    assert stub_stats(stubs, "flaky", later.json()["call_id"])["authorizations"] == [f"Bearer {NEW}"]


def test_moving_a_tool_to_a_new_url_drops_its_credential(gateway, stubs):
    register(gateway, stubs, "cred_moved", "whoami")
    set_credential(gateway, "cred_moved", OLD).raise_for_status()
    register(gateway, stubs, "cred_moved", "whoami")                       # same URL: kept
    assert sql("SELECT credential_enc FROM tools WHERE name = 'cred_moved'")[0]["credential_enc"] is not None
    register(gateway, stubs, "cred_moved", "echo")                         # new URL: dropped
    assert sql("SELECT credential_enc FROM tools WHERE name = 'cred_moved'")[0]["credential_enc"] is None


def test_only_an_admin_can_set_a_credential_and_only_on_a_known_tool(gateway, stubs):
    register(gateway, stubs, "cred_guarded", "whoami")
    for headers in ({}, {"X-Admin-Token": "wrong"}):
        response = set_credential(gateway, "cred_guarded", OLD, headers)
        assert (response.status_code, response.json()["error"]["code"]) == (401, "admin_only")
    assert sql("SELECT credential_enc FROM tools WHERE name = 'cred_guarded'")[0]["credential_enc"] is None
    unknown = set_credential(gateway, "no_such_tool", OLD)
    assert (unknown.status_code, unknown.json()["error"]["code"]) == (404, "unknown_tool")


def test_a_credential_that_is_too_short_or_could_be_escaped_is_refused_without_being_repeated(gateway, stubs):
    register(gateway, stubs, "cred_shape", "whoami")
    for bad in ("", "sk-too-short", "sk with space 0123456789", "sk-line\nbreak-0123456789", "sk-é-0123456789abc",
                'sk-quote"0123456789abc', "sk-back\\slash-0123456789", "x" * 4097):
        response = set_credential(gateway, "cred_shape", bad)
        assert (response.status_code, response.json()["error"]["code"]) == (400, "bad_credential")
        if bad:
            assert bad not in response.text


def test_a_tool_without_a_credential_gets_no_authorization_header(gateway, stubs):
    register(gateway, stubs, "cred_none", "whoami")
    response = call(gateway.url, new_agent(gateway, "cred_none"), "cred_none", {})
    assert response.json()["result"] == {"authorization": None}
    assert stub_stats(stubs, "whoami", response.json()["call_id"])["authorizations"] == [None]


def test_a_credential_the_gateway_cannot_decrypt_fails_the_call_and_the_tool_is_never_called(gateway, stubs):
    register(gateway, stubs, "cred_broken", "whoami")
    sql("UPDATE tools SET credential_enc = $1 WHERE name = 'cred_broken'", credentials.encrypt(b"other-key", "sk-x"))
    response = call(gateway.url, new_agent(gateway, "cred_broken"), "cred_broken", {})
    assert (response.status_code, response.json()["error"]["code"]) == (502, "credential_unreadable")
    assert stub_stats(stubs, "whoami", response.json()["call_id"])["attempts"] == 0
