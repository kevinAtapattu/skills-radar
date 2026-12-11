"""Button clicks (spec §6.8, §6.10): `record_decision`, the Bolt handlers and the inline jobs.

Clicks are dispatched through a real `slack_bolt.App` in Socket Mode with a fake WebClient;
Slack is never called.
"""
from datetime import date

import pytest
from psycopg.types.json import Jsonb
from slack_bolt.request import BoltRequest
from slack_sdk import WebClient
from slack_sdk.errors import SlackApiError
from slack_sdk.web import SlackResponse

from radar.scout import brief as brief_mod
from radar.scout import slack_app
from radar.scout.runs import start_run
from radar.scout.slack_app import QUEUE, build_app, inline_enqueue, record_decision

AS_OF = date(2026, 12, 9)


class FakeClient(WebClient):
    """A WebClient that records chat calls instead of calling Slack (Bolt needs a WebClient)."""

    def __init__(self):
        super().__init__(token="xoxb-fake")  # pragma: allowlist secret
        self.posts, self.updates = [], []

    def chat_postMessage(self, **kwargs):
        self.posts.append(kwargs)
        return {"ok": True, "ts": f"200.{len(self.posts):04d}"}

    def chat_update(self, **kwargs):
        self.updates.append(kwargs)
        return {"ok": True, "ts": kwargs["ts"]}

    def auth_test(self, **kwargs):
        """Bolt checks the token once when the app is built and keeps this answer."""
        return SlackResponse(client=self, http_verb="POST", api_url="auth.test", req_args={},
                             data={"ok": True, "team_id": "T1", "user_id": "UBOT",
                                   "bot_id": "BBOT", "user": "scout"},
                             headers={}, status_code=200)


@pytest.fixture(autouse=True)
def no_slack(monkeypatch):
    """Fail any real Slack Web API call (Bolt's own per-request clients included)."""
    def refuse(self, api_method, **kwargs):
        raise AssertionError(f"tests must not call Slack: {api_method}")
    monkeypatch.setattr(WebClient, "api_call", refuse)


def _send(db, run_id=None, name="Jev", brief=False, kind="course", advisory=None):
    """A course send of a new scored topic (with a brief in its run when `brief`)."""
    run_id = run_id or start_run(db, AS_OF, "live")
    tid = brief_id = None
    if kind == "course":
        tid = db.execute("insert into topics (name, canonical_name, kind, topic_type, first_seen)"
                         " values (%s, lower(%s), 'course', 'framework_tool', %s)"
                         " returning topic_id", (name, name, AS_OF)).fetchone()["topic_id"]
        db.execute("insert into topic_scores (run_id, topic_id, as_of, priority, n, u, r, t,"
                   " coverage, stage, labels, breakdown) values (%s, %s, %s, 0.5, 1, 0.5, 1, 1,"
                   " 'none', 'emerging', %s, %s)",
                   (run_id, tid, AS_OF, ["framework_tool"], Jsonb({"catalog_source": None})))
        if brief:
            brief_id = db.execute(
                "insert into briefs (topic_id, run_id, kind, body, prompt) values"
                " (%s, %s, 'brief', %s, 'brief_v1') returning brief_id",
                (tid, run_id, Jsonb({"why_rising": [], "who": "ML engineers.",
                                     "lab_outline": ["Install Jev"]}))).fetchone()["brief_id"]
    send_id = db.execute(
        "insert into sends (run_id, topic_id, advisory_id, brief_id, channel, slack_ts, status,"
        " kind) values (%s, %s, %s, %s, 'C-COURSE', '100.0001', 'sent', %s) returning send_id",
        (run_id, tid, advisory, brief_id, kind)).fetchone()["send_id"]
    db.commit()
    return send_id, tid, run_id


def _decisions(db, send_id=None):
    where, args = ("where send_id = %s", (send_id,)) if send_id else ("", ())
    return db.execute(f"select send_id, action, slack_user, at from decisions {where}"
                      " order by at, ctid", args).fetchall()


def _status(db, send_id):
    return db.execute("select status, decided_by, decided_at from sends where send_id = %s",
                      (send_id,)).fetchone()


# --- record_decision ---------------------------------------------------------------------

