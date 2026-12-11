# Topic Scout Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A daily scout that collects public tech chatter, groups it into topics, scores every new topic with a plain formula, and sends course-topic and security digests to Slack for people to act on.

**Architecture:** Stages talk through Postgres tables (`raw_items → topics → topic_signals → topic_scores → briefs → sends`). Each stage is a plain function `f(con, run_id, as_of, ...)`. `pipeline.run()` chains them in-process for tests and backtests. BullMQ workers wrap the same functions for production. LLM calls go only through `radar.common.llm`.

**Tech Stack:** Python 3.12, uv, psycopg 3, httpx, PyYAML, rapidfuzz, anthropic (existing), slack-bolt / slack-sdk, bullmq (Python), pytest, Docker (Postgres 16, Redis 7).

**Spec:** `docs/superpowers/specs/2026-12-10-scout-design.md`. Read it before any task; § numbers below refer to it.

## Global Constraints

- Python only, 3.12 (`.python-version`). Dependencies are added with `uv add`.
- Never edit `src/radar/reach/` (Kevin's). Before changing `src/radar/common/`, `config/`, `prompts/` or `CLAUDE.md`, log the change under *Shared-contract changes* in `coordination/goshanraj.md` and push that file to `main` (`coord: …` commit).
- All LLM calls go through `radar.common.llm.ask_json` / `research`. Tests monkeypatch them; no test calls a network service.
- Callable outside services: Hacker News Algolia, GitHub REST, GitHub Advisory Database, OSV, Wikimedia pageviews (testing exception, §3). **Not** callable: Claude web search for the scout, Tavily, Parallel, X, Reddit.
- Scores are plain arithmetic from `config/scoring.yaml`; no LLM output is a number in the score. The LLM supplies only `kind` and `topic_type` labels.
- No usernames stored. Authors are kept only as `author_hash = sha256(f"{source}:{author}:{AUTHOR_SALT}")[:16]`.
- Every query in a run reads only rows with timestamps `<= as_of` end of day (UTC).
- Commits: Conventional Commits with the Jira key, e.g. `feat(scout): SKILLS-133088 dedup topic names`. No `Co-Authored-By` trailer.
- **Stacked PRs.** Each PR section below is one PR. Its branch is created from the previous PR's branch, and the PR's base is that branch. Titles name the subject only (no phase or step numbers). The stack position goes in the description ("Stack: 4 of 12, builds on #N"). Push branches and open PRs only after Goshanraj OKs the first push.
- Day boundaries are UTC. `as_of` is a `datetime.date`; "day 0" is `as_of` itself.

## Review Focus

1. **Algolia caps every query at 1,000 hits.** On a busy day the HN comment and story fetch silently truncates unless the window is split. Expected: `hn.fetch_*` halves the time window until each sub-window has < 1,000 hits. Test in Task 5.
2. **Re-running the same `as_of`.** A retry or a manual re-run must not duplicate items, topics, scores or Slack sends. Expected: `run()` twice gives the same row counts and one send per topic. Test in Task 11 (collectors and topics) and Task 17 (Slack sends).
3. **Future leakage in backtests.** Any item, comment or catalog entry after `as_of` reaching the score invalidates the proof. Expected: rows dated `as_of + 1` never count. Test in Task 6, Task 9 and Task 13.
4. **The LLM returns a `topic_id` that doesn't exist or wasn't offered.** Expected: it's treated as a new topic if `new_topic` is given, otherwise the item stays unassigned and is retried next run; it never crashes or attaches to a random topic. Test in Task 8.
5. **Two people click different buttons on the same topic.** Expected: the latest click wins; both clicks are stored with time and Slack user ID; a deep dive is queued at most once per topic. Test in Task 18.

---

## PR: docs(scout): topic scout design

Branch `SKILLS-133086-scout-design` (exists). Contains the spec and this plan.

### Task 1: Toolchain and push the design

- [ ] **Step 1:** `brew install uv`, then `uv sync` in the repo root. Expected: `.venv` is created with Python 3.12.
- [ ] **Step 2:** `uv run pytest -q`. Expected: Kevin's 9 tests pass (baseline).
- [ ] **Step 3:** Commit this plan: `git add docs/superpowers/plans && git commit -m "docs(scout): SKILLS-133086 implementation plan"`.
- [ ] **Step 4:** After Goshanraj OKs, `git push -u origin SKILLS-133086-scout-design` and `gh pr create --base main --title "docs(scout): topic scout design"`. The body has the stack table from spec §10 and "Stack: 1 of 12".

---

## PR: feat(common): postgres connection and scout tables

Branch `SKILLS-133086-scout-db` from `SKILLS-133086-scout-design`. Spec §6.3, §8.

### Task 2: Postgres for tests, `common/db.py`, `common/config.py`

**Files:**
- Create: `compose.yaml`, `src/radar/common/db.py`, `src/radar/common/config.py`, `tests/conftest.py`, `tests/scout/test_db.py`
- Modify: `pyproject.toml` (deps), `.env.example`

**Interfaces:**
- Produces:
  - `radar.common.db.connect(url: str | None = None, schema: str | None = None) -> psycopg.Connection`. Uses `DATABASE_URL` when `url` is None, sets `row_factory=dict_row`, and runs `create schema if not exists <schema>; set search_path to <schema>, public` when `schema` is given.
  - `radar.common.db.migrate(con, folder: Path = Path("migrations/scout")) -> list[str]`. Applies `*.sql` in name order and records each in `schema_migrations(name text primary key, applied_at timestamptz)`. Returns the names it applied.
  - `radar.common.config.load_config(name: str) -> dict` reads `config/<name>.yaml`.
  - `radar.common.config.require_env(*names: str) -> dict[str, str]` raises `SystemExit` naming every missing variable.
  - pytest fixture `db` (in `tests/conftest.py`): a connection to `TEST_DATABASE_URL` (default `postgresql://radar:radar@localhost:5440/radar`) in a fresh schema `t_<uuid8>`, migrated, dropped after the test. It skips the test if Postgres is unreachable. <!-- pragma: allowlist secret -->

- [ ] **Step 1:** Log in `coordination/goshanraj.md` → *Shared-contract changes*: "2026-12-1x: adding `common/db.py` (Postgres via `DATABASE_URL`, scout only; reach stays on SQLite until Kevin moves it) and `common/config.py`." Commit `coord: …` to `main` and push. Return to the branch.
- [ ] **Step 2:** `compose.yaml` with service `postgres` (`postgres:16`, user, password and db `radar`, port `5440:5432` (5433 and 5434 are used by author-workbench and curator)). Run `docker compose up -d postgres`.
- [ ] **Step 3:** `uv add "psycopg[binary]" httpx pyyaml rapidfuzz`. Add `DATABASE_URL`, `TEST_DATABASE_URL`, `AUTHOR_SALT` to `.env.example`.
- [ ] **Step 4: Write failing tests** in `tests/scout/test_db.py`:

```python
def test_migrate_is_idempotent(db):
    from radar.common.db import migrate
    assert migrate(db) == []          # fixture already migrated
    tables = {r["table_name"] for r in db.execute(
        "select table_name from information_schema.tables where table_schema = current_schema()")}
    assert {"runs", "raw_items", "item_activity", "topics", "item_topics", "topic_signals",
            "topic_scores", "briefs", "sends", "schema_migrations"} <= tables

def test_require_env_lists_all_missing(monkeypatch):
    from radar.common.config import require_env
    monkeypatch.delenv("A_X", raising=False); monkeypatch.delenv("B_X", raising=False)
    with pytest.raises(SystemExit, match="A_X.*B_X"):
        require_env("A_X", "B_X")
```

- [ ] **Step 5:** `uv run pytest tests/scout/test_db.py -v`. Expected: FAIL (module not found).
- [ ] **Step 6:** Implement `db.py`, `config.py` and `tests/conftest.py` per Interfaces.

### Task 3: Scout schema

**Files:**
- Create: `migrations/scout/001_scout_tables.sql`

**Interfaces:**
- Produces: the tables below. Later tasks use these exact column names.

```sql
runs(run_id serial pk, as_of date not null, mode text not null check (mode in ('live','backtest','backfill')),
     started_at timestamptz default now(), finished_at timestamptz, sources_done text[] default '{}')
raw_items(item_id bigserial pk, source text not null, external_id text not null, url text, url_norm text,
     title text, text text, created_at timestamptz not null, metrics jsonb default '{}', author_hash text,
     fetched_at timestamptz default now(), run_id int references runs,
     unique (source, external_id))
     -- plus a partial unique index on url_norm where url_norm is not null
item_activity(item_id bigint references raw_items, day date, comments int, primary key (item_id, day))
topics(topic_id serial pk, name text not null, canonical_name text unique not null, aliases text[] default '{}',
     kind text check (kind in ('course','security')), topic_type text check (topic_type in
     ('framework_tool','technique','model_release','concept','news')), description text,
     first_seen date not null, prior_year_mentions int)
item_topics(item_id bigint references raw_items, topic_id int references topics, primary key (item_id))
     -- an item belongs to one topic; items with tech=false are recorded with topic_id null
topic_signals(topic_id int, day date, source text, mentions int, authors int, primary key (topic_id, day, source))
topic_scores(run_id int, topic_id int, as_of date, priority real, n real, u real, r real, t real,
     coverage text, stage text, labels text[], breakdown jsonb, primary key (run_id, topic_id))
briefs(brief_id serial pk, topic_id int, run_id int, kind text check (kind in ('brief','deep_dive')),
     body jsonb, prompt text, created_at timestamptz default now())
sends(send_id serial pk, run_id int, topic_id int, advisory_id text, brief_id int, channel text, slack_ts text,
     score_at_send real, mentions_at_send int, sent_at timestamptz default now(),
     status text default 'pending', decided_at timestamptz, decided_by text,
     unique (run_id, topic_id), unique (run_id, advisory_id))
decisions(send_id int references sends, action text, slack_user text, at timestamptz default now())
```

- [ ] **Step 1:** Write the SQL file (types and constraints as above).
- [ ] **Step 2:** `uv run pytest tests/scout/test_db.py -v`. Expected: PASS.
- [ ] **Step 3:** `uv run pytest -q`. Expected: all pass, Kevin's included.
- [ ] **Step 4:** Commit `feat(common): SKILLS-133086 postgres connection and scout tables`.

---

## PR: feat(scout): hacker news and advisory collectors

Branch `SKILLS-133086-collectors`. Spec §5, §6.1.

### Task 4: Items, runs and storage

**Files:**
- Create: `src/radar/scout/__init__.py`, `src/radar/scout/items.py`, `src/radar/scout/runs.py`, `tests/scout/test_items.py`

**Interfaces:**
- Produces:
  - `@dataclass RawItem(source: str, external_id: str, url: str | None, title: str, text: str, created_at: datetime, metrics: dict, author_hash: str | None)`
  - `normalize_url(url: str | None) -> str | None`: lowercase host, drop `www.`, the fragment, `utm_*` params and any trailing `/`.
  - `author_hash(source: str, author: str | None) -> str | None` (per Global Constraints).
  - `save_items(con, run_id: int, items: list[RawItem]) -> int`: inserts and returns the count of new rows. On a conflict on `(source, external_id)` it updates `metrics` only. An item whose `url_norm` already exists under another source is skipped.
  - `save_activity(con, rows: list[tuple[str, str, date, int]]) -> None`: rows are `(source, external_id, day, comments)`. Upserts by item.
  - `start_run(con, as_of: date, mode: str) -> int`, `source_done(con, run_id: int, source: str, expected: set[str]) -> bool` (True when all expected sources are done), `finish_run(con, run_id: int) -> None`.

- [ ] **Step 1: Failing tests:**
  - `test_normalize_url_strips_tracking`: `"https://www.Example.com/a/?utm_source=x#top"` → `"https://example.com/a"`.
  - `test_save_items_dedups_by_id_and_url`: saving the same HN item twice, then a GitHub item with the same URL → `[1, 0, 0]` and 1 row total; the second save updates `metrics.points`.
  - `test_source_done_true_only_when_all_done`: expected `{"hn","ghsa"}` → False after `hn`, True after `ghsa`; calling again stays True with no duplicate entries.
- [ ] **Step 2:** Run; expected FAIL. **Step 3:** Implement. **Step 4:** Run; expected PASS.

### Task 5: Hacker News collector

**Files:**
- Create: `src/radar/scout/collect/__init__.py`, `src/radar/scout/collect/hn.py`, `tests/scout/test_hn.py`, `tests/fixtures/hn/*.json` (recorded Algolia responses: a story page, a comment page, a page with `nbHits` > 1000)
- Create: `config/sources.yaml`

**Interfaces:**
- Produces:
  - `hn.fetch_stories(client: httpx.Client, start: datetime, end: datetime, min_points: int, min_comments: int) -> list[RawItem]`. Uses `GET https://hn.algolia.com/api/v1/search_by_date?tags=story&numericFilters=created_at_i>={s},created_at_i<{e}&hitsPerPage=1000`. Source `"hn"`, `external_id = objectID`, URL = `url` or the HN item URL. `metrics = {points, num_comments}`. Story text is the first 500 characters. `author_hash` comes from the `author` field. Keeps a story if `points >= min_points or num_comments >= min_comments`.
  - `hn.fetch_comment_counts(client, start, end) -> list[tuple[str, str, date, int]]`: `tags=comment`, grouped by `story_id` and UTC day → `("hn", story_id, day, count)`. Comment text and authors are not kept.
  - `hn.prior_mentions(client, terms: list[str], before: date, days: int = 365) -> int`: the sum of `nbHits` for `query="<term>"` with `hitsPerPage=0` over `[before - days, before)`.
  - `collect.make_client() -> httpx.Client` (timeout 30s, a User-Agent naming the project).
- `config/sources.yaml`:

```yaml
hn: {enabled: true, min_points: 20, min_comments: 10}
ghsa: {enabled: true, ecosystems: [pip, npm], severities: [high, critical]}
github: {enabled: false}
slack: {course_channel: "", security_channel: ""}
```

- [ ] **Step 1: Failing tests** (httpx `MockTransport` that serves the fixtures and records requested URLs):
  - `test_fetch_stories_maps_fields_and_filters` (exact title, url, metrics; a 3-point, 0-comment story is dropped)
  - `test_fetch_splits_window_when_over_1000_hits`: when the first response has `nbHits: 2400`, the collector requests two half windows, and the union is returned with no duplicates (Review Focus 1)
  - `test_comment_counts_group_by_story_and_utc_day`
  - `test_prior_mentions_sums_terms_and_uses_window` (asserts the numericFilters in the requested URL)
- [ ] **Step 2:** FAIL → **Step 3:** implement → **Step 4:** PASS.

### Task 6: Advisory collector and `collect()` entry point

**Files:**
- Create: `src/radar/scout/collect/advisories.py`, `tests/scout/test_advisories.py`, `tests/fixtures/ghsa/*.json`
- Modify: `src/radar/scout/collect/__init__.py`

**Interfaces:**
- Produces:
  - `advisories.fetch(client, since: datetime, until: datetime, ecosystems: list[str], severities: list[str]) -> list[RawItem]`. Uses `GET https://api.github.com/advisories?ecosystem=…&severity=…&updated=<since>..<until>&per_page=100`, following `Link` pagination, with `GITHUB_TOKEN` if set. Source `"ghsa"`, `external_id = ghsa_id`. `metrics = {cve_id, severity, packages: [{ecosystem, name, vulnerable_range, fixed_version}], published_at, updated_at}`. Advisories with no fixed version on any package are kept, with `fixed_version: null`.
  - `collect(con, run_id: int, source: str, as_of: date, client: httpx.Client | None = None, days: int = 1) -> int`. Fetches the window `[as_of - days + 1, as_of]` (whole UTC days), saves items and activity, and returns the count of new items. `SOURCES = ("hn", "ghsa")`, filtered by `enabled`.
- [ ] **Step 1: Failing tests:**
  - `test_advisory_fields_and_pagination` (2 pages)
  - `test_collect_window_never_passes_as_of` (every requested URL's upper bound ≤ the end of `as_of`; Review Focus 3)
- [ ] **Step 2:** FAIL → **Step 3:** implement → **Step 4:** PASS. **Step 5:** Commit `feat(scout): SKILLS-133086 hacker news and advisory collectors`.

---

## PR: feat(scout): dedup and topic clustering

Branch `SKILLS-133088-dedup-clustering`. Spec §6.4.

### Task 7: Topic-name dedup

**Files:**
- Create: `config/skill_aliases.json` (copied from `../skill-deduplication/changes_corrected.json`; keep only the `raw → canonical` map), `src/radar/scout/topics.py`, `tests/scout/test_topics.py`

**Interfaces:**
- Produces:
  - `canonical(name: str, aliases: dict[str, str]) -> str`: lowercase; strip version numbers (`\bv?\d+(\.\d+)*\b`) and punctuation other than `+#`; collapse whitespace; then map through `aliases` (keys compared after the same normalisation).
  - `match_topic(name: str, known: list[dict], aliases: dict) -> int | None`: `known` rows have `topic_id`, `canonical_name` and `aliases`. Returns `topic_id` on an exact canonical match against the name or any alias, else on the best `rapidfuzz.fuzz.ratio >= 85`, else None.
  - `create_or_merge(con, name, description, kind, topic_type, first_seen: date, prior_year: int | None) -> int`. When `match_topic` finds an existing topic, it adds `name` to that topic's `aliases` and returns its ID.
- [ ] **Step 1: Failing tests:**
  - `canonical("LangGraph v0.2", {}) == "langgraph"`
  - `canonical("AI Agent", {"ai agent": "AI Agents"}) == "ai agents"`
  - `match_topic("TypeSafe Jev", [{"topic_id": 1, "canonical_name": "jev", "aliases": ["jev decision model"]}], {})` → `None` (ratio too low; the LLM handles meaning)
  - `match_topic("Jev decision models", …)` → `1`
  - `test_create_or_merge_adds_alias`
- [ ] **Step 2–4:** FAIL → implement → PASS.

### Task 8: LLM clustering

**Files:**
- Create: `prompts/cluster_v1.md`, `src/radar/scout/cluster.py`, `tests/scout/test_cluster.py`

**Interfaces:**
- Consumes: `radar.common.llm.ask_json(system, prompt, schema, effort)`, `topics.create_or_merge`, `hn.prior_mentions`.
- Produces:
  - `SCHEMA`: `{"items": [{"item_id": int, "tech": bool, "topic_id": int | null, "new_topic": {"name", "description", "kind": "course"|"security", "topic_type": <5 values>} | null}]}`
  - `cluster(con, run_id: int, as_of: date, prior_fn: Callable[[list[str], date], int], batch_size: int = 100) -> dict` returns `{"assigned": int, "created": int, "dropped": int, "unassigned": int}`.
    - **Candidate items:** `raw_items` with `source = 'hn'` (GitHub later), `created_at <= end of as_of`, and no `item_topics` row.
    - **Topics offered to the LLM:** those with any item in the last 60 days, at most 300, as `{topic_id, name, aliases}`.
    - **`tech=false`:** insert `item_topics(item_id, null)`.
    - **`topic_id` that was offered:** assign it.
    - **`topic_id` not offered:** treat it as `new_topic` if one is present, otherwise leave the item unassigned (Review Focus 4).
    - **New topic:** call `create_or_merge(…, first_seen=as_of, prior_year=prior_fn([name], as_of))`.
- Prompt: the system text says what a topic is (a specific named technology, technique or event; never "AI" or "programming" alone), defines `kind` and `topic_type` with one example each (Jev = model_release, LangGraph = framework_tool, RAG = technique, post-quantum cryptography = concept, xz backdoor = news/security), and says to reuse an offered topic whenever it's the same thing under another name.
- [ ] **Step 1: Failing tests** (monkeypatch `cluster.ask_json` to return canned dicts):
  - `test_assigns_existing_creates_new_and_drops_non_tech`
  - `test_unoffered_topic_id_falls_back_to_new_topic_or_unassigned`
  - `test_batches_of_100` (250 items → 3 LLM calls)
- [ ] **Step 2–4:** FAIL → implement → PASS. **Step 5:** Commit `feat(scout): SKILLS-133088 dedup and topic clustering`.

---

## PR: feat(scout): topic signals and scoring

Branch `SKILLS-133089-scoring`. Spec §6.5, §6.9.

### Task 9: Signals

**Files:**
- Create: `src/radar/scout/signals.py`, `tests/scout/test_signals.py`

**Interfaces:**
- Produces: `compute_signals(con, run_id: int, as_of: date, days: int = 31) -> int`. For every course topic with an item in days 0–2, it writes `topic_signals` for each day in `[as_of - days + 1, as_of]` and each source. `mentions` = items created that day + `item_activity.comments` that day for the topic's items. `authors` = distinct `author_hash` among that day's items. Only rows dated `<= as_of` count. Returns the topic count.
- [ ] **Step 1: Failing tests:**
  - `test_mentions_count_items_and_comments_by_own_day`
  - `test_rows_after_as_of_are_ignored` (an item and comments on `as_of + 1` don't change any count; Review Focus 3)
- [ ] **Step 2–4:** FAIL → implement → PASS.

### Task 10: Formula

**Files:**
- Create: `config/scoring.yaml`, `src/radar/scout/score.py`, `tests/scout/test_score.py`

**Interfaces:**
- Produces pure functions (the values are from spec §6.5):
  - `urgency(r: int, lam: float, daily: list[int], n_sources: int) -> dict`. Keys: `g, p, b, z, u`.
  - `newness(prior_year: int | None) -> float`: `exp(-prior/50)`; `None` → 1.0, and the label `prior unknown` is added by the caller.
  - `relevance(teachable: float, learn_intent: float, gap: float, demand: float) -> float`
  - `teachable(items: list[dict]) -> float`: the share of 3 checks met by any item: a `github.com/<owner>/<repo>` URL; a docs URL (host starts with `docs.`, contains `readthedocs`, or the path contains `/docs`); an install hint in the title or text (`pip install|npm i|npx |brew install|docker run|uv add`). (Open licence replaces the install hint once the GitHub collector exists.)
  - `learn_intent(titles: list[str]) -> float`: `min(3 * share matching (?i)how to|tutorial|getting started|show hn|example|guide, 1)`
  - `stage(n_sources: int, has_docs: bool, authors: int, p_days: int, covered: bool, rate7: float, peak28: float) -> str`
  - `score_topics(con, run_id: int, as_of: date, coverage_fn: Callable[[dict, date], tuple[str, list]] = lambda t, d: ("none", [])) -> int` writes `topic_scores` for topics meeting the minimum evidence (2 items, 2 authors) and returns the count. Before the catalog PR, `coverage_fn` defaults to "none".
- `config/scoring.yaml`:

```yaml
urgency: {w_g: 0.5, w_p: 0.3, w_b: 0.2, ratio_cap_log2: 4, z_min: 3}
newness: {scale: 50}
relevance: {w_teachable: 0.35, w_learn: 0.25, w_gap: 0.25, w_demand: 0.15}
gap: {none: 1.0, partial: 0.5, covered: 0.1}
topic_type: {framework_tool: 1.0, technique: 0.9, concept: 0.7, model_release: 0.6, news: 0.4}
min_items: 2
min_authors: 2
briefs_per_day: 5
resend: {mention_ratio: 2.0, min_days: 3}
```

- [ ] **Step 1: Failing tests:**
  - `urgency(9, 0.3, [1,0,2,0,3,3,3], 2)` → `g = 0.5323`, `p = 4/7` (days above λ+1 = 1.3), `b = 0.5`, `z = 5.876`, `u = 0.5376`, each checked with `pytest.approx(…, abs=1e-3)`
  - `urgency(4, 0, [0,0,0,0,0,0,4], 1)["z"] == 4`
  - one-day spike: `urgency(9, 0.3, [0,0,0,0,0,0,9], 1)["u"] == approx(0.309, abs=1e-3)`
  - `newness(0) == 1.0`; `newness(5000) < 0.001`
  - `test_perennial_topic_never_tops_new_one`: two topics with the same counts, `prior_year` 5000 vs 3 → the second ranks first
  - `test_priority_is_product_and_breakdown_stored` (row has `priority = n*u*r*t` and every input in `breakdown`)
  - `test_noise_label_when_z_below_3`
- [ ] **Step 2–4:** FAIL → implement → PASS. **Step 5:** Commit `feat(scout): SKILLS-133089 topic signals and scoring`.

---

## PR: feat(scout): backtest replay

Branch `SKILLS-133098-backtest`. Spec §7.

### Task 11: Pipeline and CLI

**Files:**
- Create: `src/radar/scout/pipeline.py`, `src/radar/scout/cli.py`, `tests/scout/test_pipeline.py`
- Modify: `pyproject.toml` → `[project.scripts] radar-scout = "radar.scout.cli:main"`

**Interfaces:**
- Produces:
  - `run(con, as_of: date, mode: str = "live", client=None, cluster_fn=cluster.cluster, stages: tuple = ("collect","cluster","signals","score")) -> int` returns `run_id`. Later PRs append `"security","brief","digest"` to the default.
  - `backfill(con, as_of: date, days: int = 30, client=None) -> None` collects `[as_of - days, as_of - 1]` in one `backfill` run and clusters it.
  - `radar-scout init-db | run [--as-of D] | backfill --as-of D [--days N]`
- [ ] **Step 1: Failing test:** `test_run_end_to_end_with_fixtures` (MockTransport HN and GHSA fixtures, stubbed `ask_json`) → `topic_scores` has rows, and running the same `as_of` again leaves `raw_items` and `topics` counts unchanged (Review Focus 2, collector side).
- [ ] **Step 2–4:** FAIL → implement → PASS.

### Task 12: Labelled replay and metrics

**Files:**
- Create: `backtest/topics.yaml`, `src/radar/scout/backtest.py`, `tests/scout/test_backtest.py`

**Interfaces:**
- `backtest/topics.yaml`: one entry per topic. Fields: `name`, `label` (`positive|weak|decoy|perennial`), `keywords` (list), `hype_date`, `mainstream_date` (null until filled from Wikimedia), `our_first_item` (from the catalog CSV, or null), `wikipedia` (article title). Fill it with every topic in spec §7. **Check each date in its source before committing**, and drop any you can't confirm.
- Produces:
  - `keyword_cluster(con, run_id, as_of, topics: list[dict]) -> dict`: same signature as `cluster.cluster`, minus `prior_fn`. Assigns items whose title matches any keyword (case-insensitive, word-boundary) to a topic named after the entry, with no LLM (spec §7: the model knows 2024–25 outcomes). It's used through `run(cluster_fn=…)`.
  - `mainstream_date(client, article: str, start: date, end: date) -> date | None`: the first day Wikimedia daily views are more than 5× the median of the previous 60 days.
  - `replay(start: date, end: date, schema: str, topics_path: Path, keyword: bool = True) -> None`: a fresh schema, then backfill before `start`, then `run()` each day.
  - `evaluate(con, topics: list[dict], k: int = 5) -> dict`: `recall_at_k`, `median_lead_days` (vs mainstream), `median_lead_vs_ours`, `decoy_days_in_top_k`, `perennial_days_in_top_k`, plus `per_topic` rows.
  - `write_report(metrics: dict, daily_top: list, path: Path) -> None` writes markdown under `backtest/`.
  - CLI: `radar-scout backtest --from D --to D [--schema S] [--llm]`
- [ ] **Step 1: Failing tests** (synthetic `raw_items`, no network):
  - `test_keyword_cluster_matches_word_boundaries` ("uv" doesn't match "uvicorn")
  - `test_mainstream_date_is_first_5x_day`
  - `test_evaluate_lead_and_recall` (hand-built `topic_scores` → exact metrics)
- [ ] **Step 2–4:** FAIL → implement → PASS.
- [ ] **Step 5: Real runs** (free APIs; spec pass bars):
  - `uv run radar-scout backtest --from 2024-11-01 --to 2024-12-15` (MCP window)
  - the windows for the other positives
  - `uv run radar-scout backtest --from 2026-09-08 --to 2026-09-22 --llm` (Jev, with LLM clustering)
  - Record the metrics in the PR description. If the pass bars fail, tune only `config/scoring.yaml`, re-run, and record both runs.
- [ ] **Step 6:** Commit `feat(scout): SKILLS-133098 backtest replay`.

---

## PR: feat(scout): catalog coverage check

Branch `SKILLS-133090-catalog`. Spec §6.6.

### Task 13: Coverage from Curator or the CSV snapshot

**Files:**
- Create: `src/radar/scout/catalog.py`, `tests/scout/test_catalog.py`, `tests/fixtures/catalog/curator_page.json`, `tests/fixtures/catalog/catalog_sample.csv` (10 invented rows, no real enrollments)

**Interfaces:**
- Produces:
  - `@dataclass CatalogItem(name: str, skills: list[str], description: str, inserted_at: date | None, type: str)`
  - `CuratorCatalog(url: str, access_key: str, secret_key: str, client: httpx.Client)` with `.search(term: str) -> list[CatalogItem]`. Calls `GET {url}/api/v3/catalog?archived=false&q=<term>` with the same auth and headers as `../catalog/scripts/fetch-catalog-data.js` (read that file).
  - `CsvCatalog(path: Path)` with `.search(term)`. It reads the export format of `skill-deduplication/catalog_skills_network_2026-04-02.csv`; `inserted_at` = the earliest version date, or None for the 2020-11-19 bulk-import date.
  - `coverage(topic: dict, as_of: date, catalog) -> tuple[str, list[CatalogItem]]`. Searches the canonical name and each alias, then ignores items with `inserted_at > as_of`. Returns `covered` (canonical name or alias equals a skill, or appears as a word in the name), `partial` (appears only in descriptions) or `none`.
  - `catalog_from_env() -> CuratorCatalog | CsvCatalog`: Curator if `CURATOR_URL` is set, otherwise CSV from `CATALOG_CSV` (default `data/catalog.csv`).
  - Wire it into `score_topics(coverage_fn=lambda t, d: coverage(t, d, catalog))` in `pipeline.run`.
- [ ] **Step 1: Failing tests:**
  - `test_skill_match_is_covered`
  - `test_description_only_is_partial`
  - `test_items_after_as_of_ignored` (Review Focus 3)
  - `test_bulk_import_date_is_unknown`
  - `test_curator_request_has_auth_and_query`
- [ ] **Step 2–4:** FAIL → implement → PASS. **Step 5:** Commit `feat(scout): SKILLS-133090 catalog coverage check`.

---

## PR: feat(scout): security alerts

Branch `SKILLS-133086-security-alerts`. Spec §6.7.

### Task 14: Advisory selection and alert text

**Files:**
- Create: `src/radar/scout/security.py`, `tests/scout/test_security.py`

**Interfaces:**
- Produces:
  - `select_alerts(con, run_id: int, as_of: date) -> list[dict]`. `ghsa` items updated on `as_of`, filtered per `sources.yaml`. An advisory is new if it has no earlier `sends` row; it's re-sent if its severity rose or a `fixed_version` appeared since the last send. Advisories whose package or CVE appears in a `security` topic's items that day come first, then critical before high.
  - `security_news(con, run_id, as_of) -> list[dict]`: `kind='security'` topics with items in days 0–2 that match no advisory.
  - `alert_text(adv: dict) -> str`, e.g. `*critical* · pip \`requests\` <2.32.4 → fix 2.32.4 · CVE-2026-1234 · <https://github.com/advisories/GHSA-…|GHSA-…>` plus the summary line.
- [ ] **Step 1: Failing tests:**
  - `test_resend_only_on_severity_rise_or_new_fix`
  - `test_topic_mentioned_advisory_ranks_first`
  - `test_alert_text_exact`
- [ ] **Step 2–4:** FAIL → implement → PASS. **Step 5:** Commit `feat(scout): SKILLS-133086 security alerts`.

---

## PR: feat(scout): topic briefs and deep dives

Branch `SKILLS-133091-briefs`. Spec §6.8.

### Task 15: Briefs

**Files:**
- Create: `prompts/brief_v1.md`, `prompts/deep_dive_v1.md`, `src/radar/scout/brief.py`, `tests/scout/test_brief.py`

**Interfaces:**
- Consumes: `ask_json`, `research` from `radar.common.llm`.
- Produces:
  - `BRIEF_SCHEMA`: `{"why_rising": [{"text": str, "item_id": int}] (2–3), "who": str, "lab_outline": [str] (4–6)}`
  - `write_brief(con, topic_id: int, run_id: int) -> int` (`brief_id`). The prompt contains the topic's name and description and up to 30 of its items from days 0–6 (title, URL, `item_id`). It drops `why_rising` entries whose `item_id` wasn't in the prompt. It stores the `body` with `prompt = "brief_v1"`.
  - `write_deep_dive(con, topic_id: int, run_id: int) -> int`. Uses `research(prompt)` (Claude web search). It raises `RuntimeError("web search not approved for scout")` unless env `SCOUT_WEB_SEARCH=1`; the caller posts that message instead.
  - `render_brief(topic: dict, score_row: dict, body: dict, coverage_items: list) -> str`: Slack mrkdwn. The score breakdown and coverage lines come from code, never from the LLM.
- [ ] **Step 1: Failing tests:**
  - `test_brief_drops_unknown_item_ids`
  - `test_render_shows_breakdown_from_scores_not_llm` (the body contains a fake number; the rendered text shows only the `score_row` numbers)
  - `test_deep_dive_blocked_without_flag`
- [ ] **Step 2–4:** FAIL → implement → PASS. **Step 5:** Commit `feat(scout): SKILLS-133091 topic briefs and deep dives`.

---

## PR: feat(scout): slack digests and approvals

Branch `SKILLS-133092-slack`. Spec §6.9, §6.10.

### Task 16: Shared Slack helpers

**Files:**
- Create: `src/radar/common/slack.py`, `tests/scout/test_slack_common.py`

**Interfaces:**
- Produces: `web_client(token: str | None = None) -> slack_sdk.WebClient` (`SLACK_BOT_TOKEN`), and `post(client, channel: str, text: str, blocks: list | None = None, thread_ts: str | None = None) -> str` (returns `ts`).
- [ ] **Step 1:** Log the shared change in `coordination/goshanraj.md` and push to `main`.
- [ ] **Step 2:** `uv add slack-sdk slack-bolt`. **Step 3:** Failing test `test_post_passes_thread_ts` with a fake client → **Step 4:** implement → PASS.

### Task 17: Digest selection and messages

**Files:**
- Create: `src/radar/scout/digest.py`, `tests/scout/test_digest.py`

**Interfaces:**
- Produces:
  - `select_topics(con, run_id: int, as_of: date, cfg: dict) -> list[dict]`. Course topics scored in this run, applying the resend rule: never sent, or `mentions(days 0–2) >= 2 × mentions_at_send` of the last send and that send was ≥ 3 days ago. Ordered by priority.
  - `course_blocks(rows: list[dict], as_of: date) -> list[dict]`: Block Kit. One section per topic with name, priority, `N·U·R·T`, stage and labels, and actions `approve|reject|too_early|already_covered`, plus `write_brief` when there's no brief. The `value` is the `send_id`.
  - `security_blocks(alerts: list[dict], news: list[dict]) -> list[dict]`
  - `send_digests(con, run_id: int, as_of: date, client, cfg: dict) -> dict`. Inserts `sends` rows first (unique on `(run_id, topic_id)` and `(run_id, advisory_id)`), posts the parent message, posts each top-5 brief threaded under it, and updates `slack_ts`. If rows already exist for this run, it posts nothing (Review Focus 2). It posts nothing when the lists are empty.
- [ ] **Step 1: Failing tests:**
  - `test_resend_rule_mentions_doubled_and_3_days`
  - `test_every_new_topic_listed_top5_briefed`
  - `test_send_twice_same_run_posts_once` (Review Focus 2)
  - `test_empty_posts_nothing`
- [ ] **Step 2–4:** FAIL → implement → PASS.

### Task 18: Button handling (Bolt, Socket Mode)

**Files:**
- Create: `src/radar/scout/slack_app.py`, `tests/scout/test_decisions.py`

**Interfaces:**
- Produces:
  - `record_decision(con, send_id: int, action: str, slack_user: str) -> bool`. Appends to `decisions`, sets `sends.status` and `decided_*` to the latest action, and returns True only the first time `approve` is recorded for the topic (the caller queues a deep dive only then).
  - `build_app(con_factory, enqueue: Callable[[str, dict], None]) -> slack_bolt.App`: handlers for the 5 action IDs. Each one acks, calls `record_decision`, and on the first approve calls `enqueue("briefs.write-queue", {"kind": "deep_dive", "topic_id": …})`; `write_brief` enqueues `{"kind": "brief", …}`. It updates the message to show "<action> by <@user>".
  - CLI: `radar-scout slack` starts `SocketModeHandler(app, SLACK_APP_TOKEN)`.
- [ ] **Step 1: Failing tests:**
  - `test_latest_click_wins_and_all_stored` (Review Focus 5)
  - `test_deep_dive_queued_once` (approve, reject, approve → True, False, False)
- [ ] **Step 2–4:** FAIL → implement → PASS.
- [ ] **Step 5:** Add `"security","brief","digest"` to `pipeline.run` stages. Brief = `write_brief` for the top `briefs_per_day` selected topics.
- [ ] **Step 6:** Manual check in the Slack workspace (needs the app + tokens): run `radar-scout run`, see both digests, click each button, and confirm the `sends`/`decisions` rows. Commit `feat(scout): SKILLS-133092 slack digests and approvals`.

---

## PR: feat(scout): bullmq workers and docker-compose

Branch `SKILLS-133086-queues`. Spec §6.1, §6.2.

### Task 19: Queues and workers

**Files:**
- Create: `src/radar/scout/queues.py`, `src/radar/scout/worker.py`, `tests/scout/test_queues.py`

**Interfaces:**
- Produces:
  - `QUEUES = {"collect": "scout.collect-queue", "cluster": "topics.cluster-queue", "signals": "topics.signal-queue", "score": "topics.score-queue", "brief": "briefs.write-queue", "digest": "digests.send-queue"}`
  - `JOB_OPTS = {"removeOnComplete": {"age": 604800}, "removeOnFail": {"age": 604800}}`. Collect jobs add `{"attempts": 3, "backoff": {"type": "exponential", "delay": 30000}}`.
  - `async enqueue(stage: str, data: dict) -> str` (job ID).
  - `async trigger(as_of: date | None = None) -> int`: creates a live run and enqueues one collect job per enabled source with `{"run_id", "source"}`.
  - `worker.process(stage: str, data: dict) -> None`: opens a connection and calls the stage function. When collect finishes it calls `source_done` and, if all are done, enqueues cluster. Each later stage enqueues the next; digest calls `finish_run`. Brief jobs with `kind` call `write_brief`/`write_deep_dive` and post into the topic's thread.
  - `async main()`: one bullmq `Worker` per queue (concurrency 5 for collect, 1 for the others). After each job it touches `/tmp/heartbeat`.
  - CLI: `radar-scout trigger`, `radar-scout worker`.
- [ ] **Step 1:** `uv add bullmq`. Add the `redis` service (`redis:7`, port 6379) to `compose.yaml`.
- [ ] **Step 2: Failing tests** (skip if Redis is unreachable):
  - `test_trigger_enqueues_one_collect_per_source`
  - `test_last_collect_enqueues_cluster_once` (stubbed stage functions)
- [ ] **Step 3–4:** implement → PASS.

### Task 20: Image and compose

**Files:**
- Create: `Dockerfile`, `.dockerignore`
- Modify: `compose.yaml`, `README.md`

- [ ] **Step 1:** Write a multi-stage `Dockerfile`: `python:3.12-slim` build stage with `uv sync --frozen --no-dev`, then a runtime stage that copies `.venv` and `src`, plus `config`, `prompts` and `migrations`, then `useradd -u 1001 skillsnetwork` and `USER 1001`.
- [ ] **Step 2:** In `compose.yaml`, add `scout-worker` (`radar-scout worker`, healthcheck: `/tmp/heartbeat` modified within 10 min), `scout-slack` (`radar-scout slack`) and `scheduler` (supercronic, `0 12 * * *` UTC = 07:00 Toronto, runs `radar-scout trigger`). All use `env_file: .env`.
- [ ] **Step 3:** `docker compose up -d --build`, then `docker compose run --rm scout-worker radar-scout init-db`, then `docker compose run --rm scout-worker radar-scout trigger`. Expected: worker logs show every stage in order and `runs.finished_at` is set.
- [ ] **Step 4:** Add a "Scout" section to the README (env vars, compose commands, backtest command). Commit `feat(scout): SKILLS-133086 bullmq workers and docker-compose`.

---

## PR: feat(scout): github collector

Branch `SKILLS-133086-github`. Spec §5.

### Task 21: GitHub repos as a second source

**Files:**
- Create: `src/radar/scout/collect/github.py`, `tests/scout/test_github.py`, `tests/fixtures/github/*.json`
- Modify: `config/sources.yaml` (`github.enabled: true`, `min_stars: 50`), `src/radar/scout/cluster.py` (candidate sources include `github`), `src/radar/scout/score.py` (the `teachable` third check becomes "repo has an OSI licence" when a GitHub item is present)

**Interfaces:**
- Produces: `github.fetch(client, start: datetime, end: datetime, min_stars: int) -> list[RawItem]`. Uses `GET https://api.github.com/search/repositories?q=created:<s>..<e> stars:>=<min>&sort=stars&per_page=100`. Source `"github"`, `external_id = full_name`, URL = `html_url`, title = `full_name: description`. `metrics = {stars, license, topics}`. `author_hash` from the owner login. Search is limited to 30 requests a minute: sleep on a 403 with `X-RateLimit-Reset`.
- [ ] **Step 1: Failing tests:**
  - `test_github_fields_and_licence`
  - `test_rate_limit_sleeps_until_reset` (fake clock)
  - `test_hn_plus_github_counts_two_sources`
- [ ] **Step 2–4:** FAIL → implement → PASS.
- [ ] **Step 5:** Re-run the Jev and MCP backtests. Record the change in the metrics in the PR. Commit `feat(scout): SKILLS-133086 github collector`.

---

## After the stack

- Update CLAUDE.md "weekly Slack brief" → daily (a shared file: log it first), and comment on SKILLS-133092 with the change.
- Append to `coordination/decisions.md` once Kevin agrees: Postgres for scout, Conventional Commits.
- `detect-secrets` pre-commit hook and `.secrets.baseline`: add once Kevin answers Q2 in `coordination/goshanraj.md`.
