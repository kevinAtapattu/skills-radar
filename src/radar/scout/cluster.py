"""Assign collected items to topics: inherit a topic by URL, else ask the LLM in batches.

Spec: docs/superpowers/specs/2026-12-10-scout-design.md §6.4. Writes `item_topics` (topic_id
null for non-tech items) and `topics` (via topics.create_or_merge). Only items that meet their
source's threshold in config/sources.yaml by `as_of` are clustered (HN comments or points,
GitHub stars); the rest wait for a later run.
"""
from collections.abc import Callable
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path

from radar.common.config import load_config
from radar.common.llm import ask_json
from radar.scout.text import plain, prompt_data
from radar.scout.topics import create_or_merge

# Repo root is three levels above src/radar/scout/, so this works from any cwd.
PROMPT_FILE = Path(__file__).resolve().parents[3] / "prompts" / "cluster_v1.md"
TOPIC_TYPES = ["framework_tool", "technique", "model_release", "concept", "news"]
OFFER_DAYS = 60    # topics with an item this recent are offered to the LLM
OFFER_MAX = 300
TEXT_CHARS = 300   # excerpt length shown to the LLM
MAX_TOKENS = 16000  # a 100-item reply with many new topics exceeds ask_json's 4000 default

_NEW_TOPIC = {
    "type": "object",
    "properties": {
        "name": {"type": "string"},
        "description": {"type": "string"},
        "kind": {"type": "string", "enum": ["course", "security"]},
        "topic_type": {"type": "string", "enum": TOPIC_TYPES},
    },
    "required": ["name", "description", "kind", "topic_type"],
    "additionalProperties": False,
}
# Nullable fields use anyOf with {"type": "null"}, the form the Anthropic SDK itself emits.
SCHEMA = {
    "type": "object",
    "properties": {"items": {"type": "array", "items": {
        "type": "object",
        "properties": {
            "item_id": {"type": "integer"},
            "tech": {"type": "boolean"},
            "topic_id": {"anyOf": [{"type": "integer"}, {"type": "null"}]},
            "new_topic": {"anyOf": [_NEW_TOPIC, {"type": "null"}]},
        },
        "required": ["item_id", "tech", "topic_id", "new_topic"],
        "additionalProperties": False,
    }}},
    "required": ["items"],
    "additionalProperties": False,
}

# HN: comments are counted only up to `as_of`; points are today's totals, so only live runs
# use them. GitHub: stars are today's totals too, so only live runs. Advisories never qualify.
_CANDIDATES = """
select r.item_id, r.source, r.title, r.text from raw_items r
where r.created_at < %(end)s
  and not exists (select 1 from item_topics t where t.item_id = r.item_id)
  and ((r.source = 'hn'
        and (coalesce((select sum(a.comments) from item_activity a
                       where a.item_id = r.item_id and a.day <= %(as_of)s), 0) >= %(min_comments)s
             or (%(live)s and coalesce((r.metrics->>'points')::numeric, 0) >= %(min_points)s)))
       or (%(live)s and r.source = 'github'
           and coalesce((r.metrics->>'stars')::numeric, 0) >= %(min_stars)s))
order by r.created_at, r.item_id
"""

# An item takes the topic of the earliest other item with the same URL that has one.
_INHERIT = """
insert into item_topics (item_id, topic_id)
select distinct on (c.item_id) c.item_id, t.topic_id
from raw_items c
join raw_items r on r.url_norm = c.url_norm and r.item_id <> c.item_id and r.created_at < %(end)s
join item_topics t on t.item_id = r.item_id and t.topic_id is not null
where c.item_id = any(%(ids)s)
order by c.item_id, r.created_at, r.item_id
returning item_id
"""

_OFFERED = """
select t.topic_id, t.name, t.aliases from topics t
join item_topics it using (topic_id)
join raw_items r using (item_id)
where r.created_at >= %(start)s and r.created_at < %(end)s
group by t.topic_id
order by count(*) desc, max(r.created_at) desc, t.topic_id
limit %(limit)s
"""


def _prompt(topics: list[dict], items: list[dict]) -> str:
    offered = [{"topic_id": t["topic_id"], "name": t["name"], "aliases": t["aliases"] or []}
               for t in topics]
    shown = [{"item_id": i["item_id"], "source": i["source"], "title": plain(i["title"]),
              "text": plain(i["text"], TEXT_CHARS)} for i in items]
    return (f"Known topics:\n<topics>\n{prompt_data(offered)}\n</topics>\n\n"
            f"Items:\n<items>\n{prompt_data(shown)}\n</items>")


