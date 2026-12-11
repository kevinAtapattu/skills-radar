import json
import re
from datetime import UTC, date, datetime, time, timedelta

import pytest
from psycopg.types.json import Jsonb

from radar.scout import brief
from radar.scout.brief import render_brief, render_deep_dive, write_brief, write_deep_dive
from radar.scout.items import RawItem, save_items
from radar.scout.runs import start_run

AS_OF = date(2026, 12, 9)
END = datetime.combine(AS_OF + timedelta(days=1), time(), UTC)  # midnight after as_of


# --- fixtures ----------------------------------------------------------------------------

def _topic(con, name="Jev", description="A typed decision model.", aliases=("jev model",),
           topic_type="model_release") -> int:
    return con.execute(
        "insert into topics (name, canonical_name, aliases, kind, topic_type, description,"
        " first_seen) values (%s, %s, %s, 'course', %s, %s, %s) returning topic_id",
        (name, name.lower(), list(aliases), topic_type, description, AS_OF),
    ).fetchone()["topic_id"]


def _item(con, run_id, topic_id, ext, created_at, title=None, text="", url=None) -> int:
    save_items(con, run_id, [RawItem(
        source="hn", external_id=ext, url=url or f"https://example.com/{ext}",
        title=title or f"Story {ext}", text=text, created_at=created_at, metrics={},
        author_hash=None)])
    item_id = con.execute("select item_id from raw_items where external_id = %s",
                          (ext,)).fetchone()["item_id"]
    con.execute("insert into item_topics (item_id, topic_id) values (%s, %s)",
                (item_id, topic_id))
    return item_id


def _setup(con, n_items=3):
    run_id = start_run(con, AS_OF, "live")
    tid = _topic(con)
    ids = [_item(con, run_id, tid, f"s{i}", END - timedelta(hours=i + 1)) for i in range(n_items)]
    con.commit()
    return run_id, tid, ids


class FakeLLM:
    """Records ask_json calls and returns `reply`."""

    def __init__(self, reply):
        self.reply = reply
        self.calls = []

    def __call__(self, system, prompt, schema, effort="low", max_tokens=4000):
        self.calls.append({"system": system, "prompt": prompt, "schema": schema,
                           "effort": effort, "max_tokens": max_tokens})
        return self.reply


def _reply(item_ids, who="Data scientists who ship ML models.",
           outline=("Install Jev", "Load a dataset", "Ask a typed question",
                    "Compare calibration")):
    return {"why_rising": [{"text": f"reason {i}", "item_id": i} for i in item_ids],
            "who": who, "lab_outline": list(outline)}


def _shown_items(prompt: str) -> list[dict]:
    return json.loads(re.search(r"<items>\n(.*)\n</items>", prompt, re.S).group(1))


def _brief_row(con, brief_id):
    return con.execute("select * from briefs where brief_id = %s", (brief_id,)).fetchone()


# --- write_brief -------------------------------------------------------------------------

def test_brief_drops_unknown_item_ids(db, monkeypatch):
    run_id, tid, ids = _setup(db)
    fake = FakeLLM(_reply([ids[0], 999999, ids[1]]))
    monkeypatch.setattr(brief, "ask_json", fake)

    row = _brief_row(db, write_brief(db, tid, run_id))

    assert [w["item_id"] for w in row["body"]["why_rising"]] == [ids[0], ids[1]]
    assert row["body"]["why_rising"][0]["url"] == "https://example.com/s0"
    assert "note" not in row["body"]
    assert (row["kind"], row["prompt"], row["topic_id"], row["run_id"]) == \
        ("brief", "brief_v1", tid, run_id)
    assert fake.calls[0]["effort"] == "medium"
    assert fake.calls[0]["max_tokens"] == 4000
    assert fake.calls[0]["schema"] is brief.BRIEF_SCHEMA
    assert "Jev" in fake.calls[0]["prompt"] and "A typed decision model." in fake.calls[0]["prompt"]


