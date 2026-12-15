"""Feature 4: retries with exponential backoff, and timeouts. Brief checks 3 and 4.
Test settings: MAX_ATTEMPTS=3, BACKOFF_BASE_MS=100, so the waits are 100 ms then 200 ms."""
import asyncio
import time

import httpx

from conftest import call, call_many, new_agent, sql, stub_stats


def test_retries_with_growing_waits_then_succeeds(gateway, stubs):
    response = call(gateway.url, new_agent(gateway, "t_flaky"), "t_flaky", {"fail_first": 2})

    assert (response.status_code, response.json()["attempts"]) == (200, 3)
    times = stub_stats(stubs, "flaky", response.json()["call_id"])["times"]
    first_wait, second_wait = times[1] - times[0], times[2] - times[1]
    assert first_wait >= 0.09 and second_wait >= 0.19      # a few ms of slack for timer granularity
    assert second_wait > first_wait


def test_gives_up_after_max_attempts_and_tells_the_agent(gateway, stubs):
    response = call(gateway.url, new_agent(gateway, "t_flaky"), "t_flaky", {"always_fail": True})

    body = response.json()
    assert (response.status_code, body["state"], body["attempts"], body["error"]["code"]) == (502, "failed", 3, "tool_error")
    assert stub_stats(stubs, "flaky", body["call_id"])["attempts"] == 3


def test_a_4xx_from_the_tool_is_not_retried(gateway, stubs):
    response = call(gateway.url, new_agent(gateway, "t_flaky"), "t_flaky", {"reject": True})

    body = response.json()
    assert (response.status_code, body["attempts"], body["error"]["code"]) == (502, 1, "tool_rejected")
    assert stub_stats(stubs, "flaky", body["call_id"])["attempts"] == 1


def test_connection_errors_are_retried(gateway):
    response = call(gateway.url, new_agent(gateway, "t_down"), "t_down", {"text": "x"})
    assert (response.status_code, response.json()["attempts"], response.json()["error"]["code"]) == (502, 3, "connection_error")


def test_a_timeout_fires_and_the_gateway_keeps_answering(gateway):  # check 4
    agent = new_agent(gateway, "t_slow_short", "t_echo")

    async def slow_call_with_a_quick_one_alongside():
        async with httpx.AsyncClient(timeout=60) as client:
            headers = {"X-Agent-Id": agent}
            slow = asyncio.create_task(client.post(f"{gateway.url}/tools/t_slow_short/calls",
                                                   json={"input": {"delay_ms": 5000}},
                                                   headers={**headers, "Idempotency-Key": "slow-" + agent}))
            await asyncio.sleep(0.2)
            started = time.monotonic()
            quick = await client.post(f"{gateway.url}/tools/t_echo/calls", json={"input": {"text": "hi"}},
                                      headers={**headers, "Idempotency-Key": "quick-" + agent})
            quick_seconds = time.monotonic() - started      # before awaiting the slow call, not after
            return await slow, quick, quick_seconds

    slow, quick, quick_seconds = asyncio.run(slow_call_with_a_quick_one_alongside())

    assert quick.status_code == 200 and quick_seconds < 1
    assert (slow.status_code, slow.json()["error"]["code"], slow.json()["attempts"]) == (502, "timeout", 3)


def test_every_flaky_call_ends_succeeded_or_failed(gateway):  # check 3
    agents = [new_agent(gateway, "t_flaky") for _ in range(3)]

    responses = call_many([(gateway.url, agents[i % 3], "t_flaky", {}, None) for i in range(30)])

    assert {r.json()["state"] for r in responses} <= {"succeeded", "failed"}
    assert any(r.json()["attempts"] > 1 for r in responses)        # ~30% failures: retries did happen
    unfinished = sql("SELECT count(*) AS n FROM calls WHERE agent_id = ANY($1) AND state NOT IN ('succeeded', 'failed')",
                     agents)
    assert unfinished[0]["n"] == 0
