"""The daily Slack digests: which course topics to list, the messages, and sending them.

Spec: docs/superpowers/specs/2026-12-10-scout-design.md §6.9 (resend rule) and §6.10 (Slack).
Two digests a day: course topics for data scientists (one parent line per topic with buttons,
a threaded brief for each topic that has one) and security alerts for engineers. Every send
is stored in `sends` before anything is posted, so a re-run of the same run posts nothing
twice (Review Focus 2). Selection is plain arithmetic on stored counts; no LLM is involved.
"""
import logging
from datetime import date, timedelta

from psycopg.types.json import Jsonb
from slack_sdk.errors import SlackClientError

from radar.common import slack
from radar.common.config import load_config
from radar.scout.brief import render_brief
from radar.scout.security import alert_text, security_news, select_alerts, send_payload
from radar.scout.text import slack_escape as esc

RECENT = 3          # mentions in days 0-2 (as_of - 2 .. as_of), as in score.py
NAME_CHARS = 200    # a topic name longer than this is cut in the digest line
LOCK_NAMESPACE = 133092  # pg_advisory_xact_lock(namespace, run_id) serialises send_digests
ACTIONS = [("approve", "Approve", "primary"), ("reject", "Reject", "danger"),
           ("too_early", "Too early", None), ("already_covered", "Already covered", None)]
WRITE_BRIEF = ("write_brief", "Write brief", None)
STATUS_TEXT = {"approved": "approved", "rejected": "rejected", "too_early": "too early",
               "already_covered": "already covered"}
REASON_TEXT = {"severity_rose": "severity rose", "fix_added": "fix added"}

log = logging.getLogger(__name__)

# Course topics scored in this run, with their mentions in days 0-2, highest priority first.
_CANDIDATES = """
select s.topic_id, t.name, t.topic_type, s.priority, s.n, s.u, s.r, s.t, s.coverage, s.stage,
       s.labels, s.breakdown,
       coalesce((select sum(g.mentions) from topic_signals g
                 where g.topic_id = s.topic_id and g.day between %(recent)s and %(as_of)s),
                0)::int as mentions
from topic_scores s
join topics t using (topic_id)
where s.run_id = %(run_id)s and t.kind = 'course'
order by s.priority desc nulls last, s.topic_id
"""

# The latest course send of each topic from runs up to `as_of` (this run included, so a
# re-run after sending selects nothing). Sends that failed to post never reached Slack.
_LAST_SENDS = """
select distinct on (s.topic_id) s.topic_id, s.mentions_at_send, s.status, r.as_of
from sends s
join runs r using (run_id)
where s.topic_id = any(%(ids)s) and s.kind = 'course' and r.as_of <= %(as_of)s
  and s.status is distinct from 'failed'
order by s.topic_id, r.as_of desc, s.sent_at desc, s.send_id desc
"""

# "In the news" topics already sent (not failed) in a run up to `as_of`: each is listed once.
_SENT_NEWS = """
select distinct s.topic_id from sends s join runs r using (run_id)
where s.topic_id = any(%(ids)s) and s.kind = 'security' and r.as_of <= %(as_of)s
  and s.status is distinct from 'failed'
"""

_BRIEFS = """
select topic_id, brief_id, body from briefs
where run_id = %s and kind = 'brief' and topic_id = any(%s)
"""

_INSERT = """
insert into sends (run_id, topic_id, advisory_id, brief_id, channel, score_at_send,
                   mentions_at_send, kind, payload)
values (%(run_id)s, %(topic_id)s, %(advisory_id)s, %(brief_id)s, %(channel)s, %(score)s,
        %(mentions)s, %(kind)s, %(payload)s)
returning send_id
"""


def load_digest_config() -> dict:
    """The digest settings from config/scoring.yaml and config/sources.yaml.

    `briefs_per_day`, `resend` ({mention_ratio, min_days}), `slack` ({course_channel,
    security_channel}) and `ghsa` (the advisory filter for `select_alerts`).
    """
    scoring, sources = load_config("scoring"), load_config("sources")
    return {"briefs_per_day": scoring["briefs_per_day"], "resend": scoring["resend"],
            "slack": sources.get("slack") or {}, "ghsa": sources["ghsa"]}


