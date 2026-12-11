"""Daily digests: course-topic selection (resend rule, spec §6.9) and Slack messages (§6.10).

A fake WebClient records every call; Slack is never called.
"""
import threading
from datetime import UTC, date, datetime, time, timedelta

import psycopg
import pytest
from psycopg.pq import TransactionStatus
from psycopg.types.json import Jsonb
from slack_sdk.errors import SlackApiError

from radar.common.db import connect
from radar.common.slack import SECTION_LIMIT
from radar.scout import digest
from radar.scout.digest import course_blocks, security_blocks, select_topics, send_digests
from radar.scout.items import RawItem, save_items
from radar.scout.runs import start_run
from radar.scout.security import select_alerts, send_payload
from radar.scout.slack_app import record_decision

AS_OF = date(2026, 12, 9)
CFG = {
    "briefs_per_day": 5,
    "resend": {"mention_ratio": 2.0, "min_days": 3},
    "slack": {"course_channel": "C-COURSE", "security_channel": "C-SEC"},
    "ghsa": {"enabled": True, "ecosystems": ["pip", "npm"], "severities": ["high", "critical"]},
}
ACTIONS = ["approve", "reject", "too_early", "already_covered"]


class FakeClient:
    """slack_sdk.WebClient stand-in: records chat_postMessage kwargs, answers with a new ts.

    `fail_on` is the 1-based call number that raises SlackApiError (or `error`, when given);
    `on_post(kwargs)` runs before each answer.
    """

    def __init__(self, fail_on=None, on_post=None, error=None):
        self.calls = []
        self.fail_on = fail_on
        self.on_post = on_post
        self.error = error

    def chat_postMessage(self, **kwargs):
        self.calls.append(kwargs)
        if self.on_post:
            self.on_post(kwargs)
        if len(self.calls) == self.fail_on:
            if self.error is not None:
                raise self.error
            raise SlackApiError("channel_not_found", {"ok": False, "error": "channel_not_found"})
        return {"ok": True, "ts": f"100.{len(self.calls):04d}", "channel": kwargs["channel"]}


# --- fixtures ----------------------------------------------------------------------------

def _topic(db, name, kind="course", topic_type="framework_tool") -> int:
    return db.execute(
        "insert into topics (name, canonical_name, kind, topic_type, first_seen)"
        " values (%s, lower(%s), %s, %s, %s) returning topic_id",
        (name, name, kind, topic_type, AS_OF)).fetchone()["topic_id"]


def _score(db, run_id, tid, priority, as_of=AS_OF, labels=("framework_tool",)):
    db.execute(
        "insert into topic_scores (run_id, topic_id, as_of, priority, n, u, r, t, coverage,"
        " stage, labels, breakdown) values (%s, %s, %s, %s, 0.9, 0.5, 0.4, 1.0, 'none',"
        " 'emerging', %s, %s)",
        (run_id, tid, as_of, priority, list(labels), Jsonb({"catalog_source": None})))


def _mentions(db, tid, per_day, as_of=AS_OF):
    """`per_day` mentions on each of days 0-2 before `as_of` (so 3 x per_day in the window)."""
    for d in range(3):
        db.execute("insert into topic_signals (topic_id, day, source, mentions, authors)"
                   " values (%s, %s, 'hn', %s, 1)", (tid, as_of - timedelta(days=d), per_day))


def _sent(db, tid, as_of, mentions, status="sent"):
    """A course send in a run of `as_of`; posted (with a `slack_ts`) unless failed or pending."""
    run_id = start_run(db, as_of, "live")
    ts = None if status in ("failed", "pending") else "1.0"
    db.execute("insert into sends (run_id, topic_id, channel, status, mentions_at_send, kind,"
               " slack_ts) values (%s, %s, 'C-COURSE', %s, %s, 'course', %s)",
               (run_id, tid, status, mentions, ts))
    db.commit()


