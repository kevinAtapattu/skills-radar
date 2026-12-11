import math
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta

import pytest

from radar.scout.items import RawItem, save_activity, save_items
from radar.scout.runs import start_run
from radar.scout.score import (
    learn_intent,
    newness,
    relevance,
    score_topics,
    stage,
    teachable,
    urgency,
)
from radar.scout.signals import compute_signals

AS_OF = date(2026, 12, 9)
approx = pytest.approx


# --- pure functions ----------------------------------------------------------------------

def test_urgency_worked_example():
    out = urgency(9, 0.3, [1, 0, 2, 0, 3, 3, 3], 2)
    assert out["g"] == approx(0.5323, abs=1e-3)
    assert out["p"] == approx(4 / 7, abs=1e-3)  # days above lambda + 1 = 1.3
    assert out["b"] == approx(0.5, abs=1e-3)
    assert out["z"] == approx(5.876, abs=1e-3)
    assert out["u"] == approx(0.5376, abs=1e-3)


def test_four_items_on_a_zero_baseline_pass_the_significance_check():
    assert urgency(4, 0, [0, 0, 0, 0, 0, 0, 4], 1)["z"] == 4


def test_one_day_spike_scores_below_a_lasting_rise():
    assert urgency(9, 0.3, [0, 0, 0, 0, 0, 0, 9], 1)["u"] == approx(0.309, abs=1e-3)


def test_growth_is_capped_at_one_and_floored_at_zero():
    assert urgency(3000, 0, [0] * 7, 1)["g"] == 1.0
    assert urgency(0, 50, [0] * 7, 1)["g"] == 0.0


def test_newness_bounds():
    assert newness(0) == 1.0
    assert newness(5000) < 0.001
    assert newness(None) == 1.0


def test_relevance_weights():
    assert relevance(1, 1, 1, 1) == approx(1.0)
    assert relevance(0, 0, 1, 0) == approx(0.25)
    assert relevance(1, 0, 0, 0) == approx(0.35)


def test_teachable_checks():
    assert teachable([]) == 0
    assert teachable([{"url": "https://github.com/acme/jev", "title": "Jev", "text": ""}]) == \
        approx(1 / 3)
    assert teachable([{"url": "https://github.com/acme", "title": "", "text": ""}]) == 0
    for docs in ["https://docs.jev.dev/start", "https://jev.readthedocs.io/en/latest",
                 "https://jev.dev/docs/intro"]:
        assert teachable([{"url": docs, "title": "", "text": ""}]) == approx(1 / 3), docs
    assert teachable([
        {"url": "https://www.github.com/acme/jev/tree/main", "title": "", "text": ""},
        {"url": "https://docs.jev.dev", "title": "", "text": ""},
        {"url": None, "title": "Try it: uv add jev", "text": None},
    ]) == approx(1.0)


def test_install_hint_is_read_from_unescaped_text():
    # HN stores story text as HTML; the hint is split by a tag and the space is an entity.
    item = {"url": None, "title": "Jev", "text": "<p>Run <code>pip</code>&#x20;install jev"}
    assert teachable([item]) == approx(1 / 3)
    assert teachable([{"url": None, "title": "Jev", "text": "<p>npx&nbsp;create-jev"}]) == \
        approx(1 / 3)


def test_npm_is_not_an_install_hint():
    assert teachable([{"url": None, "title": "Why npm is slow", "text": ""}]) == 0
    assert teachable([{"url": None, "title": "npm install jev", "text": ""}]) == approx(1 / 3)
    assert teachable([{"url": None, "title": "npm i jev", "text": ""}]) == approx(1 / 3)


def _repo(license, url="https://github.com/acme/jev"):
    return {"source": "github", "url": url, "title": "acme/jev: A typed decision model",
            "text": "A typed decision model", "metrics": {"stars": 80, "license": license}}