def _resend(mentions: int, last: dict | None, as_of: date, rule: dict) -> bool:
    """Spec §6.9: never sent, or mentions at least `mention_ratio` x those at the last send
    and that send `min_days` or more days ago. A send with no stored count is never re-sent."""
    if last is None:
        return True
    if last["mentions_at_send"] is None:
        return False
    return (mentions >= rule["mention_ratio"] * last["mentions_at_send"]
            and (as_of - last["as_of"]).days >= rule["min_days"])


def select_topics(con, run_id: int, as_of: date, cfg: dict) -> list[dict]:
    """Course topics scored in `run_id` that pass the resend rule, highest priority first.

    Each row has the topic's `topic_scores` columns, `name`, `topic_type`, `mentions` (days
    0-2 from `topic_signals`) and `last_send` (None, or the last non-failed course send's run
    `as_of`, `status` and `mentions_at_send`). Uses `cfg["resend"]`. Reads only.
    """
    rows = con.execute(_CANDIDATES, {"run_id": run_id, "as_of": as_of,
                                     "recent": as_of - timedelta(days=RECENT - 1)}).fetchall()
    last = {r["topic_id"]: {"as_of": r["as_of"], "status": r["status"],
                            "mentions_at_send": r["mentions_at_send"]}
            for r in con.execute(_LAST_SENDS, {"ids": [r["topic_id"] for r in rows],
                                               "as_of": as_of})}
    out = []
    for row in rows:
        prev = last.get(row["topic_id"])
        if _resend(row["mentions"], prev, as_of, cfg["resend"]):
            out.append({**row, "last_send": prev})
    return out


# --- messages ------------------------------------------------------------------------------

def _num(x) -> str:
    return "?" if x is None else f"{x:.2f}"


def _button(action_id: str, label: str, style: str | None, send_id: int) -> dict:
    button = {"type": "button", "action_id": action_id, "value": str(send_id),
              "text": {"type": "plain_text", "text": label}}
    if style:
        button["style"] = style
    return button


def topic_line(rank: int, row: dict) -> str:
    """One digest line: rank, name, priority, N·U·R·T, stage, labels (and when re-sent, the
    last send's date, decision and mentions then and now)."""
    name = row["name"] if len(row["name"]) <= NAME_CHARS else row["name"][:NAME_CHARS] + "…"
    labels = ", ".join(row.get("labels") or []) or "none"
    line = (f"{rank}. *{esc(name)}* · priority {_num(row['priority'])}"
            f" · N·U·R·T {_num(row['n'])}·{_num(row['u'])}·{_num(row['r'])}·{_num(row['t'])}"
            f" · {esc(row.get('stage') or 'unknown')} · {esc(labels)}")
    if last := row.get("last_send"):
        decision = STATUS_TEXT.get(last["status"], "no decision")
        line += (f"\n_sent before on {last['as_of']:%Y-%m-%d} ({decision}); mentions since"
                 f" went from {last['mentions_at_send']} to {row['mentions']}_")
    return line


def _topic_blocks(rank: int, row: dict) -> list[dict]:
    buttons = ACTIONS + ([] if row.get("brief_id") else [WRITE_BRIEF])
    sid = row["send_id"]
    return [slack.section(topic_line(rank, row), block_id=f"topic-{sid}"),
            {"type": "actions", "block_id": f"actions-{sid}",
             "elements": [_button(a, label, style, sid) for a, label, style in buttons]}]


def _course_header(rows: list[dict], as_of: date) -> dict:
    briefed = sum(1 for r in rows if r.get("brief_id"))
    return slack.section(
        f"*Topic scout · {as_of:%Y-%m-%d}* · {len(rows)} new or re-sent topics, highest"
        f" priority first. {briefed} have a full brief in the thread. Priority = N·U·R·T"
        " (newness · urgency · relevance · type).")


def course_blocks(rows: list[dict], as_of: date) -> list[dict]:
    """The course digest as Block Kit: a header, then for each row (in order) a section with
    `block_id` `topic-<send_id>` and an actions block `actions-<send_id>` with the buttons
    approve, reject, too_early and already_covered, plus write_brief when the row has no
    `brief_id`. Every button's `value` is the `send_id`. Empty for no rows."""
    if not rows:
        return []
    blocks = [_course_header(rows, as_of)]
    for rank, row in enumerate(rows, 1):
        blocks += _topic_blocks(rank, row)
    return blocks