def test_latest_click_wins_and_all_stored(db):
    """Review Focus 5: two people click different buttons on the same topic."""
    send_id, _, _ = _send(db)

    record_decision(db, send_id, "approve", "U1")
    first = _status(db, send_id)
    record_decision(db, send_id, "reject", "U2")

    rows = _decisions(db, send_id)
    assert [(r["action"], r["slack_user"]) for r in rows] == [("approve", "U1"), ("reject", "U2")]
    assert rows[0]["at"] < rows[1]["at"]
    last = _status(db, send_id)
    assert (first["status"], first["decided_by"]) == ("approved", "U1")
    assert (last["status"], last["decided_by"]) == ("rejected", "U2")
    assert last["decided_at"] > first["decided_at"]


def _deep_dive(db, tid, run_id):
    db.execute("insert into briefs (topic_id, run_id, kind, body, prompt) values"
               " (%s, %s, 'deep_dive', %s, 'deep_dive_v1')", (tid, run_id, Jsonb({"text": "x"})))
    db.commit()


def test_deep_dive_queued_until_one_exists(db):
    """Every approve queues a deep dive while the topic has none (an approve whose deep dive
    was refused, e.g. web search not approved, doesn't use it up); none once one exists."""
    send_id, tid, run_id = _send(db)

    got = [record_decision(db, send_id, a, u)
           for a, u in [("approve", "U1"), ("reject", "U2"), ("approve", "U3")]]
    _deep_dive(db, tid, run_id)
    after = record_decision(db, send_id, "approve", "U4")

    assert got == [True, False, True] and after is False
    assert _status(db, send_id)["status"] == "approved"


def test_a_deep_dive_in_any_run_stops_queueing(db):
    send_id, tid, run_id = _send(db)
    _deep_dive(db, tid, run_id)
    later_run = start_run(db, date(2026, 12, 14), "live")
    later = db.execute("insert into sends (run_id, topic_id, channel, status, kind, slack_ts)"
                       " values (%s, %s, 'C-COURSE', 'sent', 'course', '1.0') returning send_id",
                       (later_run, tid)).fetchone()["send_id"]
    db.commit()

    assert record_decision(db, later, "approve", "U1") is False


def test_write_brief_is_stored_but_does_not_change_the_decision(db):
    send_id, _, _ = _send(db)
    record_decision(db, send_id, "too_early", "U1")

    assert record_decision(db, send_id, "write_brief", "U2") is False

    assert [r["action"] for r in _decisions(db, send_id)] == ["too_early", "write_brief"]
    assert (_status(db, send_id)["status"], _status(db, send_id)["decided_by"]) == \
        ("too_early", "U1")


def test_record_decision_rejects_unknown_actions_and_sends(db):
    send_id, _, _ = _send(db)
    advisory, _, _ = _send(db, kind="security", advisory="GHSA-x")
    news_tid = db.execute("insert into topics (name, canonical_name, kind, topic_type, first_seen)"
                          " values ('Breach', 'breach', 'security', 'news', %s)"
                          " returning topic_id", (AS_OF,)).fetchone()["topic_id"]
    news = db.execute("insert into sends (run_id, topic_id, channel, status, kind, slack_ts)"
                      " select run_id, %s, 'C-SEC', 'sent', 'security', '1.0' from sends"
                      " where send_id = %s returning send_id",
                      (news_tid, advisory)).fetchone()["send_id"]
    db.commit()

    with pytest.raises(ValueError, match="unknown action"):
        record_decision(db, send_id, "delete", "U1")
    with pytest.raises(LookupError):
        record_decision(db, 999999, "approve", "U1")
    with pytest.raises(LookupError):
        record_decision(db, advisory, "approve", "U1")
    with pytest.raises(LookupError, match="no course send"):
        record_decision(db, news, "approve", "U1")  # a news row has a topic, but no buttons
    assert _decisions(db) == []


# --- Bolt handlers -----------------------------------------------------------------------

def _line_blocks(send_id, status_line=None):
    text = "1. *Jev* · priority 0.50"
    if status_line:
        text += "\n" + status_line
    return [{"type": "section", "block_id": "header",
             "text": {"type": "mrkdwn", "text": "*Topic scout*"}},
            {"type": "section", "block_id": f"topic-{send_id}",
             "text": {"type": "mrkdwn", "text": text}},
            {"type": "actions", "block_id": f"actions-{send_id}", "elements": []}]


def _click(app, action_id, send_id, user="U1", status_line=None):
    body = {
        "type": "block_actions", "user": {"id": user}, "team": {"id": "T1"},
        "api_app_id": "A1", "channel": {"id": "C-COURSE"}, "container": {"type": "message"},
        "message": {"ts": "100.0001", "text": "Topic scout",
                    "blocks": _line_blocks(send_id, status_line)},
        "actions": [{"type": "button", "action_id": action_id, "block_id": f"actions-{send_id}",
                     "value": str(send_id), "action_ts": "1.0"}],
    }
    return app.dispatch(BoltRequest(body=body, mode="socket_mode"))