def test_licence_check_replaces_install_hint_when_a_github_repo_is_present():
    hint = {"source": "hn", "url": None, "title": "Try it: pip install jev", "text": ""}
    assert teachable([hint]) == approx(1 / 3)                      # repo, docs, install
    assert teachable([_repo("MIT")]) == approx(2 / 3)              # repo, docs, licence
    assert teachable([_repo("Apache-2.0"), hint]) == approx(2 / 3)
    # With a repo the install hint no longer counts, and the licence must be on the allow-list.
    assert teachable([_repo(None), hint]) == approx(1 / 3)
    assert teachable([_repo("NOASSERTION"), hint]) == approx(1 / 3)
    assert teachable([_repo("CC-BY-4.0")]) == approx(1 / 3)
    # Any GitHub item with an allowed licence meets it.
    assert teachable([_repo(None), _repo("BSD-3-Clause", "https://github.com/acme/jev2")]) == \
        approx(2 / 3)


def test_licence_allow_list_is_in_scoring_config():
    from radar.common.config import load_config
    assert set(load_config("scoring")["osi_licences"]) == {
        "MIT", "Apache-2.0", "BSD-2-Clause", "BSD-3-Clause", "MPL-2.0", "ISC", "GPL-3.0",
        "LGPL-3.0", "AGPL-3.0", "Unlicense", "GPL-2.0", "LGPL-2.1", "BSL-1.0", "EPL-2.0",
        "0BSD", "Zlib", "MIT-0", "EUPL-1.2"}


def test_learn_intent():
    assert learn_intent([]) == 0
    assert learn_intent(["Show HN: Jev", "Jev raises $10M", "Jev is out", "Jev v2",
                         "Jev pricing", "Jev outage"]) == approx(0.5)
    assert learn_intent(["How to use Jev", "Jev news"]) == 1.0


def test_stage():
    assert stage(1, False, 2, 0, False, 1.0, 1.0) == "too early"
    assert stage(1, True, 2, 0, False, 1.0, 1.0) == "emerging"  # has docs, so not too early
    assert stage(1, False, 3, 0, False, 1.0, 1.0) == "emerging"  # 3 authors
    assert stage(2, True, 5, 4, False, 2.0, 2.0) == "sweet spot"
    assert stage(2, True, 5, 3, False, 2.0, 2.0) == "emerging"   # only 3 elevated days
    assert stage(2, True, 5, 4, True, 2.0, 2.0) == "emerging"    # covered
    assert stage(2, True, 5, 4, False, 1.0, 2.0) == "saturated"
    # Past its peak beats thin recent evidence: the topic was busy, not early.
    assert stage(1, False, 2, 0, False, 1.0, 2.0) == "saturated"


# --- score_topics ------------------------------------------------------------------------

def _at(day: date, hour: int = 12) -> datetime:
    return datetime.combine(day, time(hour), UTC)


def _days_ago(n: int) -> date:
    return AS_OF - timedelta(days=n)


def _topic(db, name, *, kind="course", topic_type="framework_tool", prior=0):
    return db.execute(
        "insert into topics (name, canonical_name, kind, topic_type, first_seen,"
        " prior_year_mentions) values (%s, lower(%s), %s, %s, %s, %s) returning topic_id",
        (name, name, kind, topic_type, AS_OF, prior)).fetchone()["topic_id"]


def _item(db, topic_id, ext, created, *, author="a1", source="hn", url=None, title=None,
          text="", comments=(), metrics=None):
    run_id = start_run(db, created.date(), "live")
    save_items(db, run_id, [RawItem(source=source, external_id=ext, url=url,
                                    title=title or ext, text=text, created_at=created,
                                    metrics=metrics or {}, author_hash=author)])
    save_activity(db, [(source, ext, day, n) for day, n in comments])
    item_id = db.execute("select item_id from raw_items where source = %s and external_id = %s",
                         (source, ext)).fetchone()["item_id"]
    db.execute("insert into item_topics values (%s, %s)", (item_id, topic_id))
    db.commit()
    return item_id


def _rising(db, topic_id, prefix):
    """Two items from two authors today, one yesterday from a third; plus comments."""
    _item(db, topic_id, f"{prefix}-1", _at(AS_OF), author=f"{prefix}-a1",
          comments=[(AS_OF, 4)])
    _item(db, topic_id, f"{prefix}-2", _at(AS_OF), author=f"{prefix}-a2")
    _item(db, topic_id, f"{prefix}-3", _at(_days_ago(1)), author=f"{prefix}-a3",
          url="https://github.com/acme/" + prefix, title=f"How to use {prefix}")


