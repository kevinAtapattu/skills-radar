"""The daily Slack digests: which course topics to list, the messages, and sending them.

Spec: docs/superpowers/specs/2026-12-10-scout-design.md §6.9 (resend rule) and §6.10 (Slack).
Two digests a day: course topics for data scientists (one parent line per topic with buttons,
a threaded brief for each topic that has one) and security alerts for engineers. Every send
is stored in `sends` before anything is posted. A send counts as sent only once it is posted
(it has a `slack_ts`), so a crash or a Slack error never hides a topic or advisory, and a
re-run posts only what wasn't posted (Review Focus 2). Selection is plain arithmetic on
stored counts; no LLM is involved.
"""
import logging
from datetime import date, timedelta

from psycopg.types.json import Jsonb
from slack_sdk.errors import SlackClientError

from radar.common import slack
from radar.common.config import load_config
from radar.scout.brief import render_brief
from radar.scout.security import (
    alert_text,
    recheck_alerts,
    security_news,
    select_alerts,
    send_payload,
)
from radar.scout.text import slack_escape as esc

RECENT = 3          # mentions in days 0-2 (as_of - 2 .. as_of), as in score.py
NAME_CHARS = 200    # a topic name longer than this is cut in the digest line
LOCK_NAMESPACE = 133092  # pg_advisory_lock(namespace, as_of ordinal): one day's sends at a time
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

# The latest posted course send of each topic from runs up to `as_of` (this run included,
# so a re-run after posting selects nothing). Sent means posted: a row with no `slack_ts`
# (failed, or pending after a crash) never reached Slack.
_LAST_SENDS = """
select distinct on (s.topic_id) s.topic_id, s.mentions_at_send, s.status, r.as_of
from sends s
join runs r using (run_id)
where s.topic_id = any(%(ids)s) and s.kind = 'course' and r.as_of <= %(as_of)s
  and s.slack_ts is not null
order by s.topic_id, r.as_of desc, s.sent_at desc, s.send_id desc
"""

# "In the news" topics already posted in a run up to `as_of`: each is listed once.
_SENT_NEWS = """
select distinct s.topic_id from sends s join runs r using (run_id)
where s.topic_id = any(%(ids)s) and s.kind = 'security' and r.as_of <= %(as_of)s
  and s.slack_ts is not null
"""

_BRIEFS = """
select topic_id, brief_id, body from briefs
where run_id = %s and kind = 'brief' and topic_id = any(%s)
"""