def test_brief_items_are_days_0_to_6_up_to_as_of_newest_first(db, monkeypatch):
    run_id = start_run(db, AS_OF, "live")
    tid, other = _topic(db), _topic(db, name="Other")
    day6 = END - timedelta(days=7)  # start of as_of - 6
    inside = [_item(db, run_id, tid, "first", day6),
              _item(db, run_id, tid, "last", END - timedelta(seconds=1))]
    _item(db, run_id, tid, "too_old", day6 - timedelta(seconds=1))
    _item(db, run_id, tid, "future", END)
    _item(db, run_id, other, "other_topic", END - timedelta(hours=1))
    db.commit()
    fake = FakeLLM(_reply(inside))
    monkeypatch.setattr(brief, "ask_json", fake)

    write_brief(db, tid, run_id)

    assert [i["item_id"] for i in _shown_items(fake.calls[0]["prompt"])] == inside[::-1]


def test_brief_shows_at_most_30_items_with_plain_title_and_300_char_excerpt(db, monkeypatch):
    run_id = start_run(db, AS_OF, "live")
    tid = _topic(db)
    ids = [_item(db, run_id, tid, f"s{i}", END - timedelta(hours=i + 1),
                 title="Jev &amp; <i>friends</i>", text="<p>" + "x" * 400)
           for i in range(32)]
    db.commit()
    fake = FakeLLM(_reply(ids[:2]))
    monkeypatch.setattr(brief, "ask_json", fake)

    write_brief(db, tid, run_id)

    shown = _shown_items(fake.calls[0]["prompt"])
    assert [i["item_id"] for i in shown] == ids[:30]  # newest 30
    assert shown[0] == {"item_id": ids[0], "source": "hn", "title": "Jev & friends",
                        "url": "https://example.com/s0", "text": "x" * 300}


def test_brief_items_carry_their_source(db, monkeypatch):
    run_id, tid, ids = _setup(db, n_items=1)
    save_items(db, run_id, [RawItem(
        source="github", external_id="acme/jev", url="https://github.com/acme/jev",
        title="acme/jev: A typed decision model", text="A typed decision model",
        created_at=END - timedelta(minutes=5), metrics={"stars": 80, "license": "MIT"},
        author_hash=None)])
    repo = db.execute("select item_id from raw_items where source = 'github'").fetchone()["item_id"]
    db.execute("insert into item_topics (item_id, topic_id) values (%s, %s)", (repo, tid))
    db.commit()
    fake = FakeLLM(_reply([repo, ids[0]]))
    monkeypatch.setattr(brief, "ask_json", fake)

    write_brief(db, tid, run_id)

    shown = _shown_items(fake.calls[0]["prompt"])
    assert [(i["item_id"], i["source"]) for i in shown] == [(repo, "github"), (ids[0], "hn")]


def test_brief_prompt_covers_hn_and_github():
    system = (brief.PROMPTS / f"{brief.BRIEF_PROMPT}.md").read_text()
    assert "Items are Hacker News stories from" not in system
    assert "GitHub repositories" in system and "{item_id, source, title, url, text}" in system


def test_brief_with_fewer_than_two_cited_sources_is_stored_with_note(db, monkeypatch):
    run_id, tid, ids = _setup(db)
    monkeypatch.setattr(brief, "ask_json", FakeLLM(_reply([ids[0], 424242])))

    body = _brief_row(db, write_brief(db, tid, run_id))["body"]

    assert [w["item_id"] for w in body["why_rising"]] == [ids[0]]
    assert body["note"] == "few cited sources"


def test_write_brief_is_idempotent_per_topic_and_run(db, monkeypatch):
    run_id, tid, ids = _setup(db)
    fake = FakeLLM(_reply(ids[:2]))
    monkeypatch.setattr(brief, "ask_json", fake)

    first = write_brief(db, tid, run_id)
    second = write_brief(db, tid, run_id)

    assert first == second
    assert len(fake.calls) == 1
    assert db.execute("select count(*) as n from briefs").fetchone()["n"] == 1


def test_write_brief_concurrent_insert_returns_the_stored_brief(db, monkeypatch):
    """Two workers both see no brief and both call the LLM: the second insert does nothing
    and returns the first worker's brief, so there is one brief per topic, run and kind."""
    run_id, tid, ids = _setup(db)
    monkeypatch.setattr(brief, "ask_json", FakeLLM(_reply(ids[:2])))
    first = write_brief(db, tid, run_id)
    monkeypatch.setattr(brief, "_existing", lambda *a: None)  # the race: the check missed it

    second = write_brief(db, tid, run_id)

    assert second == first
    assert db.execute("select count(*) as n from briefs").fetchone()["n"] == 1