def _score(db, as_of=AS_OF, **kw):
    run_id = start_run(db, as_of, "live")
    compute_signals(db, run_id, as_of)
    n = score_topics(db, run_id, as_of, **kw)
    return run_id, n


def _rows(db, run_id):
    return {r["topic_id"]: r for r in
            db.execute("select * from topic_scores where run_id = %s", (run_id,))}


def test_perennial_topic_never_tops_new_one(db):
    perennial = _topic(db, "Python", prior=5000)
    new = _topic(db, "Jev", prior=3)
    _rising(db, perennial, "py")
    _rising(db, new, "jev")
    run_id, n = _score(db)
    assert n == 2
    ranked = db.execute("select topic_id from topic_scores where run_id = %s"
                        " order by priority desc", (run_id,)).fetchall()
    assert [r["topic_id"] for r in ranked] == [new, perennial]


def test_priority_is_product_and_breakdown_stored(db):
    jev = _topic(db, "Jev", topic_type="technique", prior=10)
    _rising(db, jev, "jev")
    _item(db, jev, "old", _at(_days_ago(10)), author="old-a", comments=[(_days_ago(9), 2)])
    run_id, _ = _score(db)
    row = _rows(db, run_id)[jev]
    assert row["priority"] == approx(row["n"] * row["u"] * row["r"] * row["t"], rel=1e-5)
    assert row["as_of"] == AS_OF
    assert row["n"] == approx(math.exp(-10 / 50), rel=1e-5)
    assert row["t"] == approx(0.9)
    assert row["coverage"] == "none"

    b = row["breakdown"]
    # Inputs: 2 items + 4 comments today, 1 item yesterday; baseline 1 item + 2 comments.
    assert b["urgency"]["r"] == 7
    assert b["urgency"]["lam"] == approx(3 / 28)
    assert b["urgency"]["daily"] == [0, 0, 0, 0, 0, 1, 6]
    assert b["urgency"]["n_sources"] == 1
    expect = urgency(7, 3 / 28, [0, 0, 0, 0, 0, 1, 6], 1)
    for key in ("g", "p", "b", "z", "u"):
        assert b["urgency"][key] == approx(expect[key])
    assert row["u"] == approx(expect["u"], rel=1e-5)
    assert b["newness"] == {"prior_year": 10, "n": approx(math.exp(-10 / 50))}
    assert b["relevance"]["teachable"] == approx(1 / 3)
    assert b["relevance"]["learn_intent"] == approx(0.75)  # 1 of 4 titles, x3
    assert b["relevance"]["gap"] == 1.0
    assert b["relevance"]["demand"] == 0
    assert b["relevance"]["r"] == approx(row["r"], rel=1e-5)
    assert b["topic_type"] == {"type": "technique", "t": 0.9}
    assert b["evidence"] == {"items": 3, "authors": 3}
    assert set(b["stage_inputs"]) == {"rate7", "peak28", "p_days", "has_docs", "covered"}
    assert b["coverage_items"] == []
    assert b["priority"] == approx(row["priority"], rel=1e-5)


def test_noise_label_when_z_below_3(db):
    steady = _topic(db, "Steady")
    for d in range(31):  # one item a day for a month: r = 3, lambda = 1, z = 0
        _item(db, steady, f"s{d}", _at(_days_ago(d)), author=f"a{d}")
    hot = _topic(db, "Hot")
    _rising(db, hot, "hot")
    run_id, _ = _score(db)
    rows = _rows(db, run_id)
    assert rows[steady]["breakdown"]["urgency"]["z"] == approx(0.0)
    assert "noise?" in rows[steady]["labels"]
    assert "noise?" not in rows[hot]["labels"]
    assert "framework_tool" in rows[hot]["labels"]


def test_only_course_topics_are_scored(db):
    course = _topic(db, "Jev")
    security = _topic(db, "xz backdoor", kind="security", topic_type="news")
    _rising(db, course, "jev")
    _rising(db, security, "xz")
    run_id, n = _score(db)
    assert n == 1
    assert set(_rows(db, run_id)) == {course}


