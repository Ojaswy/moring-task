"""Feature 2: permissions and the rate limit (10 per minute per agent per tool). Brief checks 1 and 9."""
import uuid

from conftest import call, call_many, new_agent, sql, start_gateway, stub_stats


def test_a_tool_the_agent_may_not_use_is_403_and_audited(gateway):  # check 9
    agent = new_agent(gateway, "t_echo")
    assert call(gateway.url, agent, "t_pii", {}).status_code == 403
    assert [row["event"] for row in sql("SELECT event FROM audit WHERE agent_id = $1", agent)] == ["call_forbidden"]


def test_an_unknown_tool_looks_the_same_as_a_forbidden_one(gateway):
    agent = new_agent(gateway, "t_echo")
    assert call(gateway.url, agent, "no_such_tool", {}).status_code == 403
    assert sql("SELECT count(*) AS n FROM audit WHERE agent_id = $1", agent)[0]["n"] == 0  # junk isn't audited


def test_exactly_10_of_50_simultaneous_calls_get_through_even_across_two_gateways(gateway, stubs):  # check 1
    agent, second = new_agent(gateway, "t_echo"), start_gateway()
    before = stub_stats(stubs, "echo")["attempts"]
    try:
        responses = call_many([(url, agent, "t_echo", {"text": "hi"}, None) for url in [gateway.url, second.url] * 25])
    finally:
        second.kill()

    codes = [response.status_code for response in responses]
    assert (codes.count(200), codes.count(429)) == (10, 40)
    assert all(int(r.headers["Retry-After"]) >= 1 for r in responses if r.status_code == 429)
    assert stub_stats(stubs, "echo")["attempts"] - before == 10


def test_replays_cost_no_quota(gateway):
    agent = new_agent(gateway, "t_echo")
    keys = [uuid.uuid4().hex for _ in range(10)]
    for key in keys:
        assert call(gateway.url, agent, "t_echo", {"text": "x"}, key=key).status_code == 200

    assert call(gateway.url, agent, "t_echo", {"text": "x"}, key=keys[0]).status_code == 200  # replay
    assert call(gateway.url, agent, "t_echo", {"text": "x"}).status_code == 429               # new call


def test_the_limit_still_holds_after_a_restart(gateway):
    agent = new_agent(gateway, "t_echo")
    first = start_gateway()
    for _ in range(10):
        assert call(first.url, agent, "t_echo", {"text": "x"}).status_code == 200
    first.kill()

    second = start_gateway()
    try:
        assert call(second.url, agent, "t_echo", {"text": "x"}).status_code == 429
    finally:
        second.kill()