def _news_text(topic: dict) -> str:
    links = ", ".join(f"<{esc(link['url']).replace('|', '%7C')}|{esc(link['title'] or 'link')}>"
                      for link in topic["links"] if link.get("url"))
    text = f"• *{esc(topic['name'])}*"
    if topic.get("description"):
        text += f": {esc(topic['description'])}"
    return f"{text} {links}".rstrip()


def security_blocks(alerts: list[dict], news: list[dict]) -> list[dict]:
    """The security digest as Block Kit: a header, each alert's `alert_text` (with the reason
    when it is a re-send), then an "In the news" section per news topic. Empty when both
    lists are."""
    if not alerts and not news:
        return []
    blocks = [slack.section(f"*Security alerts* · {len(alerts)} high or critical advisories"
                            " for pip and npm. Information only; nothing to approve.")]
    for alert in alerts:
        text = alert_text(alert)
        if reason := REASON_TEXT.get(alert.get("reason")):
            text += f"\n_re-sent: {reason}_"
        blocks += slack.sections(text)
    if news:
        blocks.append(slack.section("*In the news*"))
        for topic in news:
            blocks += slack.sections(_news_text(topic))
    return blocks


def _pack(groups: list[list[dict]]) -> list[list[dict]]:
    """Blocks grouped into messages of at most MAX_BLOCKS, never splitting a group."""
    messages: list[list[dict]] = []
    for group in groups:
        if messages and len(messages[-1]) + len(group) <= slack.MAX_BLOCKS:
            messages[-1] += group
        else:
            messages.append(list(group))
    return messages


# --- sending -------------------------------------------------------------------------------

def _counts(con, run_id: int) -> dict:
    rows = con.execute("select kind, count(*) as n, count(*) filter (where status = 'failed')"
                       " as failed from sends where run_id = %s group by kind",
                       (run_id,)).fetchall()
    by = {r["kind"]: r for r in rows}
    return {"course": by["course"]["n"] if "course" in by else 0,
            "security": by["security"]["n"] if "security" in by else 0,
            "failed": sum(r["failed"] for r in rows)}


def _insert(con, run_id: int, kind: str, channel: str, *, topic_id=None, advisory_id=None,
            brief_id=None, score=None, mentions=None, payload=None) -> int:
    return con.execute(_INSERT, {
        "run_id": run_id, "topic_id": topic_id, "advisory_id": advisory_id,
        "brief_id": brief_id, "channel": channel, "score": score, "mentions": mentions,
        "kind": kind, "payload": Jsonb(payload) if payload is not None else None,
    }).fetchone()["send_id"]


def _set_ts(con, send_ids: list[int], ts: str) -> None:
    con.execute("update sends set slack_ts = %s, status = 'sent' where send_id = any(%s)",
                (ts, send_ids))
    con.commit()


def _fail(con, send_ids: list[int]) -> None:
    """Rows that never reached Slack: status 'failed', slack_ts null (resend rules skip them)."""
    con.rollback()
    con.execute("update sends set status = 'failed' where send_id = any(%s)"
                " and slack_ts is null", (send_ids,))
    con.commit()


def _post_messages(con, client, channel: str, fallback: str,
                   messages: list[tuple[list[dict], list[int]]]) -> str | None:
    """Post each (blocks, send_ids) message, the first top-level and the rest threaded under
    it. As each message lands, its rows get the first message's ts as `slack_ts`: replies
    (briefs, deep dives) thread under that parent, since Slack threads only under a parent,
    never under a reply. Returns the first message's ts.

    On a Slack or network error every row not yet posted is marked failed; any other error
    is re-raised after that.
    """
    parent = None
    try:
        for blocks, send_ids in messages:
            ts = slack.post(client, channel, fallback, blocks=blocks, thread_ts=parent)
            parent = parent or ts
            _set_ts(con, send_ids, parent)
    except Exception as e:
        _fail(con, [sid for _, ids in messages for sid in ids])
        if not isinstance(e, (SlackClientError, OSError)):
            raise
        log.exception("Slack refused the digest for %s", channel)
    return parent