# A retry of the same run reuses its unposted row (unique on (run_id, topic_id) and
# (run_id, advisory_id)) and sets it pending again; a posted row is never touched.
_UPSERT = """
insert into sends (run_id, topic_id, advisory_id, brief_id, channel, score_at_send,
                   mentions_at_send, kind, payload)
values (%(run_id)s, %(topic_id)s, %(advisory_id)s, %(brief_id)s, %(channel)s, %(score)s,
        %(mentions)s, %(kind)s, %(payload)s)
on conflict ({target}) do update
set brief_id = excluded.brief_id, channel = excluded.channel,
    score_at_send = excluded.score_at_send, mentions_at_send = excluded.mentions_at_send,
    kind = excluded.kind, payload = excluded.payload, status = 'pending', sent_at = now()
where sends.slack_ts is null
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


def _security_groups(alerts: list[dict], news: list[dict],
                     ids: list[int] | None = None) -> list[tuple[list[dict], list[int]]]:
    """(blocks, send ids) per part of the security digest: the header, each alert, each news
    topic (the first one carrying the "In the news" heading). `ids` lines up with
    alerts + news."""
    if not alerts and not news:
        return []
    ids = ids or [None] * (len(alerts) + len(news))
    groups = [([slack.section(f"*Security alerts* · {len(alerts)} high or critical advisories"
                              " for pip and npm. Information only; nothing to approve.")], [])]
    for alert, sid in zip(alerts, ids):
        text = alert_text(alert)
        if reason := REASON_TEXT.get(alert.get("reason")):
            text += f"\n_re-sent: {reason}_"
        groups.append((slack.sections(text), [sid]))
    for n, (topic, sid) in enumerate(zip(news, ids[len(alerts):])):
        heading = [slack.section("*In the news*")] if n == 0 else []
        groups.append((heading + slack.sections(_news_text(topic)), [sid]))
    return groups


def security_blocks(alerts: list[dict], news: list[dict]) -> list[dict]:
    """The security digest as Block Kit: a header, each alert's `alert_text` (with the reason
    when it is a re-send), then an "In the news" section per news topic. Empty when both
    lists are."""
    return [b for blocks, _ in _security_groups(alerts, news) for b in blocks]


def _pack(groups: list[tuple[list[dict], list[int]]]) -> list[tuple[list[dict], list[int]]]:
    """(blocks, send ids) groups packed into messages of at most MAX_BLOCKS blocks, never
    splitting a group; each message carries the send ids of the groups in it."""
    messages: list[tuple[list[dict], list[int]]] = []
    for blocks, ids in groups:
        if messages and len(messages[-1][0]) + len(blocks) <= slack.MAX_BLOCKS:
            messages[-1][0].extend(blocks)
            messages[-1][1].extend(i for i in ids if i is not None)
        else:
            messages.append((list(blocks), [i for i in ids if i is not None]))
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


def _upsert(con, run_id: int, kind: str, channel: str, *, topic_id=None, advisory_id=None,
            brief_id=None, score=None, mentions=None, payload=None) -> int | None:
    target = "run_id, advisory_id" if advisory_id is not None else "run_id, topic_id"
    row = con.execute(_UPSERT.format(target=target), {
        "run_id": run_id, "topic_id": topic_id, "advisory_id": advisory_id,
        "brief_id": brief_id, "channel": channel, "score": score, "mentions": mentions,
        "kind": kind, "payload": Jsonb(payload) if payload is not None else None,
    }).fetchone()
    return row["send_id"] if row else None


def _set_ts(con, send_ids: list[int], ts: str) -> None:
    """Record the posted message; `pending` becomes `sent`, and a click that landed first
    (status `approved` etc.) is kept."""
    con.execute("update sends set slack_ts = %s,"
                " status = case when status = 'pending' then 'sent' else status end"
                " where send_id = any(%s)", (ts, send_ids))
    con.commit()


def _fail(con, send_ids: list[int]) -> None:
    """Rows that never reached Slack: status 'failed', slack_ts null (resend rules skip them)."""
    con.rollback()
    con.execute("update sends set status = 'failed' where send_id = any(%s)"
                " and slack_ts is null and status = 'pending'", (send_ids,))
    con.commit()


def _post_messages(con, client, channel: str, fallback: str,
                   messages: list[tuple[list[dict], list[int]]]) -> str | None:
    """Post each (blocks, send_ids) message, the first top-level and the rest threaded under
    it. As each message lands, its rows get the first message's ts as `slack_ts`: replies
    (briefs, deep dives) thread under that parent, since Slack threads only under a parent,
    never under a reply. Returns the first message's ts. Errors propagate to the caller.
    """
    parent = None
    for blocks, send_ids in messages:
        ts = slack.post(client, channel, fallback, blocks=blocks, thread_ts=parent)
        parent = parent or ts
        _set_ts(con, send_ids, parent)
    return parent


def _send_course(con, client, channel: str, rows: list[dict], as_of: date,
                 briefs: dict[int, dict]) -> None:
    groups = [([_course_header(rows, as_of)], [])]
    groups += [(_topic_blocks(rank, row), [row["send_id"]]) for rank, row in enumerate(rows, 1)]
    parent = _post_messages(con, client, channel,
                            f"Topic scout: {len(rows)} topics for {as_of:%Y-%m-%d}",
                            _pack(groups))
    for row in rows:
        if (brief := briefs.get(row["topic_id"])) is None:
            continue
        try:
            slack.post_long(client, channel, render_brief(row, row, brief["body"], []),
                            thread_ts=parent, fallback=f"Brief: {row['name'][:NAME_CHARS]}")
        except (SlackClientError, OSError):
            # The topic's line and buttons are posted, so the send stays 'sent'.
            log.exception("Slack refused the brief for topic %s", row["topic_id"])


def _send_security(con, client, channel: str, alerts: list[dict], news: list[dict],
                   ids: list[int], as_of: date) -> None:
    _post_messages(con, client, channel,
                   f"Security alerts: {len(alerts)} advisories for {as_of:%Y-%m-%d}",
                   _pack(_security_groups(alerts, news, ids)))


def _prepare(con, run_id: int, as_of: date, cfg: dict, alerts, news) -> dict:
    """Under the day's lock: store (or reuse) a pending row for everything each digest that
    isn't posted yet will carry, in one transaction. A digest counts as posted once any of
    this run's rows of its kind has a `slack_ts`."""
    channels = cfg["slack"]
    posted = {r["kind"] for r in con.execute(
        "select distinct kind from sends where run_id = %s and slack_ts is not null",
        (run_id,))}
    rows, briefs, course_ids, security_ids = [], {}, [], []
    if "course" not in posted:
        rows = select_topics(con, run_id, as_of, cfg)
        briefs = {b["topic_id"]: b for b in con.execute(
            _BRIEFS, (run_id, [r["topic_id"] for r in rows]))}
        for row in rows:
            brief = briefs.get(row["topic_id"])
            row["brief_id"] = brief["brief_id"] if brief else None
            row["send_id"] = _upsert(con, run_id, "course", channels["course_channel"],
                                     topic_id=row["topic_id"], brief_id=row["brief_id"],
                                     score=row["priority"], mentions=row["mentions"])
        course_ids = [r["send_id"] for r in rows]
    if "security" in posted:
        alerts, news = [], []
    else:
        if alerts is None:
            alerts = select_alerts(con, run_id, as_of, cfg.get("ghsa"))
        else:  # computed before the lock: drop what another run of the day posted since
            alerts = recheck_alerts(con, alerts, as_of)
        if news is None:
            news = security_news(con, run_id, as_of, cfg.get("ghsa"), alerts=alerts)
        sent_news = {r["topic_id"] for r in con.execute(
            _SENT_NEWS, {"ids": [t["topic_id"] for t in news], "as_of": as_of})}
        news = [t for t in news if t["topic_id"] not in sent_news]
        ch = channels["security_channel"]
        security_ids = [_upsert(con, run_id, "security", ch, advisory_id=a["ghsa_id"],
                                payload=send_payload(a)) for a in alerts]
        security_ids += [_upsert(con, run_id, "security", ch, topic_id=t["topic_id"])
                         for t in news]
    # This run's older unposted rows that today's selection no longer carries stay failed.
    con.execute("update sends set status = 'failed' where run_id = %s and slack_ts is null"
                " and not (send_id = any(%s))", (run_id, course_ids + security_ids))
    con.commit()
    return {"rows": rows, "briefs": briefs, "alerts": alerts, "news": news,
            "security_ids": security_ids}


