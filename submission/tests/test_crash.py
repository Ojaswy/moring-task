"""Feature 5: crash safety. Brief check 5: kill the gateway partway through a call and restart it;
the call reaches a final state and the tool never runs twice. Each test kills a real gateway process."""
import threading
import uuid

import httpx

from conftest import call, new_agent, sql, start_gateway, stub_stats, verify, wait_for


def call_in_background(gateway_url: str, agent: str, tool: str, tool_input: dict, key: str) -> threading.Thread:
    def go():
        try:
            call(gateway_url, agent, tool, tool_input, key=key)
        except httpx.TransportError:
            pass                                        # the gateway dies before it answers
    thread = threading.Thread(target=go)
    thread.start()
    return thread


def the_call_id(agent: str) -> str:
    return wait_for(lambda: [str(row["id"]) for row in sql("SELECT id FROM calls WHERE agent_id = $1", agent)])[0]


def test_a_call_in_flight_during_a_crash_ends_interrupted_and_is_never_resent(gateway, stubs):  # check 5
    agent, key = new_agent(gateway, "t_slow"), uuid.uuid4().hex
    doomed = start_gateway()
    caller = call_in_background(doomed.url, agent, "t_slow", {"delay_ms": 1500}, key)
    call_id = the_call_id(agent)
    wait_for(lambda: stub_stats(stubs, "slow", call_id)["attempts"] == 1)   # the tool has the request
    doomed.kill()
    caller.join()

    restarted = start_gateway()
    try:
        retry = call(restarted.url, agent, "t_slow", {"delay_ms": 1500}, key=key)   # the agent retries its key
    finally:
        restarted.kill()

    assert retry.status_code == 502
    assert (retry.json()["error"]["code"], retry.json()["attempts"]) == ("interrupted", 1)
    assert stub_stats(stubs, "slow", call_id)["attempts"] == 1
    assert [row["event"] for row in sql("SELECT event FROM audit WHERE call_id = $1", call_id)] == ["call_failed"]
    assert verify(gateway)["ok"] is True


def test_a_crash_during_the_wait_between_retries_resumes_and_runs_once(gateway, stubs):
    """Killed while waiting to retry, the call is `pending`: no request is out, so running it is safe."""
    agent, key = new_agent(gateway, "t_flaky"), uuid.uuid4().hex
    doomed = start_gateway(BACKOFF_BASE_MS="3000")                 # a long wait, to crash inside it
    caller = call_in_background(doomed.url, agent, "t_flaky", {"fail_first": 1}, key)
    call_id = the_call_id(agent)
    wait_for(lambda: sql("SELECT state FROM calls WHERE id = $1", uuid.UUID(call_id))[0]["state"] == "pending")
    doomed.kill()
    caller.join()

    restarted = start_gateway()
    try:
        response = call(restarted.url, agent, "t_flaky", {"fail_first": 1}, key=key)
    finally:
        restarted.kill()

    assert (response.status_code, response.json()["attempts"]) == (200, 2)
    stats = stub_stats(stubs, "flaky", call_id)
    assert (stats["attempts"], stats["effects"]) == (2, 1)        # one failure, one success, nothing extra