def _send_course(con, client, channel: str, rows: list[dict], as_of: date,
                 briefs: dict[int, dict]) -> None:
    groups = [[_course_header(rows, as_of)]]
    groups += [_topic_blocks(rank, row) for rank, row in enumerate(rows, 1)]
    messages = []
    for blocks in _pack(groups):
        ids = [int(b["block_id"].removeprefix("topic-")) for b in blocks
               if b.get("block_id", "").startswith("topic-")]
        messages.append((blocks, ids))
    parent = _post_messages(con, client, channel,
                            f"Topic scout: {len(rows)} topics for {as_of:%Y-%m-%d}", messages)
    if parent is None:
        return
    for row in rows:
        if (brief := briefs.get(row["topic_id"])) is None:
            continue
        try:
            slack.post_long(client, channel, render_brief(row, row, brief["body"], []),
                            thread_ts=parent, fallback=f"Brief: {row['name'][:NAME_CHARS]}")
        except (SlackClientError, OSError):
            # The topic's line and buttons are posted, so the send stays 'sent'.
            log.exception("Slack refused the brief for topic %s", row["topic_id"])


def send_digests(con, run_id: int, as_of: date, client, cfg: dict,
                 alerts: list[dict] | None = None, news: list[dict] | None = None) -> dict:
    """Post the run's course and security digests once; return the run's send counts.

    `cfg` is `load_digest_config()`'s shape. Course topics come from `select_topics`; the
    first message lists every one (course_blocks), and each topic with a brief in this run
    gets the rendered brief as a threaded reply. Alerts and "in the news" topics default to
    `select_alerts` and `security_news`, and go in one security message; a news topic already
    sent (not failed) in an earlier run is left out, so each is listed once.

    Order: every `sends` row (`status` 'pending', with `score_at_send`, `mentions_at_send`
    and, for advisories, `payload = send_payload(alert)`) is inserted and committed in one
    transaction, then messages are posted, then each row gets its digest's parent message ts
    as `slack_ts` and `status` 'sent'. A Slack error leaves the unposted rows 'failed' with no `slack_ts`.

    If the run already has sends, nothing is posted (Review Focus 2). Nothing is posted for
    empty lists. Returns the run's `course` and `security` row counts, its `failed` rows, and
    `posted` (whether this call stored rows and tried to post them). Raises ValueError,
    storing nothing, when a channel in `cfg["slack"]` is empty. Commits (including any open
    transaction of the caller's, so the inserts run in a transaction of their own).
    """
    channels = cfg.get("slack") or {}
    for key in ("course_channel", "security_channel"):
        if not channels.get(key):
            raise ValueError(f"slack.{key} is not set in config/sources.yaml")
    course_ch, security_ch = channels["course_channel"], channels["security_channel"]

    con.commit()  # start a real transaction below, not a savepoint in the caller's
    try:
        con.execute("select pg_advisory_xact_lock(%s, %s)", (LOCK_NAMESPACE, run_id))
        if any(_counts(con, run_id).values()):
            con.commit()
            return {**_counts(con, run_id), "posted": False}
        rows = select_topics(con, run_id, as_of, cfg)
        if alerts is None:
            alerts = select_alerts(con, run_id, as_of, cfg.get("ghsa"))
        if news is None:
            news = security_news(con, run_id, as_of, cfg.get("ghsa"), alerts=alerts)
        sent_news = {r["topic_id"] for r in con.execute(
            _SENT_NEWS, {"ids": [t["topic_id"] for t in news], "as_of": as_of})}
        news = [t for t in news if t["topic_id"] not in sent_news]
        briefs = {b["topic_id"]: b for b in con.execute(
            _BRIEFS, (run_id, [r["topic_id"] for r in rows]))}
        for row in rows:
            brief = briefs.get(row["topic_id"])
            row["brief_id"] = brief["brief_id"] if brief else None
            row["send_id"] = _insert(con, run_id, "course", course_ch, topic_id=row["topic_id"],
                                     brief_id=row["brief_id"], score=row["priority"],
                                     mentions=row["mentions"])
        security_ids = [_insert(con, run_id, "security", security_ch,
                                advisory_id=a["ghsa_id"], payload=send_payload(a))
                        for a in alerts]
        security_ids += [_insert(con, run_id, "security", security_ch,
                                 topic_id=t["topic_id"]) for t in news]
        con.commit()
    except BaseException:
        con.rollback()
        raise

    if rows:
        _send_course(con, client, course_ch, rows, as_of, briefs)
    if security_ids:
        blocks = security_blocks(alerts, news)
        messages = [(m, []) for m in _pack([[b] for b in blocks])]
        messages[0] = (messages[0][0], security_ids)
        _post_messages(con, client, security_ch,
                       f"Security alerts: {len(alerts)} advisories for {as_of:%Y-%m-%d}",
                       messages)
    return {**_counts(con, run_id), "posted": bool(rows or security_ids)}