def _assign(con, item_id: int, topic_id: int | None) -> None:
    con.execute("insert into item_topics (item_id, topic_id) values (%s, %s)"
                " on conflict (item_id) do nothing", (item_id, topic_id))


def candidates(con, run_id: int, as_of: date) -> list[dict]:
    """Unassigned HN and GitHub items created by `as_of` that meet the config/sources.yaml
    thresholds.

    HN: comments count up to `as_of`; points count only in live runs (they are today's
    totals). GitHub: `stars >= github.min_stars`, only in live runs (stars are today's
    totals; no GitHub item qualifies without the setting).
    Rows have `item_id`, `source`, `title` and `text`, oldest first.
    """
    end = datetime.combine(as_of + timedelta(days=1), time(), UTC)
    mode = con.execute("select mode from runs where run_id = %s", (run_id,)).fetchone()["mode"]
    sources = load_config("sources")
    hn = sources["hn"]
    return con.execute(_CANDIDATES, {
        "end": end, "as_of": as_of, "live": mode == "live",
        "min_comments": hn["min_comments"], "min_points": hn["min_points"],
        "min_stars": (sources.get("github") or {}).get("min_stars"),
    }).fetchall()


def cluster(con, run_id: int, as_of: date, prior_fn: Callable[[list[str], date], int],
            batch_size: int = 100) -> dict:
    """Assign this run's candidate items to topics, creating topics as needed.

    `prior_fn(terms, before)` returns past mentions of a new topic's name (e.g.
    `hn.prior_mentions` bound to a client). Commits after URL inheritance and after each LLM
    batch, so a failure part-way keeps the batches already paid for.

    Returns counts: `assigned` (items given a topic, by URL or LLM), `created` (new topics),
    `dropped` (non-tech items) and `unassigned` (items the LLM left without a topic; they are
    offered again next run).
    """
    end = datetime.combine(as_of + timedelta(days=1), time(), UTC)
    found = candidates(con, run_id, as_of)

    inherited = {r["item_id"] for r in con.execute(
        _INHERIT, {"end": end, "ids": [c["item_id"] for c in found]})}
    con.commit()
    counts = {"assigned": len(inherited), "created": 0, "dropped": 0, "unassigned": 0}
    todo = [c for c in found if c["item_id"] not in inherited]

    system = PROMPT_FILE.read_text()
    priors: dict[str, int] = {}  # one prior_fn call per new name, however many items share it
    offer_start = datetime.combine(as_of - timedelta(days=OFFER_DAYS), time(), UTC)
    for start in range(0, len(todo), batch_size):
        batch = todo[start:start + batch_size]
        # Re-read each batch, so topics created by earlier batches are offered too.
        offered = con.execute(_OFFERED, {"start": offer_start, "end": end,
                                         "limit": OFFER_MAX}).fetchall()
        offered_ids = {t["topic_id"] for t in offered}
        known_ids = {r["topic_id"] for r in con.execute("select topic_id from topics")}
        reply = ask_json(system, _prompt(offered, batch), SCHEMA, max_tokens=MAX_TOKENS)
        verdicts = {}
        for v in reply["items"]:
            verdicts.setdefault(v["item_id"], v)  # the first verdict for an item wins

        for item in batch:
            v = verdicts.get(item["item_id"])
            if v is None:
                counts["unassigned"] += 1
            elif not v["tech"]:
                _assign(con, item["item_id"], None)
                counts["dropped"] += 1
            elif v["topic_id"] in offered_ids:
                _assign(con, item["item_id"], v["topic_id"])
                counts["assigned"] += 1
            elif v["new_topic"]:
                t = v["new_topic"]
                if t["name"] not in priors:
                    priors[t["name"]] = prior_fn([t["name"]], as_of)
                topic_id = create_or_merge(con, t["name"], t["description"], t["kind"],
                                           t["topic_type"], as_of, priors[t["name"]])
                if topic_id not in known_ids:
                    known_ids.add(topic_id)
                    counts["created"] += 1
                _assign(con, item["item_id"], topic_id)
                counts["assigned"] += 1
            else:
                counts["unassigned"] += 1
        con.commit()
    return counts