def test_minimum_evidence_counts_distinct_author_hashes_in_days_0_to_2(db):
    one_author = _topic(db, "One author")
    _item(db, one_author, "o1", _at(AS_OF), author="same")
    _item(db, one_author, "o2", _at(AS_OF), author="same")
    _item(db, one_author, "o3", _at(AS_OF), author=None)  # no hash: not an author
    _item(db, one_author, "o4", _at(_days_ago(3)), author="older")  # outside days 0-2
    two_authors = _topic(db, "Two authors")
    _item(db, two_authors, "t1", _at(_days_ago(2)), author="x")
    _item(db, two_authors, "t2", _at(AS_OF), author="y")
    one_item = _topic(db, "One item")
    _item(db, one_item, "i1", _at(AS_OF), author="p", comments=[(AS_OF, 40)])
    run_id, n = _score(db)
    assert n == 1
    assert set(_rows(db, run_id)) == {two_authors}
    assert _rows(db, run_id)[two_authors]["breakdown"]["evidence"] == {"items": 2, "authors": 2}


def test_prior_unknown_label_and_newness_one(db):
    jev = _topic(db, "Jev", prior=None)
    _rising(db, jev, "jev")
    run_id, _ = _score(db)
    row = _rows(db, run_id)[jev]
    assert row["n"] == 1.0
    assert "prior unknown" in row["labels"]
    assert row["breakdown"]["newness"]["prior_year"] is None


def test_coverage_sets_gap_and_label(db):
    @dataclass
    class Hit:
        name: str
        inserted_at: date

    jev = _topic(db, "Jev")
    _rising(db, jev, "jev")
    seen = []

    def coverage_fn(topic, as_of):
        seen.append((topic["topic_id"], topic["canonical_name"], as_of))
        return "covered", [Hit("Intro to Jev", date(2026, 1, 2))]

    run_id, _ = _score(db, coverage_fn=coverage_fn)
    row = _rows(db, run_id)[jev]
    assert seen == [(jev, "jev", AS_OF)]
    assert row["coverage"] == "covered"
    assert row["breakdown"]["relevance"]["gap"] == 0.1
    assert "already covered" in row["labels"]
    assert row["breakdown"]["coverage_items"] == [
        {"name": "Intro to Jev", "inserted_at": "2026-01-02"}]
    assert row["breakdown"]["stage_inputs"]["covered"] is True


def test_rescoring_the_same_run_replaces_rows(db):
    jev = _topic(db, "Jev")
    _rising(db, jev, "jev")
    run_id = start_run(db, AS_OF, "live")
    compute_signals(db, run_id, AS_OF)
    assert score_topics(db, run_id, AS_OF) == 1
    first = _rows(db, run_id)
    assert score_topics(db, run_id, AS_OF) == 1
    assert _rows(db, run_id) == first
    # A topic that no longer qualifies loses its row on re-run.
    db.execute("update topics set kind = 'security' where topic_id = %s", (jev,))
    db.commit()
    assert score_topics(db, run_id, AS_OF) == 0
    assert _rows(db, run_id) == {}


def test_items_and_comments_after_as_of_change_nothing(db):
    jev = _topic(db, "Jev")
    _rising(db, jev, "jev")
    run_id, _ = _score(db)
    before = _rows(db, run_id)[jev]

    tomorrow = AS_OF + timedelta(days=1)
    _item(db, jev, "late", _at(tomorrow, 0), author="late-a",
          url="https://docs.jev.dev", title="Jev tutorial: pip install jev",
          comments=[(tomorrow, 50)])
    save_activity(db, [("hn", "jev-1", tomorrow, 50), ("hn", "jev-2", tomorrow, 50)])
    db.commit()
    run_id2, _ = _score(db)
    after = _rows(db, run_id2)[jev]
    keys = ("priority", "n", "u", "r", "t", "coverage", "stage", "labels", "breakdown")
    assert {k: after[k] for k in keys} == {k: before[k] for k in keys}


