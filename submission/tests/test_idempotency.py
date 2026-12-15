"""Feature 3: idempotency. Brief check 2: a duplicate during and after the call gets the
original reply, and the tool runs once."""
import asyncio
import uuid

import httpx

from conftest import call, call_many, new_agent, stub_stats


def test_duplicates_during_and_after_get_the_identical_reply_and_the_tool_runs_once(gateway, stubs):  # check 2
    agent, key = new_agent(gateway, "t_slow"), uuid.uuid4().hex

    async def first_and_duplicate_while_running():
        async with httpx.AsyncClient(timeout=60) as client:
            def send():
                return client.post(f"{gateway.url}/tools/t_slow/calls", json={"input": {"delay_ms": 1000}},
                                   headers={"X-Agent-Id": agent, "Idempotency-Key": key})
            first = asyncio.create_task(send())
            await asyncio.sleep(0.3)                    # the first call is now at the tool
            return await first, await send()

    first, during = asyncio.run(first_and_duplicate_while_running())
    after = call(gateway.url, agent, "t_slow", {"delay_ms": 1000}, key=key)

    assert first.status_code == during.status_code == after.status_code == 200
    assert first.content == during.content == after.content
    stats = stub_stats(stubs, "slow", first.json()["call_id"])
    assert (stats["attempts"], stats["effects"]) == (1, 1)


def test_many_simultaneous_first_requests_with_one_key_run_once(gateway, stubs):
    agent, key = new_agent(gateway, "t_echo"), uuid.uuid4().hex

    responses = call_many([(gateway.url, agent, "t_echo", {"text": "same"}, key)] * 8)

    assert {r.status_code for r in responses} == {200}
    assert len({r.content for r in responses}) == 1
    assert stub_stats(stubs, "echo", responses[0].json()["call_id"])["attempts"] == 1


def test_the_same_key_with_different_input_is_refused_and_not_run(gateway, stubs):
    agent, key = new_agent(gateway, "t_echo"), uuid.uuid4().hex
    original = call(gateway.url, agent, "t_echo", {"text": "a"}, key=key)

    reused = call(gateway.url, agent, "t_echo", {"text": "b"}, key=key)

    assert reused.status_code == 422
    assert reused.json()["error"]["code"] == "idempotency_key_reused"
    assert stub_stats(stubs, "echo", original.json()["call_id"])["attempts"] == 1


def test_the_same_key_on_another_tool_is_refused(gateway):
    agent, key = new_agent(gateway, "t_echo", "t_pii"), uuid.uuid4().hex
    assert call(gateway.url, agent, "t_echo", {"text": "a"}, key=key).status_code == 200
    reused = call(gateway.url, agent, "t_pii", {"customer_id": "C-1"}, key=key)
    assert (reused.status_code, reused.json()["error"]["code"]) == (422, "idempotency_key_reused")


def test_keys_belong_to_one_agent(gateway):
    key = uuid.uuid4().hex
    first = call(gateway.url, new_agent(gateway, "t_echo"), "t_echo", {"text": "a"}, key=key)
    second = call(gateway.url, new_agent(gateway, "t_echo"), "t_echo", {"text": "a"}, key=key)
    assert first.status_code == second.status_code == 200
    assert first.json()["call_id"] != second.json()["call_id"]


def test_a_call_without_a_key_is_400(gateway):
    agent = new_agent(gateway, "t_echo")
    response = httpx.post(f"{gateway.url}/tools/t_echo/calls", json={"input": {"text": "a"}},
                          headers={"X-Agent-Id": agent})
    assert response.status_code == 400