def _brief(db, tid, run_id, who="ML engineers.") -> int:
    body = {"why_rising": [], "who": who, "lab_outline": ["Install it"]}
    brief_id = db.execute("insert into briefs (topic_id, run_id, kind, body, prompt)"
                          " values (%s, %s, 'brief', %s, 'brief_v1') returning brief_id",
                          (tid, run_id, Jsonb(body))).fetchone()["brief_id"]
    db.commit()
    return brief_id


def _course_day(db, n_topics, n_briefs):
    """A live run with `n_topics` scored course topics (Topic 0 highest) and briefs for the
    first `n_briefs`; returns (run_id, topic ids by rank)."""
    run_id = start_run(db, AS_OF, "live")
    tids = []
    for i in range(n_topics):
        tid = _topic(db, f"Topic {i}")
        _score(db, run_id, tid, 0.9 - i * 0.1)
        _mentions(db, tid, 2 + i)
        tids.append(tid)
    db.commit()
    for tid in tids[:n_briefs]:
        _brief(db, tid, run_id)
    return run_id, tids


def _sends(db, run_id):
    return db.execute("select * from sends where run_id = %s order by send_id",
                      (run_id,)).fetchall()


def _buttons(block):
    return [(e["action_id"], e["value"]) for e in block["elements"]]


def _advisory(db, run_id, ghsa="GHSA-aaaa-bbbb-cccc", severity="critical"):
    published = datetime.combine(AS_OF, time(12), UTC)
    save_items(db, run_id, [RawItem(
        source="ghsa", external_id=ghsa, url=f"https://github.com/advisories/{ghsa}",
        title="Remote code execution in demo-pkg", text="", created_at=published,
        metrics={"cve_id": "CVE-2026-0001", "severity": severity,
                 "packages": [{"ecosystem": "pip", "name": "demo-pkg",
                               "vulnerable_range": "< 1.0.1", "fixed_version": "1.0.1"}],
                 "published_at": published.isoformat(), "updated_at": published.isoformat()},
        author_hash=None)])
    db.commit()


# --- select_topics: resend rule ----------------------------------------------------------

def test_resend_rule_mentions_doubled_and_3_days(db):
    new = _topic(db, "Never sent")
    doubled = _topic(db, "Doubled, 4 days ago")
    short = _topic(db, "Not quite doubled")
    recent = _topic(db, "Doubled, 2 days ago")
    exact = _topic(db, "Exactly doubled, exactly 3 days ago")
    db.commit()
    _sent(db, doubled, AS_OF - timedelta(days=4), mentions=6)
    _sent(db, short, AS_OF - timedelta(days=4), mentions=6)
    _sent(db, recent, AS_OF - timedelta(days=2), mentions=6)
    _sent(db, exact, AS_OF - timedelta(days=3), mentions=6)
    run_id = start_run(db, AS_OF, "live")
    for priority, tid, per_day in [(0.2, new, 1), (0.5, doubled, 5), (0.9, short, 3),
                                   (0.8, recent, 5), (0.4, exact, 4)]:
        _score(db, run_id, tid, priority)
        _mentions(db, tid, per_day)  # 3, 15, 9, 15, 12 mentions in days 0-2
    db.commit()

    rows = select_topics(db, run_id, AS_OF, CFG)

    # 9 < 2 x 6 and a send 2 days ago are out; the rest are ordered by priority.
    assert [r["topic_id"] for r in rows] == [doubled, exact, new]
    by_id = {r["topic_id"]: r for r in rows}
    assert by_id[new]["mentions"] == 3 and by_id[new]["last_send"] is None
    assert by_id[doubled]["mentions"] == 15
    assert by_id[doubled]["last_send"] == {"as_of": AS_OF - timedelta(days=4),
                                           "status": "sent", "mentions_at_send": 6}


