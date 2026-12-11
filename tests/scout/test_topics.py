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


def test_canonical_keeps_model_generations_apart():
    aliases = load_aliases()
    assert canonical("LangGraph v0.2", aliases) == "langgraph"
    assert canonical("GPT-5", aliases) == "gpt 5"
    assert canonical("GPT-5", aliases) != canonical("GPT-4", aliases)
    assert canonical("Gemini 2.5", aliases) == "gemini 2 5"  # "." is punctuation
    assert canonical("Llama 4", aliases) == "llama 4"
    assert canonical("Llama 4", aliases) != canonical("LlamaIndex", aliases)
    assert canonical("Llama", aliases) == "llama"
    # Only dotted v-versions are stripped; "V3" is a model generation.
    assert canonical("DeepSeek V3", aliases) == "deepseek v3"
    assert canonical("DeepSeek V3", aliases) != canonical("DeepSeek V4", aliases)
    assert canonical("DeepSeek-R1", aliases) == "deepseek r1"


def test_canonical_never_returns_empty():
    assert canonical("2025", {}) == "2025"


def test_skill_aliases_file_is_flat_raw_to_canonical():
    aliases = load_aliases()
    assert len(aliases) == 511  # 518 from the skill map, minus 7 loose entries (fix rounds 1-2, final)
    assert not {"Llama", "AI Alignment", "LLM", "Programmer",
                "Machine Learning Libraries", "DeepSeek-R1", "Reactive architecture"} & aliases.keys()
    assert aliases["AI Agent"] == "AI Agents"
    assert all(isinstance(k, str) and isinstance(v, str) for k, v in aliases.items())


def test_match_topic_exact_alias_and_fuzzy():
    assert match_topic("JEV", JEV, {}) == 1
    assert match_topic("Jev Decision Model", JEV, {}) == 1
    assert match_topic("Jev decision models", JEV, {}) == 1


def test_match_topic_leaves_meaning_to_the_llm():
    assert match_topic("TypeSafe Jev", JEV, {}) is None
    assert match_topic("Anything", [], {}) is None


def test_match_topic_does_not_merge_similar_short_names():
    react = [{"topic_id": 1, "canonical_name": "react", "aliases": []}]
    nextjs = [{"topic_id": 2, "canonical_name": "next js", "aliases": ["Next.js"]}]
    assert match_topic("Preact", react, {}) is None      # ratio 90.9, but under 8 chars
    assert match_topic("Nest.js", nextjs, {}) is None    # ratio 85.7
    gpt4 = [{"topic_id": 3, "canonical_name": "gpt 4", "aliases": []}]
    assert match_topic("GPT-5", gpt4, load_aliases()) is None
    assert match_topic("GPT 4", gpt4, load_aliases()) == 3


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


def _one(topic_id, name, aliases=()):
    return [{"topic_id": topic_id, "canonical_name": canonical(name, load_aliases()),
             "aliases": list(aliases)}]


def test_fuzzy_merge_needs_matching_version_numbers():
    aliases = load_aliases()
    # Long, similar names (ratio >= 90) that differ only in a version number stay apart.
    assert match_topic("Claude Opus 5", _one(1, "Claude Opus 4"), aliases) is None
    assert match_topic("Claude Sonnet 5", _one(1, "Claude Sonnet 4"), aliases) is None
    assert match_topic("Gemini 3 Pro", _one(1, "Gemini 2 Pro"), aliases) is None
    assert match_topic("Qwen 3 Coder", _one(1, "Qwen 2 Coder"), aliases) is None
    assert match_topic("GPT-5 mini", _one(1, "GPT-4 mini"), aliases) is None
    assert match_topic("Python 3.13", _one(1, "Python 3.12"), aliases) is None
    # Same numbers, small spelling difference: still a fuzzy merge; exact matches unchanged.
    assert match_topic("Claude Opus 4", _one(1, "Claude Opus-4"), aliases) == 1
    assert match_topic("Claude Opuss 4", _one(1, "Claude Opus 4"), aliases) == 1
    assert match_topic("Jev decision models", JEV, aliases) == 1