@pytest.fixture
def wired(db):
    """A Bolt app on the test database with a fake client and a recording enqueue."""
    client, jobs = FakeClient(), []
    app = build_app(lambda: db, lambda queue, job: jobs.append((queue, job)), client=client,
                    process_before_response=True)
    db.close = lambda: None  # the handlers close what con_factory gives them
    return app, client, jobs


def test_approve_acks_queues_the_deep_dive_with_the_brief_run_and_updates_the_line(db, wired):
    app, client, jobs = wired
    send_id, tid, run_id = _send(db, brief=True)
    start_run(db, date(2026, 12, 10), "live")  # a newer run: the job must use the send's

    response = _click(app, "approve", send_id, user="U1")

    assert response.status == 200
    assert jobs == [(QUEUE, {"kind": "deep_dive", "topic_id": tid, "run_id": run_id,
                             "send_id": send_id})]
    (update,) = client.updates
    assert (update["channel"], update["ts"]) == ("C-COURSE", "100.0001")
    line = next(b for b in update["blocks"] if b.get("block_id") == f"topic-{send_id}")
    assert line["text"]["text"] == "1. *Jev* · priority 0.50\n→ _Approved by <@U1>_"
    assert _status(db, send_id)["status"] == "approved"


def test_second_approve_queues_again_while_no_deep_dive_exists(db, wired):
    app, client, jobs = wired
    send_id, tid, run_id = _send(db, brief=True)
    _click(app, "approve", send_id, user="U1")

    _click(app, "approve", send_id, user="U2", status_line="→ _Approved by <@U1>_")
    _deep_dive(db, tid, run_id)
    _click(app, "approve", send_id, user="U3")

    assert [j["kind"] for _, j in jobs] == ["deep_dive", "deep_dive"]
    line = next(b for b in client.updates[1]["blocks"] if b.get("block_id") == f"topic-{send_id}")
    assert line["text"]["text"] == "1. *Jev* · priority 0.50\n→ _Approved by <@U2>_"


@pytest.mark.parametrize("action_id,status", [("reject", "rejected"), ("too_early", "too_early"),
                                               ("already_covered", "already_covered")])
def test_other_decisions_queue_nothing(db, wired, action_id, status):
    app, client, jobs = wired
    send_id, _, _ = _send(db)

    _click(app, action_id, send_id)

    assert jobs == [] and _status(db, send_id)["status"] == status
    assert len(client.updates) == 1


def test_a_failed_message_update_still_queues_the_deep_dive(db, wired):
    app, client, jobs = wired
    send_id, _, _ = _send(db, brief=True)

    def refuse(**kwargs):
        raise SlackApiError("message_not_found", {"ok": False, "error": "message_not_found"})

    client.chat_update = refuse

    _click(app, "approve", send_id)

    assert [j["kind"] for _, j in jobs] == ["deep_dive"]


def test_write_brief_queues_a_brief(db, wired):
    app, client, jobs = wired
    send_id, tid, run_id = _send(db)

    _click(app, "write_brief", send_id, user="U9")

    assert jobs == [(QUEUE, {"kind": "brief", "topic_id": tid, "run_id": run_id,
                             "send_id": send_id})]
    line = next(b for b in client.updates[0]["blocks"] if b.get("block_id") == f"topic-{send_id}")
    assert line["text"]["text"].endswith("→ _Brief requested by <@U9>_")


def test_unexpected_user_ids_are_not_put_in_mrkdwn(db, wired):
    app, client, _ = wired
    send_id, _, _ = _send(db)

    _click(app, "reject", send_id, user="<!channel>")

    line = next(b for b in client.updates[0]["blocks"] if b.get("block_id") == f"topic-{send_id}")
    assert "<!channel>" not in line["text"]["text"] and "by someone" in line["text"]["text"]


# --- inline jobs (until the queues PR) -----------------------------------------------------

def test_approve_refused_for_web_search_can_be_approved_again_later(db, monkeypatch):
    """With the default inline enqueue: the first approve gets the "needs web search
    approval" reply; once search is approved, a later approve writes the deep dive."""
    monkeypatch.delenv("SCOUT_WEB_SEARCH", raising=False)
    send_id, tid, run_id = _send(db, brief=True)
    client = FakeClient()
    db.close = lambda: None
    app = build_app(lambda: db, client=client, process_before_response=True)

    _click(app, "approve", send_id, user="U1")
    monkeypatch.setenv("SCOUT_WEB_SEARCH", "1")
    monkeypatch.setattr(brief_mod, "research", lambda *a, **k: "Jev deep dive.")
    _click(app, "approve", send_id, user="U2")

    refused, written = client.posts
    assert refused["text"].startswith("Deep dives need web search approval")
    assert written["blocks"][0]["text"]["text"] == "Jev deep dive."
    assert all(p["thread_ts"] == "100.0001" for p in client.posts)