@pytest.mark.parametrize("status", ["failed", "pending"])
def test_resend_rule_ignores_sends_that_were_never_posted(db, status):
    tid = _topic(db, "Not posted yesterday")
    db.commit()
    _sent(db, tid, AS_OF - timedelta(days=5), mentions=3)
    _sent(db, tid, AS_OF - timedelta(days=1), mentions=3, status=status)
    run_id = start_run(db, AS_OF, "live")
    _score(db, run_id, tid, 0.5)
    _mentions(db, tid, 2)  # 6 = 2 x 3 from the last non-failed send, 5 days ago
    db.commit()

    rows = select_topics(db, run_id, AS_OF, CFG)

    assert [r["topic_id"] for r in rows] == [tid]
    assert rows[0]["last_send"]["as_of"] == AS_OF - timedelta(days=5)


def test_select_topics_only_course_topics_scored_in_this_run(db):
    other = start_run(db, AS_OF - timedelta(days=1), "live")
    run_id = start_run(db, AS_OF, "live")
    course = _topic(db, "Course")
    security = _topic(db, "Breach", kind="security", topic_type="news")
    yesterday = _topic(db, "Yesterday only")
    for tid in (course, security):
        _score(db, run_id, tid, 0.5)
    _score(db, other, yesterday, 0.9, as_of=AS_OF - timedelta(days=1))
    db.commit()

    assert [r["topic_id"] for r in select_topics(db, run_id, AS_OF, CFG)] == [course]


# --- course_blocks / security_blocks -----------------------------------------------------

ROW = {"send_id": 41, "topic_id": 7, "name": "Nostr <Relays>", "topic_type": "framework_tool",
       "priority": 0.31254, "n": 0.951, "u": 0.5376, "r": 0.6112, "t": 1.0, "stage": "sweet spot",
       "labels": ["framework_tool", "noise?"], "brief_id": 3, "mentions": 15,
       "last_send": None}


def test_course_line_has_priority_nurt_stage_labels_and_buttons():
    blocks = course_blocks([ROW, {**ROW, "send_id": 42, "brief_id": None}], AS_OF)

    line, actions = blocks[1], blocks[2]
    assert line["block_id"] == "topic-41" and actions["block_id"] == "actions-41"
    text = line["text"]["text"]
    assert text.startswith("1. *Nostr &lt;Relays&gt;*")
    for part in ["priority 0.31", "N·U·R·T 0.95·0.54·0.61·1.00", "sweet spot",
                 "framework_tool, noise?"]:
        assert part in text, part
    assert _buttons(actions) == [(a, "41") for a in ACTIONS]  # has a brief: no Write brief
    assert _buttons(blocks[4]) == [(a, "42") for a in [*ACTIONS, "write_brief"]]
    assert all(len(b["text"]["text"]) <= SECTION_LIMIT for b in blocks if b["type"] == "section")


def test_resent_line_says_when_and_how_mentions_grew():
    last = {"as_of": date(2026, 12, 1), "status": "rejected", "mentions_at_send": 6}

    text = course_blocks([{**ROW, "last_send": last}], AS_OF)[1]["text"]["text"]

    assert "sent before on 2026-12-01 (rejected); mentions since went from 6 to 15" in text


def test_security_blocks_list_alerts_then_news():
    alert = {"ghsa_id": "GHSA-x", "cve_id": None, "severity": "high", "summary": "Bad & worse",
             "url": "https://github.com/advisories/GHSA-x", "reason": "fix_added",
             "packages": [{"ecosystem": "npm", "name": "left-pad", "vulnerable_range": "< 2",
                           "fixed_version": "2.0.0"}]}
    news = [{"topic_id": 9, "name": "Big <breach>", "description": "Tokens leaked.",
             "links": [{"title": "Write-up", "url": "https://example.com/w"}]}]

    texts = [b["text"]["text"] for b in security_blocks([alert], news) if b["type"] == "section"]

    joined = "\n".join(texts)
    assert "Bad &amp; worse" in joined and "<https://github.com/advisories/GHSA-x|GHSA-x>" in joined
    assert "fix added" in joined
    assert joined.index("GHSA-x") < joined.index("*In the news*") < joined.index("Big &lt;breach&gt;")
    assert "<https://example.com/w|Write-up>" in joined
    assert security_blocks([], []) == []


