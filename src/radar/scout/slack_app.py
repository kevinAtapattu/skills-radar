"""The scout's Slack app: approve/reject buttons on the course digest (Bolt, Socket Mode).

Spec: docs/superpowers/specs/2026-12-10-scout-design.md §6.8 (approval → deep dive) and §6.10.
Every click is stored in `decisions`; the latest click on a send sets its `status`. An approve
queues a deep dive while the topic has none yet; Write brief queues a brief. `radar-scout slack`
puts those jobs on briefs.write-queue (`queues.enqueue_job`) when REDIS_URL is set, where the
scout worker runs them with `run_job`; otherwise `inline_enqueue` runs them in the listener
thread, after the click is acked.
The scout has its own Slack app, so this process never sees the reach bot's clicks.
"""
import logging
import re
from collections.abc import Callable

from slack_bolt import App
from slack_sdk.errors import SlackClientError

from radar.common import slack
from radar.scout import brief as briefs

ACTION_IDS = ("approve", "reject", "too_early", "already_covered", "write_brief")
# The decision each button records in sends.status; write_brief is a request, not a decision.
STATUS = {"approve": "approved", "reject": "rejected", "too_early": "too_early",
          "already_covered": "already_covered"}
LABEL = {"approve": "Approved", "reject": "Rejected", "too_early": "Too early",
         "already_covered": "Already covered", "write_brief": "Brief requested"}
QUEUE = "briefs.write-queue"
LOCK_NAMESPACE = 133093  # pg_advisory_xact_lock(namespace, topic_id): one topic's clicks in turn
STATUS_PREFIX = "→ "     # the digest line's last line shows the latest click
_USER_ID = re.compile(r"^[UW][A-Z0-9]+$")

Enqueue = Callable[[str, dict], None]

log = logging.getLogger(__name__)

_HAS_DEEP_DIVE = "select 1 from briefs where topic_id = %s and kind = 'deep_dive' limit 1"


def record_decision(con, send_id: int, action: str, slack_user: str) -> bool:
    """Store a click; return True when it is an `approve` and the topic has no deep dive yet
    (in any run), i.e. the caller should queue one.

    An approve whose deep dive was refused (web search not approved) or failed doesn't use
    the topic's deep dive up: the next approve returns True again. Two approves before the
    deep dive is written both return True; `write_deep_dive` stores one per topic and run.
    Appends (`send_id`, `action`, `slack_user`) to `decisions`. A decision (every action but
    `write_brief`) also sets the send's `status`, `decided_at` and `decided_by`, so the latest
    click wins; clicks on one topic are serialised with an advisory lock. Raises ValueError
    for an unknown action and LookupError for a send that doesn't exist or isn't a course
    send (security and news sends have no buttons). Commits.
    """
    if action not in ACTION_IDS:
        raise ValueError(f"unknown action {action!r}")
    con.commit()  # a real transaction below, not a savepoint in the caller's
    try:
        send = con.execute("select topic_id, kind from sends where send_id = %s",
                           (send_id,)).fetchone()
        if send is None or send["kind"] != "course" or send["topic_id"] is None:
            raise LookupError(f"no course send {send_id}")
        con.execute("select pg_advisory_xact_lock(%s, %s)", (LOCK_NAMESPACE, send["topic_id"]))
        queue = action == "approve" and con.execute(
            _HAS_DEEP_DIVE, (send["topic_id"],)).fetchone() is None
        # clock_timestamp(), not now(): a click that waited for the lock is stamped after it.
        con.execute("insert into decisions (send_id, action, slack_user, at)"
                    " values (%s, %s, %s, clock_timestamp())", (send_id, action, slack_user))
        if action in STATUS:
            con.execute("update sends set status = %s, decided_at = clock_timestamp(),"
                        " decided_by = %s where send_id = %s",
                        (STATUS[action], slack_user, send_id))
        con.commit()
    except BaseException:
        con.rollback()
        raise
    return queue


# --- the digest line -----------------------------------------------------------------------

def status_line(action: str, slack_user: str) -> str:
    """`→ _Approved by <@U123>_`; a user ID that doesn't look like one shows as "someone"."""
    who = f"<@{slack_user}>" if _USER_ID.match(slack_user or "") else "someone"
    return f"{STATUS_PREFIX}_{LABEL[action]} by {who}_"


def mark_line(blocks: list[dict], send_id: int, line: str) -> list[dict]:
    """`blocks` with the send's `topic-<send_id>` section ending in `line` (replacing an
    earlier status line). Other blocks are unchanged."""
    out = []
    for block in blocks:
        if block.get("block_id") == f"topic-{send_id}":
            text = block["text"]["text"].split("\n")
            text = [t for t in text if not t.startswith(STATUS_PREFIX)] + [line]
            block = {**block, "text": {**block["text"], "text": "\n".join(text)}}
        out.append(block)
    return out


# --- handlers ------------------------------------------------------------------------------