def test_inline_deep_dive_replies_when_web_search_is_not_approved(db, monkeypatch):
    monkeypatch.delenv("SCOUT_WEB_SEARCH", raising=False)
    send_id, tid, run_id = _send(db, brief=True)
    client = FakeClient()
    db.close = lambda: None

    inline_enqueue(lambda: db, client)(QUEUE, {"kind": "deep_dive", "topic_id": tid,
                                               "run_id": run_id, "send_id": send_id})

    (post,) = client.posts
    assert post["thread_ts"] == "100.0001" and post["channel"] == "C-COURSE"
    assert post["text"].startswith("Deep dives need web search approval")


def test_inline_deep_dive_replies_when_the_run_has_no_brief(db, monkeypatch):
    monkeypatch.setenv("SCOUT_WEB_SEARCH", "1")
    monkeypatch.setattr(brief_mod, "research", lambda *a, **k: pytest.fail("no research"))
    send_id, tid, run_id = _send(db, brief=False)
    client = FakeClient()
    db.close = lambda: None

    inline_enqueue(lambda: db, client)(QUEUE, {"kind": "deep_dive", "topic_id": tid,
                                               "run_id": run_id, "send_id": send_id})

    (post,) = client.posts
    assert post["thread_ts"] == "100.0001" and "no brief" in post["text"]


def test_inline_deep_dive_is_written_and_threaded(db, monkeypatch):
    monkeypatch.setenv("SCOUT_WEB_SEARCH", "1")
    monkeypatch.setattr(brief_mod, "research", lambda *a, **k: "Jev is in <early> access.")
    send_id, tid, run_id = _send(db, brief=True)
    client = FakeClient()
    db.close = lambda: None

    inline_enqueue(lambda: db, client)(QUEUE, {"kind": "deep_dive", "topic_id": tid,
                                               "run_id": run_id, "send_id": send_id})

    (post,) = client.posts
    assert post["thread_ts"] == "100.0001" and post["unfurl_links"] is False
    assert post["blocks"][0]["text"]["text"] == "Jev is in &lt;early&gt; access."
    assert db.execute("select count(*) as n from briefs where kind = 'deep_dive'"
                      ).fetchone()["n"] == 1


def test_inline_brief_is_written_linked_to_the_send_and_threaded(db, monkeypatch):
    send_id, tid, run_id = _send(db)
    monkeypatch.setattr(brief_mod, "ask_json", lambda *a, **k: {
        "why_rising": [], "who": "Data engineers.", "lab_outline": ["Install Jev"]})
    client = FakeClient()
    db.close = lambda: None

    inline_enqueue(lambda: db, client)(QUEUE, {"kind": "brief", "topic_id": tid,
                                               "run_id": run_id, "send_id": send_id})

    (post,) = client.posts
    assert post["thread_ts"] == "100.0001" and "Data engineers." in str(post["blocks"])
    brief_id = db.execute("select brief_id from briefs where kind = 'brief'").fetchone()["brief_id"]
    assert db.execute("select brief_id from sends where send_id = %s",
                      (send_id,)).fetchone()["brief_id"] == brief_id


def test_inline_job_failure_replies_and_logs(db, monkeypatch, caplog):
    send_id, tid, run_id = _send(db)
    monkeypatch.setattr(brief_mod, "ask_json", lambda *a, **k: (_ for _ in ()).throw(
        ValueError("model refused")))
    client = FakeClient()
    db.close = lambda: None

    inline_enqueue(lambda: db, client)(QUEUE, {"kind": "brief", "topic_id": tid,
                                               "run_id": run_id, "send_id": send_id})

    (post,) = client.posts
    assert post["text"].startswith("Couldn't write the brief")
    assert any("model refused" in r.getMessage() or r.exc_info for r in caplog.records)


def test_build_app_registers_the_five_actions(db):
    app = build_app(lambda: db, lambda q, j: None, client=FakeClient())

    assert slack_app.ACTION_IDS == ("approve", "reject", "too_early", "already_covered",
                                    "write_brief")
    assert len(app._listeners) == 5