# --- send_digests ------------------------------------------------------------------------

def test_every_new_topic_listed_top5_briefed(db):
    run_id, tids = _course_day(db, n_topics=7, n_briefs=5)
    client = FakeClient()

    result = send_digests(db, run_id, AS_OF, client, CFG)

    assert result == {"course": 7, "security": 0, "failed": 0, "posted": True}
    parent, *replies = client.calls
    assert parent["channel"] == "C-COURSE" and "thread_ts" not in parent
    lines = [b for b in parent["blocks"] if b.get("block_id", "").startswith("topic-")]
    assert [ln["text"]["text"].split("*")[1] for ln in lines] == [f"Topic {i}" for i in range(7)]
    assert len(replies) == 5
    assert all(r["thread_ts"] == "100.0001" and r["channel"] == "C-COURSE" for r in replies)
    assert [r["text"] for r in replies] == [f"Brief: Topic {i}" for i in range(5)]
    assert all(c["unfurl_links"] is False and c["unfurl_media"] is False for c in client.calls)

    sends = _sends(db, run_id)
    assert [s["topic_id"] for s in sends] == tids
    assert all(s["slack_ts"] == "100.0001" and s["status"] == "sent" for s in sends)
    assert all(s["kind"] == "course" and s["channel"] == "C-COURSE" for s in sends)
    assert [s["mentions_at_send"] for s in sends] == [3 * (2 + i) for i in range(7)]
    assert [round(s["score_at_send"], 2) for s in sends] == [0.9, 0.8, 0.7, 0.6, 0.5, 0.4, 0.3]
    assert [s["brief_id"] is not None for s in sends] == [True] * 5 + [False] * 2
    actions = [b for b in parent["blocks"] if b["type"] == "actions"]
    assert [_buttons(a) for a in actions] == [
        [(a, str(s["send_id"])) for a in ACTIONS + (["write_brief"] if s["brief_id"] is None
                                                    else [])] for s in sends]


def test_long_brief_is_split_into_sections_of_at_most_3000(db):
    run_id = start_run(db, AS_OF, "live")
    tid = _topic(db, "Wordy")
    _score(db, run_id, tid, 0.5)
    db.commit()
    _brief(db, tid, run_id, who="\n".join("w" * 900 for _ in range(6)))
    client = FakeClient()

    send_digests(db, run_id, AS_OF, client, CFG)

    blocks = client.calls[1]["blocks"]
    assert len(blocks) > 1 and all(len(b["text"]["text"]) <= SECTION_LIMIT for b in blocks)


def test_many_topics_stay_within_50_blocks_per_message(db):
    run_id, tids = _course_day(db, n_topics=30, n_briefs=0)
    client = FakeClient()

    send_digests(db, run_id, AS_OF, client, CFG)

    first, second = client.calls
    assert len(first["blocks"]) <= 50 and len(second["blocks"]) <= 50
    assert second["thread_ts"] == "100.0001"
    lines = [b for c in client.calls for b in c["blocks"]
             if b.get("block_id", "").startswith("topic-")]
    assert len(lines) == 30
    # Every row points at the parent, the message that replies (briefs, deep dives) thread
    # under: Slack says to thread under a parent, never under a reply.
    assert {(s["slack_ts"], s["status"]) for s in _sends(db, run_id)} == {("100.0001", "sent")}


