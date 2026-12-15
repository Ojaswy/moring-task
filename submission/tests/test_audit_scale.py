"""Feature 12: audit log at scale. Brief check 21, plus filters, access, bad parameters and fast verification.
Each tamper test puts the rows back afterwards, as in test_audit.py."""
import threading
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from conftest import ADMIN, call, call_many, new_agent, sql, verify
from test_audit import a_few_records, deleted, edited


def audit_page(gateway, **params) -> dict:
    response = httpx.get(f"{gateway.url}/audit", params=params, headers=ADMIN)
    assert response.status_code == 200, response.text
    return response.json()


def verify_fast(gateway) -> dict:
    return httpx.get(f"{gateway.url}/audit/verify", params={"mode": "fast"}).json()


def checkpoint() -> int:
    return sql("SELECT seq FROM audit_checkpoint")[0]["seq"]


def iso(ts_us: int, tz: timezone = timezone.utc) -> str:
    return (datetime(1970, 1, 1, tzinfo=timezone.utc) + timedelta(microseconds=ts_us)).astimezone(tz).isoformat()


def test_paging_while_calls_are_written_skips_and_repeats_nothing(gateway):  # check 21
    agents = [new_agent(gateway, "t_echo") for _ in range(6)]
    writing = threading.Event()
    writing.set()

    def write_calls() -> None:                           # 12 at once, so writers race for the next seq
        try:
            for _ in range(5):                           # 10 calls per agent: the test rate limit
                call_many([(gateway.url, agent, "t_echo", {"text": "x"}, None) for agent in agents * 2])
        finally:
            writing.clear()

    writer = threading.Thread(target=write_calls)
    writer.start()
    seen, pages_while_writing = [], 0
    while True:
        was_writing = writing.is_set()                   # read first: the final page starts after the last write
        page = audit_page(gateway, after=seen[-1] if seen else 0, limit=7)
        seen += [record["seq"] for record in page["records"]]
        pages_while_writing += was_writing
        if not was_writing and page["next_after"] is None:
            break
    writer.join()

    assert pages_while_writing > 1
    assert seen == sorted(set(seen))                     # in seq order, none twice
    assert seen == [row["seq"] for row in sql("SELECT seq FROM audit WHERE seq <= $1 ORDER BY seq", seen[-1])]
    written = {row["seq"] for row in sql("SELECT seq FROM audit WHERE agent_id = ANY($1::text[])", agents)}
    assert len(written) == 60 and written <= set(seen)


def test_agent_tool_and_time_filters(gateway):
    agent, other = new_agent(gateway, "t_echo"), new_agent(gateway, "t_echo")
    for _ in range(3):
        call(gateway.url, agent, "t_echo", {"text": "x"})
    call(gateway.url, agent, "t_flaky", {})              # not allowed: audited as call_forbidden
    call(gateway.url, other, "t_echo", {"text": "x"})

    mine = audit_page(gateway, agent=agent)["records"]
    assert [(r["agent_id"], r["tool"]) for r in mine] == [(agent, "t_echo")] * 3 + [(agent, "t_flaky")]
    assert [r["event"] for r in audit_page(gateway, agent=agent, tool="t_flaky")["records"]] == ["call_forbidden"]
    assert {r["tool"] for r in audit_page(gateway, tool="t_flaky", limit=1000)["records"]} == {"t_flaky"}

    second, third = mine[1]["ts_us"], mine[2]["ts_us"]   # since is inclusive, until exclusive, any time zone
    india = timezone(timedelta(hours=5, minutes=30))
    assert audit_page(gateway, agent=agent, since=iso(second), until=iso(third, india))["records"] == [mine[1]]
    assert audit_page(gateway, agent=agent, since=iso(third))["records"] == mine[2:]

    first_page = audit_page(gateway, agent=agent, limit=3)
    assert first_page == {"records": mine[:3], "next_after": mine[2]["seq"]}
    assert audit_page(gateway, agent=agent, after=mine[2]["seq"], limit=3) == {"records": mine[3:], "next_after": None}


def test_only_admins_can_read_the_audit_log(gateway):
    for headers in ({}, {"X-Admin-Token": "wrong"}, {"X-Agent-Id": "agent-1"}):
        response = httpx.get(f"{gateway.url}/audit", headers=headers)
        assert response.status_code == 401 and response.json()["error"]["code"] == "admin_only"


