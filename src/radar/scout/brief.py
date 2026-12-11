"""Topic briefs and deep dives for Skills Network data scientists (SKILLS-133091).

Spec: docs/superpowers/specs/2026-12-10-scout-design.md §6.8. A brief helps a data scientist
decide whether to build a course or lab on a rising topic; people build every course. Claude
writes only the prose (why it's rising, who, lab outline) from the topic's stored items. Every
number and the catalog coverage come from `topic_scores` in `render_brief`, never from the LLM.
Nothing here posts to Slack.
"""
import json
import os
import re
from datetime import UTC, datetime, time, timedelta
from pathlib import Path

from psycopg.types.json import Jsonb

from radar.common.llm import ask_json, research
from radar.scout.text import plain
from radar.scout.text import slack_escape as esc

# Repo root is three levels above src/radar/scout/, so this works from any cwd.
PROMPTS = Path(__file__).resolve().parents[3] / "prompts"
BRIEF_PROMPT = "brief_v1"
DEEP_DIVE_PROMPT = "deep_dive_v1"
DAYS = 7            # items from days 0-6 (as_of - 6 .. as_of)
MAX_ITEMS = 30      # newest items shown to the LLM
TEXT_CHARS = 300    # excerpt length shown to the LLM
MIN_CITED = 2       # fewer surviving why_rising entries add the "few cited sources" note
MAX_WHY = 3
MAX_STEPS = 6
CATALOG_NAMES = 3   # matching catalog items named in the coverage line
WEB_SEARCH_FLAG = "SCOUT_WEB_SEARCH"  # "1" once web search is approved (SKILLS-133084)