def test_send_twice_same_run_posts_once(db):
    run_id, _ = _course_day(db, n_topics=3, n_briefs=1)
    _advisory(db, run_id)
    client = FakeClient()

    first = send_digests(db, run_id, AS_OF, client, CFG)
    calls = len(client.calls)
    second = send_digests(db, run_id, AS_OF, client, CFG)

    assert first == {"course": 3, "security": 1, "failed": 0, "posted": True}
    assert second == {"course": 3, "security": 1, "failed": 0, "posted": False}
    assert len(client.calls) == calls
    assert len(_sends(db, run_id)) == 4


def test_empty_posts_nothing(db):
    run_id = start_run(db, AS_OF, "live")
    client = FakeClient()

    result = send_digests(db, run_id, AS_OF, client, CFG)

    assert result == {"course": 0, "security": 0, "failed": 0, "posted": False}
    assert client.calls == [] and _sends(db, run_id) == []


def test_rows_are_committed_before_posting(db):
    run_id, _ = _course_day(db, n_topics=2, n_briefs=0)
    seen = []

    def check(kwargs):
        status = db.info.transaction_status  # before this check's own read starts one
        rows = db.execute("select status, slack_ts from sends where run_id = %s",
                          (run_id,)).fetchall()
        seen.append((status, rows))
        db.rollback()  # end the read

    send_digests(db, run_id, AS_OF, FakeClient(on_post=check), CFG)

    status, rows = seen[0]
    assert status == TransactionStatus.IDLE  # the inserts were committed before posting
    assert rows == [{"status": "pending", "slack_ts": None}] * 2


def test_slack_error_leaves_rows_failed_and_they_are_ignored_later(db):
    run_id, tids = _course_day(db, n_topics=2, n_briefs=0)

    result = send_digests(db, run_id, AS_OF, FakeClient(fail_on=1), CFG)

    assert result == {"course": 2, "security": 0, "failed": 2, "posted": True}
    assert [(s["status"], s["slack_ts"]) for s in _sends(db, run_id)] == [("failed", None)] * 2
    # The next day the topics are selected again: a failed send doesn't count as sent.
    tomorrow = start_run(db, AS_OF + timedelta(days=1), "live")
    for tid in tids:
        _score(db, tomorrow, tid, 0.5, as_of=AS_OF + timedelta(days=1))
    db.commit()
    assert {r["topic_id"] for r in select_topics(db, tomorrow, AS_OF + timedelta(days=1),
                                                 CFG)} == set(tids)


def test_security_error_does_not_stop_the_course_digest(db):
    run_id, _ = _course_day(db, n_topics=1, n_briefs=0)
    _advisory(db, run_id)

    result = send_digests(db, run_id, AS_OF, FakeClient(fail_on=2), CFG)

    assert result["failed"] == 1
    rows = {s["kind"]: s for s in _sends(db, run_id)}
    assert rows["course"]["status"] == "sent" and rows["security"]["status"] == "failed"


def test_security_digest_stores_the_payload_of_each_advisory(db):
    run_id = start_run(db, AS_OF, "live")
    _advisory(db, run_id)
    alert = select_alerts(db, run_id, AS_OF, CFG["ghsa"])[0]
    client = FakeClient()

    result = send_digests(db, run_id, AS_OF, client, CFG)

    assert result == {"course": 0, "security": 1, "failed": 0, "posted": True}
    (call,) = client.calls
    assert call["channel"] == "C-SEC" and "thread_ts" not in call
    assert "GHSA-aaaa-bbbb-cccc" in str(call["blocks"])
    (row,) = _sends(db, run_id)
    assert (row["advisory_id"], row["topic_id"], row["kind"]) == ("GHSA-aaaa-bbbb-cccc", None,
                                                                  "security")
    assert row["payload"] == send_payload(alert)
    assert (row["status"], row["slack_ts"]) == ("sent", "100.0001")
    # Re-running the selection after the send: nothing new to alert about.
    assert select_alerts(db, run_id, AS_OF, CFG["ghsa"]) == []