def handle_click(con_factory: Callable, enqueue: Enqueue, client, body: dict) -> None:
    """Record one button click, show it on the digest line, then queue any job.

    The job carries the `run_id` of the send's brief (the send's own run when it has none:
    a Write brief click, or a brief that failed) and the `send_id` (where to reply). The
    line update is best-effort: if Slack refuses it, the job is still queued.
    """
    action = body["actions"][0]
    action_id, send_id, user = action["action_id"], int(action["value"]), body["user"]["id"]
    con = con_factory()
    try:
        queue_deep_dive = record_decision(con, send_id, action_id, user)
        send = con.execute("select s.topic_id, coalesce(b.run_id, s.run_id) as run_id"
                           " from sends s left join briefs b using (brief_id)"
                           " where s.send_id = %s", (send_id,)).fetchone()
        con.commit()
    finally:
        con.close()

    message = body.get("message") or {}
    if message.get("blocks"):
        try:
            slack.update(client, body["channel"]["id"], message["ts"],
                         message.get("text") or "",
                         blocks=mark_line(message["blocks"], send_id,
                                          status_line(action_id, user)))
        except (SlackClientError, OSError):
            log.exception("digest line for send %s not updated", send_id)

    job = {"topic_id": send["topic_id"], "run_id": send["run_id"], "send_id": send_id}
    if action_id == "write_brief":
        enqueue(QUEUE, {"kind": "brief", **job})
    elif queue_deep_dive:
        enqueue(QUEUE, {"kind": "deep_dive", **job})


def build_app(con_factory: Callable, enqueue: Enqueue | None = None, client=None,
              **app_kwargs) -> App:
    """A Bolt app with a handler for each of ACTION_IDS.

    `con_factory()` opens a database connection per click (closed after). `enqueue(queue,
    job)` defaults to `inline_enqueue(con_factory, client)`. `client` (a WebClient, default
    `web_client()`) is used for every Slack call; `app_kwargs` go to `App`. Each handler acks
    first, so Slack gets its answer within 3 seconds, then does the work (Bolt runs it in a
    worker thread unless `process_before_response=True`, which tests use).
    """
    client = client or slack.web_client()
    enqueue = enqueue or inline_enqueue(con_factory, client)
    app = App(client=client, **app_kwargs)

    def on_click(ack, body):
        ack()
        handle_click(con_factory, enqueue, client, body)

    for action_id in ACTION_IDS:
        app.action(action_id)(on_click)
    return app


# --- brief jobs (run inline here, or by the briefs.write-queue worker) -----------------------

_SCORE_ROW = """
select t.name, t.topic_type, s.priority, s.n, s.u, s.r, s.t, s.coverage, s.stage, s.labels,
       s.breakdown
from topic_scores s join topics t using (topic_id)
where s.run_id = %s and s.topic_id = %s
"""


def run_job(con, client, job: dict) -> None:
    """Write the job's brief or deep dive and post it threaded under the send's digest.

    A deep dive that isn't allowed (RuntimeError: web search not approved) or has no brief
    in that run (LookupError) gets a short reply instead; so does any other failure, which
    is also logged. A written brief is linked to the send (`sends.brief_id`).
    """
    send = con.execute("select channel, slack_ts from sends where send_id = %s",
                       (job["send_id"],)).fetchone()
    con.commit()
    if send is None or not send["slack_ts"]:
        log.warning("send %s has no Slack message; nothing posted for %s", job["send_id"], job)
        return
    channel, thread = send["channel"], send["slack_ts"]
    topic_id, run_id = job["topic_id"], job["run_id"]
    try:
        if job["kind"] == "deep_dive":
            brief_id = briefs.write_deep_dive(con, topic_id, run_id)
            body = con.execute("select body from briefs where brief_id = %s",
                               (brief_id,)).fetchone()["body"]
            text, fallback = briefs.render_deep_dive(body), "Deep dive"
        else:
            brief_id = briefs.write_brief(con, topic_id, run_id)
            con.execute("update sends set brief_id = %s where send_id = %s",
                        (brief_id, job["send_id"]))
            body = con.execute("select body from briefs where brief_id = %s",
                               (brief_id,)).fetchone()["body"]
            row = con.execute(_SCORE_ROW, (run_id, topic_id)).fetchone()
            text, fallback = briefs.render_brief(row, row, body, []), f"Brief: {row['name']}"
        con.commit()
    except RuntimeError as e:
        con.rollback()
        if job["kind"] == "deep_dive":  # write_deep_dive: web search not approved
            log.warning("job %s: %s", job, e)
            reply = "Deep dives need web search approval (SKILLS-133084), so none was written."
        else:
            log.exception("job %s failed", job)
            reply = f"Couldn't write the {_what(job)}; see the scout logs."
        slack.post(client, channel, reply, thread_ts=thread)
        return
    except LookupError as e:
        con.rollback()
        log.warning("job %s: %s", job, e)
        slack.post(client, channel, f"Couldn't write the {_what(job)}: {e}.", thread_ts=thread)
        return
    except Exception:
        con.rollback()
        log.exception("job %s failed", job)
        slack.post(client, channel, f"Couldn't write the {_what(job)}; see the scout logs.",
                   thread_ts=thread)
        return
    slack.post_long(client, channel, text, thread_ts=thread, fallback=fallback)


def _what(job: dict) -> str:
    return "deep dive" if job["kind"] == "deep_dive" else "brief"


def inline_enqueue(con_factory: Callable, client) -> Enqueue:
    """An `enqueue` that runs each `briefs.write-queue` job at once on a new connection."""
    def enqueue(queue: str, job: dict) -> None:
        if queue != QUEUE:
            raise ValueError(f"unknown queue {queue!r}")
        con = con_factory()
        try:
            run_job(con, client, job)
        finally:
            con.close()
    return enqueue