# --- render_brief ------------------------------------------------------------------------

TOPIC = {"name": "Jev", "topic_type": "model_release"}


def _score_row(catalog_source="curator", coverage="partial"):
    return {
        "priority": 0.3125, "n": 0.951, "u": 0.5376, "r": 0.6112, "t": 1.0,
        "coverage": coverage, "stage": "sweet spot", "labels": ["model_release", "noise?"],
        "breakdown": {
            "priority": 0.3125,
            "urgency": {"r": 9, "lam": 0.3, "daily": [1, 0, 2, 0, 3, 3, 3], "n_sources": 2,
                        "sources": ["hn", "reddit"], "g": 0.5323, "p": 0.5714, "b": 0.5,
                        "z": 5.876, "u": 0.5376},
            "newness": {"prior_year": 12, "n": 0.951},
            "relevance": {"teachable": 0.6667, "learn_intent": 0.3333, "gap": 0.5,
                          "demand": 0.0, "r": 0.6112},
            "topic_type": {"type": "model_release", "t": 1.0},
            "evidence": {"items": 5, "authors": 4},
            "stage_inputs": {},
            "coverage_items": [],
            "catalog_source": catalog_source,
            "catalog_snapshot": None,
        },
    }


BODY = {
    "why_rising": [
        {"text": "Early access opened.", "item_id": 1, "url": "https://example.com/a",
         "title": "Jev early access"},
        {"text": "Open-weight copies appeared.", "item_id": 2, "url": "https://example.com/b",
         "title": "Jev weights"},
    ],
    "who": "ML engineers.",
    "lab_outline": ["Install Jev", "Load a dataset", "Ask a typed question",
                    "Compare calibration"],
}


def test_render_shows_breakdown_from_scores_not_llm():
    body = {**BODY, "who": "Priority 9.99, urgency 7.77. ML engineers."}
    text = render_brief(TOPIC, _score_row(), body, [])
    # The LLM's fake numbers stay inside its own prose; every score line comes from the row.
    for line in text.splitlines():
        if "9.99" in line or "7.77" in line:
            assert line.startswith("*Who:*"), line
    assert "*Priority* 0.31 = N 0.95 · U 0.54 · R 0.61 · T 1.00" in text
    assert "r 9 · λ 0.30 · g 0.53 · p 0.57 · b 0.50 · z 5.88" in text
    assert "prior year 12 · teachable 0.67 · learn intent 0.33 · gap 0.50" in text


def test_render_brief_layout():
    text = render_brief(TOPIC, _score_row(), BODY, [{"name": "Intro to Jev"}])
    assert text.startswith("*Jev* (model_release)")
    assert "Stage: sweet spot · Labels: model_release, noise?" in text
    assert "• Early access opened. <https://example.com/a|Jev early access>" in text
    assert "*Who:* ML engineers." in text
    assert "1. Install Jev\n2. Load a dataset\n3. Ask a typed question\n4. Compare calibration" \
        in text


def test_render_escapes_llm_and_item_text():
    body = {
        "why_rising": [{"text": "Beats <b>GPT</b> & co", "item_id": 1,
                        "url": "https://example.com/a?x=1&y=2",
                        "title": "Vec<T> & <script>"}],
        "who": "Devs <who> & ops",
        "lab_outline": ["Run `a > b`", "Use <tag>", "Step & three", "Four"],
    }
    topic = {"name": "Jev <beta> & co", "topic_type": None}
    text = render_brief(topic, _score_row(), body, [{"name": "Course <1> & 2"}])
    assert "*Jev &lt;beta&gt; &amp; co* (type unknown)" in text
    assert "Beats &lt;b&gt;GPT&lt;/b&gt; &amp; co" in text
    assert "<https://example.com/a?x=1&amp;y=2|Vec&lt;T&gt; &amp; &lt;script&gt;>" in text
    assert "Devs &lt;who&gt; &amp; ops" in text
    assert "1. Run `a &gt; b`" in text and "2. Use &lt;tag&gt;" in text
    assert "Course &lt;1&gt; &amp; 2" in text
    assert "<script>" not in text and "<tag>" not in text