def test_security_news_alone_is_posted_once(db):
    run_id = start_run(db, AS_OF, "live")
    tid = _topic(db, "Big breach", kind="security", topic_type="news")
    save_items(db, run_id, [RawItem(source="hn", external_id="n1", url="https://example.com/n",
                                    title="Breach write-up", text="",
                                    created_at=datetime.combine(AS_OF, time(9), UTC),
                                    metrics={}, author_hash=None)])
    db.execute("insert into item_topics select item_id, %s from raw_items", (tid,))
    db.commit()
    client = FakeClient()

    assert send_digests(db, run_id, AS_OF, client, CFG)["security"] == 1
    send_digests(db, run_id, AS_OF, client, CFG)

    assert len(client.calls) == 1 and "Big breach" in str(client.calls[0]["blocks"])
    (row,) = _sends(db, run_id)
    assert (row["topic_id"], row["kind"], row["advisory_id"]) == (tid, "security", None)


def test_news_topic_already_sent_is_not_sent_again(db):
    """Review Focus 2 across runs: a re-run of the same day (a new run) or the next day
    doesn't repeat an "in the news" topic; a failed send doesn't count."""
    first = start_run(db, AS_OF, "live")
    sent = _topic(db, "Old breach", kind="security", topic_type="news")
    failed = _topic(db, "Unlucky breach", kind="security", topic_type="news")
    for ext, tid in [("n1", sent), ("n2", failed)]:
        save_items(db, first, [RawItem(source="hn", external_id=ext, url=None, title=ext,
                                       text="", created_at=datetime.combine(AS_OF, time(9), UTC),
                                       metrics={}, author_hash=None)])
        db.execute("insert into item_topics select item_id, %s from raw_items"
                   " where external_id = %s", (tid, ext))
    for tid, status, ts in [(sent, "sent", "1.0"), (failed, "failed", None)]:
        db.execute("insert into sends (run_id, topic_id, channel, status, kind, slack_ts)"
                   " values (%s, %s, 'C-SEC', %s, 'security', %s)", (first, tid, status, ts))
    rerun = start_run(db, AS_OF, "live")
    db.commit()
    client = FakeClient()

    send_digests(db, rerun, AS_OF, client, CFG)

    (call,) = client.calls
    assert "Unlucky breach" in str(call["blocks"]) and "Old breach" not in str(call["blocks"])
    assert [s["topic_id"] for s in _sends(db, rerun)] == [failed]


@pytest.mark.parametrize("channel", ["course_channel", "security_channel"])
def test_missing_channel_raises_before_anything_is_stored(db, channel):
    run_id, _ = _course_day(db, n_topics=1, n_briefs=0)
    _advisory(db, run_id)
    cfg = {**CFG, "slack": {**CFG["slack"], channel: ""}}

    with pytest.raises(ValueError, match=channel):
        send_digests(db, run_id, AS_OF, FakeClient(), cfg)

    assert _sends(db, run_id) == []


# --- fix round 1: sent means posted --------------------------------------------------------

def _alerts(n):
    return [{"ghsa_id": f"GHSA-{i:04d}", "cve_id": None, "severity": "high", "summary": "s",
             "url": None, "reason": "new",
             "packages": [{"ecosystem": "pip", "name": f"p{i}", "vulnerable_range": "< 1",
                           "fixed_version": "1.0"}]} for i in range(n)]


def test_brief_error_still_posts_security_then_reraises(db, monkeypatch):
    run_id, _ = _course_day(db, n_topics=2, n_briefs=1)
    _advisory(db, run_id)
    monkeypatch.setattr(digest, "render_brief", lambda *a: (_ for _ in ()).throw(
        ValueError("bad brief body")))
    client = FakeClient()

    with pytest.raises(ValueError, match="bad brief body"):
        send_digests(db, run_id, AS_OF, client, CFG)

    assert [c["channel"] for c in client.calls] == ["C-COURSE", "C-SEC"]
    assert {(s["kind"], s["status"]) for s in _sends(db, run_id)} == {
        ("course", "sent"), ("security", "sent")}  # the parent line and buttons did post