def test_stage_from_signals(db):
    # Elevated every day for a week, on two sources, with docs: sweet spot.
    jev = _topic(db, "Jev")
    for d in range(7):
        _item(db, jev, f"h{d}", _at(_days_ago(d)), author=f"h{d}", comments=[(_days_ago(d), 3)])
    _item(db, jev, "gh", _at(AS_OF), source="github", author="g", url="https://docs.jev.dev")
    # Busy two weeks ago, quieter now: saturated.
    old = _topic(db, "Old")
    for d in range(14, 21):
        _item(db, old, f"o{d}", _at(_days_ago(d)), author=f"o{d}", comments=[(_days_ago(d), 9)])
    _item(db, old, "o-now1", _at(AS_OF), author="n1")
    _item(db, old, "o-now2", _at(AS_OF), author="n2")
    run_id, _ = _score(db)
    rows = _rows(db, run_id)
    assert rows[jev]["stage"] == "sweet spot"
    assert rows[jev]["breakdown"]["stage_inputs"]["p_days"] == 7
    assert rows[old]["stage"] == "saturated"
    s = rows[old]["breakdown"]["stage_inputs"]
    assert s["rate7"] == approx(2 / 7) and s["peak28"] == approx(10.0)


def test_hn_plus_github_counts_two_sources(db):
    jev = _topic(db, "Jev")
    _item(db, jev, "h1", _at(AS_OF), author="h1", comments=[(AS_OF, 3)])
    _item(db, jev, "h2", _at(_days_ago(1)), author="h2")
    _item(db, jev, "acme/jev", _at(_days_ago(1)), source="github", author="g1",
          url="https://github.com/acme/jev", title="acme/jev: A typed decision model",
          metrics={"stars": 120, "license": "MIT", "topics": [], "language": "Python"})
    run_id, n = _score(db)
    assert n == 1
    u = _rows(db, run_id)[jev]["breakdown"]["urgency"]
    assert (u["n_sources"], u["sources"], u["b"]) == (2, ["github", "hn"], 0.5)


def test_breakdown_records_which_third_teachable_check_was_used(db):
    with_repo, without = _topic(db, "Jev"), _topic(db, "Kev")
    for tid, prefix in ((with_repo, "j"), (without, "k")):
        _item(db, tid, f"{prefix}1", _at(AS_OF), author=f"{prefix}1",
              title="Try it: pip install it")
        _item(db, tid, f"{prefix}2", _at(AS_OF), author=f"{prefix}2")
    _item(db, with_repo, "acme/jev", _at(AS_OF), source="github", author="g1",
          url="https://github.com/acme/jev", metrics={"stars": 80, "license": "MIT"})
    run_id, _ = _score(db)
    rows = _rows(db, run_id)

    rel = rows[with_repo]["breakdown"]["relevance"]
    assert rel["third_check"] == "licence"
    assert rel["checks"] == {"repo": True, "docs": False, "licence": True}
    assert rel["teachable"] == approx(2 / 3)
    rel = rows[without]["breakdown"]["relevance"]
    assert rel["third_check"] == "install"
    assert rel["checks"] == {"repo": False, "docs": False, "install": True}
    assert rel["teachable"] == approx(1 / 3)


@pytest.mark.parametrize("prior", [5000, 10000])
def test_tiny_newness_and_priority_are_stored_exactly(db, prior):
    # A perennial topic's newness exp(-prior/50) is below float4's range (exp(-100) is a lossy
    # float4 subnormal, exp(-200) underflows), so the score columns must be double precision.
    # math.isclose, not approx: approx keeps an absolute tolerance of 1e-12 that hides this.
    tid = _topic(db, "Python", prior=prior)
    _rising(db, tid, "py")
    run_id, n = _score(db)
    assert n == 1
    row = _rows(db, run_id)[tid]
    assert row["n"] > 0 and row["priority"] > 0
    assert math.isclose(row["n"], math.exp(-prior / 50), rel_tol=1e-12)
    assert math.isclose(row["priority"], row["n"] * row["u"] * row["r"] * row["t"], rel_tol=1e-12)
    assert math.isclose(row["breakdown"]["priority"], row["priority"], rel_tol=1e-12)


def test_tiny_score_at_send_is_stored_exactly(db):
    tiny = math.exp(-200)
    send_id = db.execute("insert into sends (run_id, topic_id, channel, score_at_send)"
                         " values (1, 1, 'C1', %s) returning send_id", (tiny,)).fetchone()["send_id"]
    got = db.execute("select score_at_send from sends where send_id = %s",
                     (send_id,)).fetchone()["score_at_send"]
    assert math.isclose(got, tiny, rel_tol=1e-12)
