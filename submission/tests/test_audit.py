"""Feature 6: tamper-evident audit log. Brief checks 6, 7 and 20.
Each tamper test puts the rows back afterwards, so the chain is whole again for whatever runs next."""
import contextlib
import json

from conftest import call, call_many, new_agent, sql, start_gateway, verify

COLUMNS = ("seq", "ts_us", "event", "agent_id", "tool", "call_id", "body", "prev_mac", "mac")


def put_back(rows) -> None:
    for row in rows:
        sql(f"INSERT INTO audit ({', '.join(COLUMNS)}) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9)",
            *(row[column] for column in COLUMNS))


@contextlib.contextmanager
def deleted(where: str, *args):
    rows = sql(f"SELECT * FROM audit WHERE {where} ORDER BY seq", *args)
    sql(f"DELETE FROM audit WHERE {where}", *args)
    try:
        yield [row["seq"] for row in rows]
    finally:
        put_back(rows)


@contextlib.contextmanager
def edited(seq: int, column: str, value: str):
    original = sql(f"SELECT {column} FROM audit WHERE seq = $1", seq)[0][column]
    sql(f"UPDATE audit SET {column} = $2 WHERE seq = $1", seq, value)
    try:
        yield
    finally:
        sql(f"UPDATE audit SET {column} = $2 WHERE seq = $1", seq, original)


def a_few_records(gateway) -> int:
    """Make some records and return the seq of one in the middle."""
    agent = new_agent(gateway, "t_echo")
    for _ in range(3):
        call(gateway.url, agent, "t_echo", {"text": "x"})
    return sql("SELECT max(seq) - 1 AS seq FROM audit")[0]["seq"]


def test_each_call_records_who_what_input_outcome_times_and_attempts(gateway):
    response = call(gateway.url, new_agent(gateway, "t_echo"), "t_echo", {"text": "audit me"})

    row = sql("SELECT event, tool, body FROM audit WHERE call_id = $1", response.json()["call_id"])[0]
    body = json.loads(row["body"])
    assert (row["event"], row["tool"]) == ("call_succeeded", "t_echo")
    assert body["input"] == {"text": "audit me"} and body["attempts"] == 1
    assert body["outcome"]["state"] == "succeeded" and "result" not in body["outcome"]   # results may hold personal data
    assert body["created_at"] and body["finished_at"]


def test_two_gateways_writing_at_once_never_fork_the_chain(gateway):
    agents, second = [new_agent(gateway, "t_echo") for _ in range(4)], start_gateway()
    try:
        call_many([(url, agents[i % 4], "t_echo", {"text": "x"}, None)
                   for i, url in enumerate([gateway.url, second.url] * 20)])
    finally:
        second.kill()
    assert verify(gateway)["ok"] is True


def test_an_edited_record_is_reported(gateway):  # check 6
    seq = a_few_records(gateway)
    with edited(seq, "body", '{"tampered":true}'):
        assert verify(gateway) == {"ok": False, "seq": seq, "reason": "record_edited"}
    with edited(seq, "mac", "é" * 64):              # non-ASCII must be reported too, not crash
        assert verify(gateway) == {"ok": False, "seq": seq, "reason": "record_edited"}
    assert verify(gateway)["ok"] is True


def test_a_deleted_middle_record_is_reported(gateway):  # check 7
    seq = a_few_records(gateway)
    with deleted("seq = $1", seq):
        assert verify(gateway) == {"ok": False, "seq": seq, "reason": "record_missing"}
    assert verify(gateway)["ok"] is True


def test_deleted_newest_records_are_reported(gateway):  # check 20
    a_few_records(gateway)
    newest = sql("SELECT max(seq) AS seq FROM audit")[0]["seq"]
    with deleted("seq > $1", newest - 3) as seqs:
        assert verify(gateway) == {"ok": False, "seq": seqs[0], "reason": "newest_records_missing",
                                   "missing_through": newest}
    assert verify(gateway)["ok"] is True


def test_wiping_the_whole_log_is_reported_even_after_a_restart(gateway):
    a_few_records(gateway)
    head = sql("SELECT * FROM audit_head")[0]
    with deleted("true"):
        sql("DELETE FROM audit_head")
        restarted = start_gateway()                   # must not quietly start a new, empty chain
        try:
            assert verify(restarted) == {"ok": False, "seq": None, "reason": "head_missing"}
        finally:
            restarted.kill()
            sql("INSERT INTO audit_head (id, seq, mac, sig) VALUES (1, $1, $2, $3)", head["seq"], head["mac"], head["sig"])
    assert verify(gateway)["ok"] is True