def test_course_error_before_posting_marks_course_failed_and_security_posts(db, monkeypatch):
    run_id, tids = _course_day(db, n_topics=2, n_briefs=0)
    _advisory(db, run_id)
    monkeypatch.setattr(digest, "topic_line", lambda *a: (_ for _ in ()).throw(
        KeyError("render bug")))
    client = FakeClient()

    with pytest.raises(KeyError, match="render bug"):
        send_digests(db, run_id, AS_OF, client, CFG)

    assert [c["channel"] for c in client.calls] == ["C-SEC"]
    rows = _sends(db, run_id)
    assert [(s["status"], s["slack_ts"]) for s in rows if s["kind"] == "course"] == \
        [("failed", None)] * 2
    assert [s["status"] for s in rows if s["kind"] == "security"] == ["sent"]


def test_a_crash_leaves_pending_rows_that_do_not_count_as_sent(db):
    """A crash after the inserts commit (here, mid-post) leaves rows 'pending' with no
    `slack_ts`. A later run of the same day lists the topics and advisory again."""
    run_id, tids = _course_day(db, n_topics=2, n_briefs=0)
    _advisory(db, run_id)

    with pytest.raises(KeyboardInterrupt):
        send_digests(db, run_id, AS_OF, FakeClient(fail_on=1, error=KeyboardInterrupt()), CFG)

    assert {(s["status"], s["slack_ts"]) for s in _sends(db, run_id)} == {("pending", None)}
    rerun = start_run(db, AS_OF, "live")
    for tid in tids:
        _score(db, rerun, tid, 0.5)
    db.commit()
    assert {r["topic_id"] for r in select_topics(db, rerun, AS_OF, CFG)} == set(tids)
    assert [a["ghsa_id"] for a in select_alerts(db, rerun, AS_OF, CFG["ghsa"])] == \
        ["GHSA-aaaa-bbbb-cccc"]
    client = FakeClient()
    result = send_digests(db, rerun, AS_OF, client, CFG)
    assert result == {"course": 2, "security": 1, "failed": 0, "posted": True}


def test_retry_of_the_same_run_posts_only_the_digest_that_failed(db):
    run_id, _ = _course_day(db, n_topics=2, n_briefs=0)
    _advisory(db, run_id)
    send_digests(db, run_id, AS_OF, FakeClient(fail_on=1), CFG)  # course fails, security posts
    before = {s["send_id"]: s["kind"] for s in _sends(db, run_id)}
    client = FakeClient()

    result = send_digests(db, run_id, AS_OF, client, CFG)

    assert result == {"course": 2, "security": 1, "failed": 0, "posted": True}
    assert [c["channel"] for c in client.calls] == ["C-COURSE"]
    assert {s["send_id"]: s["kind"] for s in _sends(db, run_id)} == before  # rows reused
    assert {s["status"] for s in _sends(db, run_id)} == {"sent"}
    again = FakeClient()
    assert send_digests(db, run_id, AS_OF, again, CFG)["posted"] is False
    assert again.calls == []


def test_a_click_before_the_ts_is_stored_is_kept(db):
    run_id, _ = _course_day(db, n_topics=1, n_briefs=0)

    def click(kwargs):
        (row,) = _sends(db, run_id)
        record_decision(db, row["send_id"], "approve", "U1")

    send_digests(db, run_id, AS_OF, FakeClient(on_post=click), CFG)

    (row,) = _sends(db, run_id)
    assert (row["status"], row["slack_ts"]) == ("approved", "100.0001")


