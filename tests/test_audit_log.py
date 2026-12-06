"""Tests app/audit_log.py - the small, named-events-only admin log, no HTTP involved."""

from __future__ import annotations

from app import audit_log


def test_record_and_recent_round_trip():
    audit_log.record("login_success", "alice")
    audit_log.record("user_created", "admin", "created user bob")

    events = audit_log.recent()
    assert [e["event"] for e in events] == [
        "user_created",
        "login_success",
    ]  # newest first
    assert events[0]["username"] == "admin"
    assert events[0]["detail"] == "created user bob"
    assert events[1]["detail"] == ""
    assert isinstance(events[1]["ts"], float)


def test_recent_respects_the_limit():
    for i in range(5):
        audit_log.record("login_success", f"user{i}")

    events = audit_log.recent(limit=2)
    assert [e["username"] for e in events] == ["user4", "user3"]


def test_recent_is_empty_when_nothing_was_ever_recorded():
    assert audit_log.recent() == []


def test_a_malformed_line_is_skipped_not_fatal(tmp_path, monkeypatch):
    monkeypatch.setenv("TOPOLOGYOPERATOR_AUDIT_LOG_FILE", str(tmp_path / "audit.log"))
    audit_log.record("login_success", "alice")
    with open(tmp_path / "audit.log", "a") as f:
        f.write("not valid json\n")
    audit_log.record("login_success", "bob")

    events = audit_log.recent()
    assert [e["username"] for e in events] == ["bob", "alice"]


def test_record_never_raises_when_the_log_cannot_be_written(tmp_path, monkeypatch):
    # A regular file where a directory is needed makes `mkdir(parents=True)` fail
    # reliably, regardless of whether the test happens to run as root.
    blocker = tmp_path / "blocker"
    blocker.write_text("not a directory")
    monkeypatch.setenv("TOPOLOGYOPERATOR_AUDIT_LOG_FILE", str(blocker / "audit.log"))
    audit_log.record("login_success", "alice")  # must not raise


def _fill():
    audit_log.record("login_success", "alice")
    audit_log.record("login_failure", "Mallory", "wrong password")
    audit_log.record("user_created", "admin", "bob")
    audit_log.record("login_success", "bob")


def test_recent_filters_by_event_name():
    _fill()
    events = audit_log.recent(event="login_success")
    assert [e["username"] for e in events] == ["bob", "alice"]


def test_recent_filters_by_username_ignoring_case():
    _fill()
    assert [e["event"] for e in audit_log.recent(username="mallory")] == [
        "login_failure"
    ]


def test_recent_search_looks_in_event_user_and_detail():
    _fill()
    assert [e["event"] for e in audit_log.recent(search="WRONG")] == ["login_failure"]
    assert len(audit_log.recent(search="bob")) == 2  # a detail and a username
    assert len(audit_log.recent(search="login")) == 3  # the event names


def test_all_filters_must_match_together():
    _fill()
    assert audit_log.recent(event="login_success", search="alice")[0]["username"] == (
        "alice"
    )
    assert audit_log.recent(event="login_failure", search="alice") == []


def test_the_limit_counts_matches_not_lines():
    for i in range(5):
        audit_log.record("login_success", f"user{i}")
        audit_log.record("logout", f"user{i}")
    events = audit_log.recent(limit=2, event="login_success")
    assert [e["username"] for e in events] == ["user4", "user3"]


def test_event_names_are_distinct_and_sorted():
    _fill()
    assert audit_log.event_names() == ["login_failure", "login_success", "user_created"]


def test_event_names_are_empty_without_a_log():
    assert audit_log.event_names() == []


def test_csv_has_a_header_and_utc_times_in_the_given_order():
    text = audit_log.to_csv(
        [
            {"ts": 86400.0, "event": "login_success", "username": "alice"},
            {"ts": 0, "event": "user_created", "username": "admin", "detail": "a,b"},
        ]
    )
    assert text.split("\r\n") == [
        "Time (UTC),Event,Username,Detail",
        "1970-01-02 00:00:00,login_success,alice,",
        '1970-01-01 00:00:00,user_created,admin,"a,b"',
        "",
    ]


def test_csv_neutralises_cells_a_spreadsheet_would_run_as_a_formula():
    # a failed login's user name is whatever the visitor typed
    text = audit_log.to_csv(
        [{"ts": 0, "event": "login_failure", "username": '=HYPERLINK("x")'}]
    )
    assert "'=HYPERLINK" in text
    assert ",=HYPERLINK" not in text


def test_csv_survives_a_line_without_a_usable_time():
    text = audit_log.to_csv([{"ts": "soon", "event": "x", "username": "y"}])
    assert text.split("\r\n")[1] == ",x,y,"