# Counts (2-3 reasons, 4-6 steps) are in the prompt and enforced in code: structured outputs
# don't accept array length limits above 1.
BRIEF_SCHEMA = {
    "type": "object",
    "properties": {
        "why_rising": {"type": "array", "items": {
            "type": "object",
            "properties": {"text": {"type": "string"}, "item_id": {"type": "integer"}},
            "required": ["text", "item_id"],
            "additionalProperties": False,
        }},
        "who": {"type": "string"},
        "lab_outline": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["why_rising", "who", "lab_outline"],
    "additionalProperties": False,
}

_EXISTING = """
select brief_id, body from briefs
where topic_id = %s and run_id = %s and kind = %s
order by brief_id limit 1
"""

# Unique on (topic_id, run_id, kind): of two workers writing at once, the second keeps the first.
_INSERT = """
insert into briefs (topic_id, run_id, kind, body, prompt)
values (%s, %s, %s, %s, %s)
on conflict (topic_id, run_id, kind) do nothing
returning brief_id
"""

# The topic's items from days 0-6 of the run, nothing after `as_of`, newest first.
_ITEMS = """
select r.item_id, r.source, r.title, r.url, r.text from item_topics it
join raw_items r using (item_id)
where it.topic_id = %(topic_id)s and r.created_at >= %(start)s and r.created_at < %(end)s
order by r.created_at desc, r.item_id desc
limit %(limit)s
"""


def _existing(con, topic_id: int, run_id: int, kind: str) -> dict | None:
    return con.execute(_EXISTING, (topic_id, run_id, kind)).fetchone()


def _store(con, topic_id: int, run_id: int, kind: str, body: dict, prompt: str) -> int:
    """Store the body and return its id, or the id already stored by a concurrent worker."""
    row = con.execute(_INSERT, (topic_id, run_id, kind, Jsonb(body), prompt)).fetchone()
    if row is None:
        row = con.execute(_EXISTING, (topic_id, run_id, kind)).fetchone()
    brief_id = row["brief_id"]
    con.commit()
    return brief_id


def _topic(con, topic_id: int) -> dict:
    topic = con.execute("select name, description, aliases from topics where topic_id = %s",
                        (topic_id,)).fetchone()
    if topic is None:
        raise LookupError(f"no topic {topic_id}")
    return topic


def _items(con, topic_id: int, run_id: int) -> list[dict]:
    """Up to MAX_ITEMS of the topic's items from days 0-6 of the run, as shown to the LLM."""
    as_of = con.execute("select as_of from runs where run_id = %s", (run_id,)).fetchone()["as_of"]
    end = datetime.combine(as_of + timedelta(days=1), time(), UTC)
    rows = con.execute(_ITEMS, {"topic_id": topic_id, "start": end - timedelta(days=DAYS),
                                "end": end, "limit": MAX_ITEMS}).fetchall()
    return [{"item_id": r["item_id"], "source": r["source"], "title": plain(r["title"]),
             "url": r["url"], "text": plain(r["text"], TEXT_CHARS)} for r in rows]


def _data(x) -> str:
    """`x` as JSON with `<` escaped, so item text can't close the prompt's data tags."""
    return json.dumps(x, ensure_ascii=False).replace("<", "\\u003c")


def _brief_prompt(topic: dict, items: list[dict]) -> str:
    about = {"name": topic["name"], "description": topic["description"] or ""}
    return (f"Topic:\n<topic>\n{_data(about)}\n</topic>\n\n"
            f"Items:\n<items>\n{_data(items)}\n</items>")


def write_brief(con, topic_id: int, run_id: int) -> int:
    """Write the topic's brief for the run and return its `brief_id`.

    Claude (`prompts/brief_v1.md`) sees the topic's name and description and up to
    MAX_ITEMS of its items from days 0-6 of the run. `why_rising` entries citing an item that
    wasn't shown are dropped; each kept entry stores its item's `url` and `title` for
    rendering. With fewer than MIN_CITED left, the body gets `"note": "few cited sources"`.
    If the topic already has a brief in this run, its id is returned without an LLM call.
    Commits.
    """
    done = _existing(con, topic_id, run_id, "brief")
    if done:
        return done["brief_id"]
    topic = _topic(con, topic_id)
    items = _items(con, topic_id, run_id)
    system = (PROMPTS / f"{BRIEF_PROMPT}.md").read_text()
    reply = ask_json(system, _brief_prompt(topic, items), BRIEF_SCHEMA,
                     effort="medium", max_tokens=4000)

    shown = {i["item_id"]: i for i in items}
    why = [{"text": w["text"], "item_id": w["item_id"], "url": shown[w["item_id"]]["url"],
            "title": shown[w["item_id"]]["title"]}
           for w in reply["why_rising"] if w["item_id"] in shown][:MAX_WHY]
    body = {"why_rising": why, "who": reply["who"], "lab_outline": reply["lab_outline"][:MAX_STEPS]}
    if len(why) < MIN_CITED:
        body["note"] = "few cited sources"
    return _store(con, topic_id, run_id, "brief", body, BRIEF_PROMPT)


_PLACEHOLDER = re.compile(r"\{(name|description|aliases|lab_outline)\}")


def write_deep_dive(con, topic_id: int, run_id: int) -> int:
    """Research the topic with web search and return the deep dive's `brief_id`.

    Raises RuntimeError("web search not approved for scout") unless env SCOUT_WEB_SEARCH=1;
    the caller posts that message instead. Fills `prompts/deep_dive_v1.md` with the topic
    and the lab outline of its brief in this run (LookupError if there is none), and stores
    `body={"text": ...}`. If the topic already has a deep dive in this run, its id is returned
    without another search. Commits.
    """
    if os.environ.get(WEB_SEARCH_FLAG) != "1":
        raise RuntimeError("web search not approved for scout")
    done = _existing(con, topic_id, run_id, "deep_dive")
    if done:
        return done["brief_id"]
    topic = _topic(con, topic_id)
    brief = _existing(con, topic_id, run_id, "brief")
    if brief is None:
        raise LookupError(f"no brief for topic {topic_id} in run {run_id}")
    values = {
        "name": topic["name"],
        "description": topic["description"] or "",
        "aliases": ", ".join(topic["aliases"] or []) or "none",
        "lab_outline": "\n".join(f"{n}. {step}" for n, step
                                 in enumerate(brief["body"].get("lab_outline") or [], 1)),
    }
    template = (PROMPTS / f"{DEEP_DIVE_PROMPT}.md").read_text()
    text = research(_PLACEHOLDER.sub(lambda m: values[m.group(1)], template))
    return _store(con, topic_id, run_id, "deep_dive", {"text": text}, DEEP_DIVE_PROMPT)


# --- Slack text ----------------------------------------------------------------------------

def _fmt(x) -> str:
    """A score input for display: ints as is, other numbers to 2 decimals, None as unknown."""
    if x is None:
        return "unknown"
    return str(x) if isinstance(x, int) else f"{x:.2f}"


def _link(url: str | None, text: str) -> str:
    """A Slack link, or the escaped text alone when there is no URL."""
    if not url:
        return esc(text)
    return f"<{esc(url).replace('|', '%7C')}|{esc(text or 'source')}>"


def _coverage_line(score_row: dict, breakdown: dict, coverage_items: list) -> str:
    if breakdown.get("catalog_source") is None:
        return "Catalog: not checked"
    items = coverage_items or breakdown.get("coverage_items") or []
    names = [c["name"] if isinstance(c, dict) else c.name for c in items][:CATALOG_NAMES]
    line = f"Catalog: {esc(score_row['coverage'] or 'none')}"
    return f"{line} ({'; '.join(esc(n) for n in names)})" if names else line


def render_brief(topic: dict, score_row: dict, body: dict, coverage_items: list) -> str:
    """The brief as Slack mrkdwn.

    `topic` has `name` and `topic_type`; `score_row` is the topic's `topic_scores` row;
    `body` is the stored brief body; `coverage_items` are the matching catalog items (dicts
    or `CatalogItem`s with a `name`), defaulting to the breakdown's. The priority, score inputs, stage, labels and coverage
    lines come from `score_row` only, never from `body`. Text from the LLM, the items and the
    catalog is escaped for Slack.
    """
    b = score_row.get("breakdown") or {}
    urg, new, rel = b.get("urgency", {}), b.get("newness", {}), b.get("relevance", {})
    lines = [
        f"*{esc(topic['name'])}* ({esc(topic.get('topic_type') or 'type unknown')})",
        f"*Priority* {_fmt(score_row['priority'])} = N {_fmt(score_row['n'])}"
        f" · U {_fmt(score_row['u'])} · R {_fmt(score_row['r'])} · T {_fmt(score_row['t'])}",
        f"Stage: {esc(score_row['stage'] or 'unknown')}"
        f" · Labels: {esc(', '.join(score_row['labels'] or [])) or 'none'}",
        "*Why it's rising*",
    ]
    if body.get("note"):
        lines.append(f"_{esc(body['note'])}_")
    lines += [f"• {esc(w['text'])} {_link(w.get('url'), w.get('title') or 'source')}"
              for w in body["why_rising"]]
    lines.append(f"*Who:* {esc(body['who'])}")
    lines.append("*Lab outline*")
    lines += [f"{n}. {esc(step)}" for n, step in enumerate(body["lab_outline"], 1)]
    lines.append(_coverage_line(score_row, b, coverage_items))
    lines.append(
        "_Score inputs:_ "
        f"r {_fmt(urg.get('r'))} · λ {_fmt(urg.get('lam'))} · g {_fmt(urg.get('g'))}"
        f" · p {_fmt(urg.get('p'))} · b {_fmt(urg.get('b'))} · z {_fmt(urg.get('z'))}"
        f" · prior year {_fmt(new.get('prior_year'))} · teachable {_fmt(rel.get('teachable'))}"
        f" · learn intent {_fmt(rel.get('learn_intent'))} · gap {_fmt(rel.get('gap'))}")
    return "\n".join(lines)


def render_deep_dive(body: dict) -> str:
    """The stored deep dive as Slack text, escaped."""
    return esc(body["text"])