def test_a_failed_security_continuation_fails_only_its_own_rows(db):
    run_id = start_run(db, AS_OF, "live")
    alerts = _alerts(60)  # header + 60 alert sections: 50 blocks, then 11

    result = send_digests(db, run_id, AS_OF, FakeClient(fail_on=2), CFG, alerts=alerts, news=[])

    assert result["failed"] == 11
    rows = {s["advisory_id"]: s for s in _sends(db, run_id)}
    assert all(rows[a["ghsa_id"]]["status"] == "sent" for a in alerts[:49])
    assert all((rows[a["ghsa_id"]]["status"], rows[a["ghsa_id"]]["slack_ts"]) == ("failed", None)
               for a in alerts[49:])


def test_two_runs_of_the_same_day_wait_for_each_other(db, db_url):
    """The lock is per `as_of`, not per run: cron and a manual run can't both post."""
    run_id, _ = _course_day(db, n_topics=1, n_briefs=0)
    other = connect(db_url)
    other.execute("select pg_advisory_lock(%s, %s)", (digest.LOCK_NAMESPACE, AS_OF.toordinal()))
    other.commit()
    client = FakeClient()
    worker = threading.Thread(target=send_digests, args=(db, run_id, AS_OF, client, CFG))
    try:
        worker.start()
        worker.join(0.5)
        assert worker.is_alive() and client.calls == []  # waiting for the same day's lock
    finally:
        other.execute("select pg_advisory_unlock(%s, %s)",
                      (digest.LOCK_NAMESPACE, AS_OF.toordinal()))
        other.commit()
        other.close()
        worker.join(5)
    assert not worker.is_alive() and len(client.calls) == 1


# --- fix round 2 -------------------------------------------------------------------------

def test_precomputed_alerts_are_rechecked_under_the_day_lock(db):
    """The pipeline selects alerts before send_digests takes the lock. Run B of the same day
    computed them while run A was still posting: B must not post A's advisories again."""
    run_a = start_run(db, AS_OF, "live")
    _advisory(db, run_a)
    run_b = start_run(db, AS_OF, "live")
    db.commit()
    alerts_b = select_alerts(db, run_b, AS_OF, CFG["ghsa"])  # before A has posted
    assert [a["ghsa_id"] for a in alerts_b] == ["GHSA-aaaa-bbbb-cccc"]
    send_digests(db, run_a, AS_OF, FakeClient(), CFG)
    client = FakeClient()

    result = send_digests(db, run_b, AS_OF, client, CFG, alerts=alerts_b, news=[])

    assert client.calls == [] and result["posted"] is False
    assert _sends(db, run_b) == []


class UnlockFails:
    """A connection whose advisory unlock fails, as on a connection that died mid-send."""

    def __init__(self, con):
        self._con = con

    def __getattr__(self, name):
        return getattr(self._con, name)

    def execute(self, query, *args, **kwargs):
        if "pg_advisory_unlock" in str(query):
            raise psycopg.OperationalError("server closed the connection unexpectedly")
        return self._con.execute(query, *args, **kwargs)


def test_a_failed_unlock_does_not_replace_the_original_error(db, monkeypatch, caplog):
    run_id, _ = _course_day(db, n_topics=1, n_briefs=0)
    monkeypatch.setattr(digest, "topic_line", lambda *a: (_ for _ in ()).throw(
        KeyError("render bug")))
    try:
        with pytest.raises(KeyError, match="render bug"):
            send_digests(UnlockFails(db), run_id, AS_OF, FakeClient(), CFG)
        assert any(r.levelname == "WARNING" and "unlock" in r.getMessage()
                   for r in caplog.records)
    finally:
        db.rollback()
        db.execute("select pg_advisory_unlock_all()")
        db.commit()


def test_a_failed_unlock_after_success_is_only_logged(db, caplog):
    run_id, _ = _course_day(db, n_topics=1, n_briefs=0)
    try:
        result = send_digests(UnlockFails(db), run_id, AS_OF, FakeClient(), CFG)
        assert result["posted"] is True
        assert any(r.levelname == "WARNING" and "unlock" in r.getMessage()
                   for r in caplog.records)
    finally:
        db.rollback()
        db.execute("select pg_advisory_unlock_all()")
        db.commit()