@pytest.mark.parametrize("path, params", [
    ("/audit", {"limit": "0"}), ("/audit", {"limit": "1001"}), ("/audit", {"limit": "ten"}),
    ("/audit", {"after": "-1"}), ("/audit", {"after": "1.5"}),
    ("/audit", {"since": "yesterday"}), ("/audit", {"since": "2026-01-01T00:00:00"}),   # no time zone: ambiguous
    ("/audit", {"since": "2026-01-02T00:00:00Z", "until": "2026-01-01T00:00:00Z"}),
    ("/audit", {"agent": ""}), ("/audit", {"agent": "has space"}), ("/audit", {"tool": "a/b"}),
    ("/audit", {"agnet": "typo"}),                       # a misspelt filter must not return everything
    ("/audit/verify", {"mode": "quick"}),
])
def test_bad_parameters_get_400(gateway, path, params):
    response = httpx.get(f"{gateway.url}{path}", params=params, headers=ADMIN)
    assert response.status_code == 400 and response.json()["error"]["code"] == "bad_request"


def test_a_full_verify_advances_the_checkpoint_and_fast_verify_reads_only_newer_records(gateway):
    a_few_records(gateway)
    full = verify(gateway)
    assert full["ok"] and full["checked"] == full["records"] and checkpoint() == full["records"]
    a_few_records(gateway)
    fast = verify_fast(gateway)
    assert fast["ok"] and fast["checked"] == fast["records"] - full["records"] >= 3
    assert checkpoint() == full["records"]               # fast mode never moves it
    again = verify(gateway)
    assert again["ok"] and checkpoint() == again["records"] >= fast["records"]


def test_fast_verify_reports_edits_and_deletions_after_the_checkpoint(gateway):
    a_few_records(gateway)
    assert verify(gateway)["ok"]
    seq = a_few_records(gateway)                         # newer than the checkpoint
    with edited(seq, "body", '{"tampered":true}'):
        assert verify_fast(gateway) == {"ok": False, "seq": seq, "reason": "record_edited"}
    with deleted("seq = $1", seq):
        assert verify_fast(gateway) == {"ok": False, "seq": seq, "reason": "record_missing"}
    at = checkpoint()                                    # the checkpoint's own record is checked too
    with edited(at, "body", '{"tampered":true}'):
        assert verify_fast(gateway) == {"ok": False, "seq": at, "reason": "record_edited"}
    assert verify_fast(gateway)["ok"] is True


def test_fast_verify_cannot_see_edits_before_the_checkpoint(gateway):
    seq = a_few_records(gateway)
    assert verify(gateway)["ok"] and checkpoint() > seq
    with edited(seq, "body", '{"tampered":true}'):
        assert verify_fast(gateway)["ok"] is True        # the documented blind spot...
        assert verify(gateway) == {"ok": False, "seq": seq, "reason": "record_edited"}  # ...a full verify covers


def test_a_forged_checkpoint_is_reported_and_a_full_verify_replaces_it(gateway):
    a_few_records(gateway)
    assert verify(gateway)["ok"]
    a_few_records(gateway)
    sql("UPDATE audit_checkpoint SET (seq, mac, sig) = (SELECT seq, mac, sig FROM audit_head)")  # a head signature
    assert verify_fast(gateway) == {"ok": False, "seq": None, "reason": "checkpoint_signature_invalid"}
    assert verify(gateway)["ok"] and verify_fast(gateway)["ok"]


def test_a_full_verify_catches_a_head_rolled_back_behind_the_checkpoint(gateway):
    """Delete the newest records and set the head back to an older, genuinely signed copy: the chain
    itself still checks out, but the checkpoint is ahead of the head, so the default verify reports it."""
    from conftest import TEST_SETTINGS
    from gateway.audit import head_sig
    a_few_records(gateway)
    assert verify(gateway)["ok"] is True                       # sets the checkpoint at the current head
    head = sql("SELECT seq, mac, sig FROM audit_head")[0]
    older = sql("SELECT seq, mac FROM audit WHERE seq = $1", head["seq"] - 2)[0]
    with deleted("seq > $1", older["seq"]):
        sql("UPDATE audit_head SET seq = $1, mac = $2, sig = $3", older["seq"], older["mac"],
            head_sig(TEST_SETTINGS["AUDIT_KEY"].encode(), older["seq"], older["mac"]))
        try:
            result = verify(gateway)
        finally:
            sql("UPDATE audit_head SET seq = $1, mac = $2, sig = $3", head["seq"], head["mac"], head["sig"])
    assert result == {"ok": False, "seq": older["seq"] + 1, "reason": "newest_records_missing",
                      "missing_through": head["seq"]}
    assert verify(gateway)["ok"] is True
