"""Feature 10: human approval for destructive tools. Brief check 18: self-approval is refused, a call nobody
approves expires and ends rejected, and both are audited. Then approve, reject and read-back end to end."""
import asyncio
import json
import time
import uuid

import httpx
import pytest

from conftest import ADMIN, SEED_TOOLS, call, new_agent, sql, start_gateway, stub_stats, verify, wait_for

TOOL = "t_destructive"
HUMAN = "human-reviewer"


@pytest.fixture(scope="module", autouse=True)
def destructive_tool(gateway, stubs):
    seed = SEED_TOOLS["destructive"]
    httpx.post(f"{gateway.url}/tools", headers=ADMIN, json={
        "name": TOOL, "url": f"{stubs.url}/destructive", "input_schema": seed["input_schema"], "risk": seed["risk"],
    }).raise_for_status()


def decide(gateway_url: str, call_id: str, decision: str, approver: str) -> httpx.Response:
    return httpx.post(f"{gateway_url}/calls/{call_id}/{decision}", headers={**ADMIN, "X-Approver-Id": approver})


def read(gateway_url: str, agent: str, call_id: str) -> httpx.Response:
    return httpx.get(f"{gateway_url}/calls/{call_id}", headers={"X-Agent-Id": agent})


def audit_rows(call_id: str) -> list[tuple[str, dict]]:
    rows = sql("SELECT event, body FROM audit WHERE call_id = $1 ORDER BY seq", call_id)
    return [(row["event"], json.loads(row["body"])) for row in rows]


def events(call_id: str) -> list[str]:
    return [event for event, _ in audit_rows(call_id)]


# --- Brief check 18 -------------------------------------------------------------------------------------

def test_the_agent_that_made_a_call_cannot_approve_it_and_the_refusal_is_audited(gateway, stubs):  # check 18
    agent = new_agent(gateway, TOOL)
    pending = call(gateway.url, agent, TOOL, {"record_id": "rec-1"})
    call_id = pending.json()["call_id"]

    refused = decide(gateway.url, call_id, "approve", approver=agent)

    assert (pending.status_code, pending.json()) == (202, {"call_id": call_id, "state": "pending_approval"})
    assert (refused.status_code, refused.json()["error"]["code"]) == (403, "self_approval")
    assert audit_rows(call_id) == [("approval_refused_self", {"approver_id": agent, "decision": "approve"})]
    assert read(gateway.url, agent, call_id).content == pending.content       # still waiting for a person
    assert stub_stats(stubs, "destructive", call_id)["attempts"] == 0


def test_a_call_nobody_approves_in_time_ends_rejected_and_audited(gateway, stubs):  # check 18
    short = start_gateway(APPROVAL_TTL_S="1")
    try:
        agent = new_agent(gateway, TOOL)
        call_id = call(short.url, agent, TOOL, {"record_id": "rec-2"}).json()["call_id"]
        wait_for(lambda: read(gateway.url, agent, call_id).status_code == 403)
        late = decide(short.url, call_id, "approve", approver=HUMAN)
    finally:
        short.kill()

    expired = read(gateway.url, agent, call_id).json()
    assert (expired["state"], expired["error"]["code"]) == ("rejected", "approval_expired")
    assert late.status_code == 409                          # an expired call can't be approved any more
    assert events(call_id) == ["call_expired"]              # expired once, by whichever got there first
    assert stub_stats(stubs, "destructive", call_id)["attempts"] == 0
    assert verify(gateway)["ok"] is True


# --- Approve, reject, read back -----------------------------------------------------------------------

def test_an_approved_call_runs_once_and_the_agent_reads_its_result(gateway, stubs):
    agent, key = new_agent(gateway, TOOL), uuid.uuid4().hex
    started = time.monotonic()
    first = call(gateway.url, agent, TOOL, {"record_id": "rec-3"}, key=key)
    duplicate = call(gateway.url, agent, TOOL, {"record_id": "rec-3"}, key=key)
    answered_in = time.monotonic() - started
    call_id = first.json()["call_id"]
    time.sleep(0.6)                                         # three recovery-loop passes: it must not run
    attempts_before_approval = stub_stats(stubs, "destructive", call_id)["attempts"]

    approved = decide(gateway.url, call_id, "approve", approver=HUMAN)
    wait_for(lambda: read(gateway.url, agent, call_id).status_code == 200)
    result = read(gateway.url, agent, call_id)
    replay = call(gateway.url, agent, TOOL, {"record_id": "rec-3"}, key=key)

    assert first.status_code == duplicate.status_code == 202 and first.content == duplicate.content
    assert answered_in < 2                                  # the duplicate didn't wait for a person
    assert attempts_before_approval == 0
    assert approved.json() == {"call_id": call_id, "state": "pending"}
    assert (result.json()["state"], result.json()["result"]) == ("succeeded", {"deleted": "rec-3"})
    assert (replay.status_code, replay.content) == (200, result.content)
    stats = stub_stats(stubs, "destructive", call_id)
    assert (stats["attempts"], stats["effects"]) == (1, 1)
    assert audit_rows(call_id)[0] == ("call_approved", {"approver_id": HUMAN, "decision": "approve"})
    assert events(call_id) == ["call_approved", "call_succeeded"]


