from datetime import date

from radar.scout.topics import canonical, create_or_merge, load_aliases, match_topic

JEV = [{"topic_id": 1, "canonical_name": "jev", "aliases": ["jev decision model"]}]


def test_canonical_strips_versions_and_punctuation():
    assert canonical("LangGraph v0.2", {}) == "langgraph"
    assert canonical("  Retrieval-Augmented   Generation! ", {}) == "retrieval augmented generation"
    assert canonical("C++ / C#", {}) == "c++ c#"


def test_canonical_maps_through_aliases():
    assert canonical("AI Agent", {"ai agent": "AI Agents"}) == "ai agents"
    # Alias keys are compared after the same normalisation.
    assert canonical("ai-agent", {"AI Agent": "AI Agents"}) == "ai agents"


def test_canonical_never_returns_empty():
    assert canonical("2025", {}) == "2025"


def test_skill_aliases_file_is_flat_raw_to_canonical():
    aliases = load_aliases()
    assert len(aliases) == 518
    assert aliases["AI Agent"] == "AI Agents"
    assert all(isinstance(k, str) and isinstance(v, str) for k, v in aliases.items())


def test_match_topic_exact_alias_and_fuzzy():
    assert match_topic("JEV", JEV, {}) == 1
    assert match_topic("Jev Decision Model", JEV, {}) == 1
    assert match_topic("Jev decision models", JEV, {}) == 1


def test_match_topic_leaves_meaning_to_the_llm():
    assert match_topic("TypeSafe Jev", JEV, {}) is None
    assert match_topic("Anything", [], {}) is None


def test_create_or_merge_adds_alias(db):
    first = create_or_merge(db, "Jev decision model", "A decision model.", "course",
                            "model_release", date(2026, 12, 1), 3)
    same = create_or_merge(db, "Jev Decision Models", "Same thing.", "course",
                           "model_release", date(2026, 12, 9), 0)
    again = create_or_merge(db, "Jev Decision Models", "Same thing.", "course",
                            "model_release", date(2026, 12, 9), 0)
    other = create_or_merge(db, "TypeSafe Jev", "A typed variant.", "course",
                            "framework_tool", date(2026, 12, 9), None)
    assert first == same == again != other
    rows = db.execute("select * from topics order by topic_id").fetchall()
    assert [r["canonical_name"] for r in rows] == ["jev decision model", "typesafe jev"]
    assert rows[0]["name"] == "Jev decision model"
    assert rows[0]["aliases"] == ["Jev Decision Models"]  # added once, not twice
    assert rows[0]["first_seen"] == date(2026, 12, 1)
    assert rows[0]["prior_year_mentions"] == 3
    assert (rows[1]["kind"], rows[1]["topic_type"], rows[1]["description"]) == \
        ("course", "framework_tool", "A typed variant.")
    assert rows[1]["prior_year_mentions"] is None