def send_digests(con, run_id: int, as_of: date, client, cfg: dict,
                 alerts: list[dict] | None = None, news: list[dict] | None = None) -> dict:
    """Post the run's course and security digests; return the run's send counts.

    `cfg` is `load_digest_config()`'s shape. Course topics come from `select_topics`; the
    first message lists every one (course_blocks), and each topic with a brief in this run
    gets the rendered brief as a threaded reply. Alerts and "in the news" topics default to
    `select_alerts` and `security_news`, and go in one security message. Alerts and news
    passed in (computed before the lock, as the pipeline does) are re-checked under it: an
    advisory or news topic already posted by any run up to `as_of`, including another run of
    the same day, is left out, so each is posted once.

    Order: every `sends` row (`status` 'pending', with `score_at_send`, `mentions_at_send`
    and, for advisories, `payload = send_payload(alert)`) is stored and committed in one
    transaction, then messages are posted, then each row gets its digest's parent message ts
    as `slack_ts` and `status` 'sent'. Sent means posted: every resend rule counts only rows
    with a `slack_ts`.

    One day's sends run one at a time (a session advisory lock on `as_of`), so two runs of
    the same day can't both post. A digest of this run that is already posted is not posted
    again (Review Focus 2); one that isn't (failed, or pending after a crash) is retried,
    reusing its rows. Nothing is posted for empty lists.

    The two digests are independent: if one raises, its unposted rows are marked 'failed'
    and the other is still posted. A Slack or network error is logged and shows in
    `failed`; any other error is re-raised once both digests have been tried. Returns the
    run's `course` and `security` row counts, its `failed` rows, and `posted` (whether this
    call stored rows and tried to post them). Raises ValueError, storing nothing, when a
    channel in `cfg["slack"]` is empty. Commits (including any open transaction of the
    caller's, so the inserts run in a transaction of their own).
    """
    channels = cfg.get("slack") or {}
    for key in ("course_channel", "security_channel"):
        if not channels.get(key):
            raise ValueError(f"slack.{key} is not set in config/sources.yaml")
    lock = (LOCK_NAMESPACE, as_of.toordinal())

    con.commit()  # start a real transaction below, not a savepoint in the caller's
    con.execute("select pg_advisory_lock(%s, %s)", lock)
    con.commit()
    try:
        try:
            todo = _prepare(con, run_id, as_of, cfg, alerts, news)
        except BaseException:
            con.rollback()
            raise
        digests = []
        if todo["rows"]:
            digests.append(("course", [r["send_id"] for r in todo["rows"]], lambda: _send_course(
                con, client, channels["course_channel"], todo["rows"], as_of, todo["briefs"])))
        if todo["security_ids"]:
            digests.append(("security", todo["security_ids"], lambda: _send_security(
                con, client, channels["security_channel"], todo["alerts"], todo["news"],
                todo["security_ids"], as_of)))
        errors = []
        for kind, ids, send in digests:
            try:
                send()
            except Exception as e:
                _fail(con, ids)
                log.exception("the %s digest for %s was not fully posted", kind, as_of)
                if not isinstance(e, (SlackClientError, OSError)):
                    errors.append(e)
        if errors:
            raise errors[0]
        return {**_counts(con, run_id), "posted": bool(digests)}
    finally:
        _unlock(con, lock)


def _unlock(con, lock: tuple[int, int]) -> None:
    """Release the day's lock. On a dead connection this fails; it is only logged, so an
    error already propagating isn't replaced (the server drops the lock with the session)."""
    try:
        con.rollback()
        con.execute("select pg_advisory_unlock(%s, %s)", lock)
        con.commit()
    except Exception as e:
        log.warning("digest lock %s not released (unlock failed): %s", lock, e)