def test_a_rejected_call_never_runs_and_the_agent_gets_the_rejection(gateway, stubs):
    agent, key = new_agent(gateway, TOOL), uuid.uuid4().hex
    call_id = call(gateway.url, agent, TOOL, {"record_id": "rec-4"}, key=key).json()["call_id"]

    rejected = decide(gateway.url, call_id, "reject", approver=HUMAN)
    reply = read(gateway.url, agent, call_id)
    replay = call(gateway.url, agent, TOOL, {"record_id": "rec-4"}, key=key)

    assert rejected.json() == {"call_id": call_id, "state": "rejected"}
    assert (reply.status_code, reply.json()["error"]["code"]) == (403, "approval_rejected")
    assert replay.content == reply.content
    [(event, body)] = audit_rows(call_id)
    assert (event, body["approver_id"], body["decision"], body["input"]) == (
        "call_rejected", HUMAN, "reject", {"record_id": "rec-4"})
    assert stub_stats(stubs, "destructive", call_id)["attempts"] == 0


def test_a_call_is_decided_once_even_when_approvers_race(gateway, stubs):
    agent = new_agent(gateway, TOOL)
    call_id = call(gateway.url, agent, TOOL, {"record_id": "rec-5"}).json()["call_id"]

    async def approve_at_once() -> list[httpx.Response]:
        async with httpx.AsyncClient(timeout=30) as client:
            return await asyncio.gather(*(
                client.post(f"{gateway.url}/calls/{call_id}/approve", headers={**ADMIN, "X-Approver-Id": f"human-{n}"})
                for n in range(5)))
    approvals = asyncio.run(approve_at_once())
    wait_for(lambda: read(gateway.url, agent, call_id).status_code == 200)
    again = decide(gateway.url, call_id, "approve", approver=HUMAN)
    reject_after = decide(gateway.url, call_id, "reject", approver=HUMAN)

    assert sorted(r.status_code for r in approvals) == [200, 409, 409, 409, 409]
    assert (again.status_code, again.json()["error"]["code"]) == (409, "not_pending_approval")
    assert reject_after.status_code == 409
    assert stub_stats(stubs, "destructive", call_id)["attempts"] == 1
    assert events(call_id) == ["call_approved", "call_succeeded"]


def test_only_the_agent_that_made_a_call_can_read_it(gateway):
    owner, other = new_agent(gateway, TOOL), new_agent(gateway, TOOL)
    call_id = call(gateway.url, owner, TOOL, {"record_id": "rec-6"}).json()["call_id"]

    by_other = read(gateway.url, other, call_id)
    made_up = read(gateway.url, other, str(uuid.uuid4()))

    assert read(gateway.url, owner, call_id).status_code == 202
    assert by_other.status_code == made_up.status_code == 404
    assert by_other.content == made_up.content              # nothing tells a real ID from a made-up one


def test_deciding_needs_the_admin_token_and_an_approver_id(gateway):
    agent = new_agent(gateway, TOOL)
    call_id = call(gateway.url, agent, TOOL, {"record_id": "rec-7"}).json()["call_id"]
    url = f"{gateway.url}/calls/{call_id}/approve"

    no_token = httpx.post(url, headers={"X-Approver-Id": HUMAN})
    no_approver = httpx.post(url, headers=ADMIN)
    unknown_call = decide(gateway.url, str(uuid.uuid4()), "approve", approver=HUMAN)

    assert (no_token.status_code, no_approver.status_code, unknown_call.status_code) == (401, 400, 404)
    assert read(gateway.url, agent, call_id).json()["state"] == "pending_approval"
    assert events(call_id) == []


def test_a_tool_risk_must_be_read_write_or_destructive(gateway, stubs):
    response = httpx.post(f"{gateway.url}/tools", headers=ADMIN, json={
        "name": "t_risky", "url": f"{stubs.url}/echo", "input_schema": {"type": "object"}, "risk": "dangerous"})
    assert (response.status_code, response.json()["error"]["code"]) == (400, "bad_request")


# --- From the review ----------------------------------------------------------------------------------

def test_an_approved_destructive_call_is_never_retried(gateway, stubs):
    """One approval allows at most one request: a failing destructive tool isn't tried again."""
    httpx.post(f"{gateway.url}/tools", headers=ADMIN, json={
        "name": "t_destructive_flaky", "url": f"{stubs.url}/flaky", "risk": "destructive",
        "input_schema": SEED_TOOLS["flaky"]["input_schema"]}).raise_for_status()
    agent = new_agent(gateway, "t_destructive_flaky")
    call_id = call(gateway.url, agent, "t_destructive_flaky", {"always_fail": True}).json()["call_id"]

    assert decide(gateway.url, call_id, "approve", HUMAN).status_code == 200
    final = wait_for(lambda: (r := read(gateway.url, agent, call_id)).status_code != 202 and r)

    assert (final.status_code, final.json()["attempts"]) == (502, 1)
    assert stub_stats(stubs, "flaky", call_id)["attempts"] == 1


def test_registering_a_destructive_tool_again_without_risk_keeps_its_approval_step(gateway, stubs):
    seed = SEED_TOOLS["destructive"]
    httpx.post(f"{gateway.url}/tools", headers=ADMIN, json={      # no "risk" this time
        "name": TOOL, "url": f"{stubs.url}/destructive", "input_schema": seed["input_schema"]}).raise_for_status()
    response = call(gateway.url, new_agent(gateway, TOOL), TOOL, {"record_id": "r-kept"})
    assert (response.status_code, response.json()["state"]) == (202, "pending_approval")


def test_a_rejected_call_is_audited_with_its_masked_input(gateway):
    agent = new_agent(gateway, TOOL)
    call_id = call(gateway.url, agent, TOOL, {"record_id": "owner jane@example.com"}).json()["call_id"]
    assert decide(gateway.url, call_id, "reject", HUMAN).status_code == 200
    rejected = dict(audit_rows(call_id))["call_rejected"]
    assert rejected["input"] == {"record_id": "owner [email]"} and rejected["created_at"]