def test_render_catalog_not_checked():
    text = render_brief(TOPIC, _score_row(catalog_source=None, coverage="none"), BODY, [])
    assert "Catalog: not checked" in text


def test_render_catalog_lists_up_to_three_matches():
    items = [{"name": f"Course {i}"} for i in range(5)]
    text = render_brief(TOPIC, _score_row(coverage="partial"), BODY, items)
    assert "Catalog: partial (Course 0; Course 1; Course 2)" in text
    assert "Course 3" not in text
    assert "Catalog: none" in render_brief(TOPIC, _score_row(coverage="none"), BODY, [])


def test_render_catalog_names_default_to_the_breakdown():
    row = _score_row(coverage="covered")
    row["breakdown"]["coverage_items"] = [{"name": "Jev basics", "skills": []}]
    assert "Catalog: covered (Jev basics)" in render_brief(TOPIC, row, BODY, [])


def test_render_shows_unknown_prior_year():
    row = _score_row()
    row["breakdown"]["newness"]["prior_year"] = None
    assert "prior year unknown" in render_brief(TOPIC, row, BODY, [])


# --- deep dive ---------------------------------------------------------------------------

def _store_brief(con, tid, run_id, outline=("Install Jev", "Ask a typed question")):
    con.execute("insert into briefs (topic_id, run_id, kind, body, prompt)"
                " values (%s, %s, 'brief', %s, 'brief_v1')",
                (tid, run_id, Jsonb({"why_rising": [], "who": "x", "lab_outline": list(outline)})))
    con.commit()


def _no_research(prompt, max_searches=10):
    raise AssertionError("research must not be called")


@pytest.mark.parametrize("flag", [None, "0", "true"])
def test_deep_dive_blocked_without_flag(db, monkeypatch, flag):
    run_id, tid, _ = _setup(db)
    _store_brief(db, tid, run_id)
    if flag is None:
        monkeypatch.delenv("SCOUT_WEB_SEARCH", raising=False)
    else:
        monkeypatch.setenv("SCOUT_WEB_SEARCH", flag)
    monkeypatch.setattr(brief, "research", _no_research)

    with pytest.raises(RuntimeError, match="^web search not approved for scout$"):
        write_deep_dive(db, tid, run_id)
    assert db.execute("select count(*) as n from briefs where kind = 'deep_dive'"
                      ).fetchone()["n"] == 0


def test_deep_dive_stored_when_allowed_and_idempotent(db, monkeypatch):
    run_id, tid, _ = _setup(db)
    _store_brief(db, tid, run_id)
    monkeypatch.setenv("SCOUT_WEB_SEARCH", "1")
    prompts = []

    def fake_research(prompt, max_searches=10):
        prompts.append(prompt)
        return "Jev is in early access (https://example.com/jev)."

    monkeypatch.setattr(brief, "research", fake_research)

    first = write_deep_dive(db, tid, run_id)
    second = write_deep_dive(db, tid, run_id)

    assert first == second and len(prompts) == 1
    row = _brief_row(db, first)
    assert (row["kind"], row["prompt"], row["topic_id"], row["run_id"]) == \
        ("deep_dive", "deep_dive_v1", tid, run_id)
    assert row["body"] == {"text": "Jev is in early access (https://example.com/jev)."}
    for part in ["Jev", "A typed decision model.", "jev model", "Install Jev",
                 "Ask a typed question"]:
        assert part in prompts[0], part
    assert "{name}" not in prompts[0] and "{lab_outline}" not in prompts[0]


def test_deep_dive_needs_a_brief(db, monkeypatch):
    run_id, tid, _ = _setup(db)
    monkeypatch.setenv("SCOUT_WEB_SEARCH", "1")
    monkeypatch.setattr(brief, "research", _no_research)
    with pytest.raises(LookupError):
        write_deep_dive(db, tid, run_id)


def test_render_deep_dive_escapes():
    assert render_deep_dive({"text": "Use <b>Jev</b> & more"}) == \
        "Use &lt;b&gt;Jev&lt;/b&gt; &amp; more"
