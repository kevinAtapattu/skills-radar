# Topic scout: design

- **Date:** 2026-12-10
- **Owner:** Goshanraj Govindaraj (`src/radar/scout/`)
- **Jira:** epic SKILLS-133083; SKILLS-133086 to 133092; proof tickets SKILLS-133098 to 133102
- **Status:** draft for Goshanraj's approval (reviewed by a builder check on 2026-12-10; items marked "Claude's call" are for Goshanraj to check)

## 1. Why this exists

Skills Network wins enrollments by being early. When a tech topic takes off, the first good course or lab on it gets the traction. Two recent examples:
- **Jev**, TypeSafe AI's "decision model" (typed, calibrated answers instead of free text). It entered early access on 2026-09-15, TechCrunch covered it on 2026-09-18, and open-weight copies followed. A course started that week would have been early.
- **Post-quantum cryptography** is rising now (December 2026).

The scout watches public tech chatter every day and catches topics like these while they're still rising. It tells two groups of people in Slack:
- **Data scientists**, who build courses. They get a short brief per rising topic. If they approve it, they get a deeper write-up. The scout never builds a course, because people always build courses.
- **Engineers**, who need to know about serious vulnerabilities in packages they might use (Python and JavaScript), so they can upgrade.

## 2. Goals, non-goals, anti-goals

**Goals**
- Every day, find new and rising tech topics and serious vulnerabilities from public sources.
- Score each topic with a plain, inspectable formula: how fast it's growing, how new it is, whether employers want it, and whether our catalog already covers it.
- Send each day's best topics to Slack as short briefs. Data scientists can approve or reject each one, and an approval triggers a deeper write-up.
- Send engineers a daily list of serious Python and JavaScript vulnerabilities, with the fixed version.
- Prove it works with a backtest: rewound to before 2026-09-15, using only data from before each day, the scout raises Jev by 2026-09-19. Run live today, it raises post-quantum cryptography.

**Non-goals**
- Writing courses, lab code or social posts.
- Scanning our own repos for affected dependencies. Engineers get a general alert and check their own code.
- A web UI. Slack is the only interface.
- Platforms beyond the sources listed in §5.

**Anti-goals** (it fails if any of these happen, even if everything else works)
- Anything is posted publicly or acted on automatically.
- The same topic shows up in Slack two days in a row with nothing new.
- Scores come from an LLM's opinion instead of a formula you can inspect.
- The backtest leaks the future, for example a search for 2026-09-12 that returns pages written in October.
- Slack gets noisy enough that people mute it.
- Usernames or other personal data from posts get stored.

## 3. Constraints

- Python only for the agent (CLAUDE.md). Package manager is uv; Python 3.12.
- **Outside services must be approved first** (SKILLS-133084, recorded in `coordination/decisions.md`).
  - Approved today: the Claude API and its web search tool. The web search approval only names the reach side, so it needs extending to the scout.
  - Waiting: Tavily, Parallel, the X API (pay-per-use), the Reddit API, and the free Hacker News, GitHub and security-advisory APIs.
  - Any collector for an unapproved source ships switched off.
  - **Testing exception (Goshanraj, 2026-12-10):** the free, keyless APIs (Hacker News Algolia, GitHub REST, GitHub Advisory Database, OSV) may be called while building and testing, including the Jev backtest, before formal approval. This doesn't cover Claude web search for the scout, Tavily, Parallel, X or Reddit; those stay off until approved. Until then, briefs are written from stored items only.
- **Deadline:** hackathon demo on 2026-12-18.
- **Claude API spend:** no fixed budget. Still pre-filter items (e.g. Hacker News stories with 20+ points or 10+ comments) so clustering a 28-day backfill stays in the low thousands of items.
- All LLM calls go through `src/radar/common/llm.py`.
- `src/radar/reach/` belongs to Kevin. Changes to `common/`, `config/`, `prompts/` or `CLAUDE.md` are logged in `coordination/goshanraj.md` before they're made.
- **Follow Skills Network org conventions.** These were found by reading the sibling repos on 2026-12-10:
  - Queues use BullMQ on Redis, named the way `core-services` names them (`core-services/docs/JOBS.md`, `core-services/.agents/skills/repo-conventions/SKILL.md`).
  - Scheduled work is started by a Kubernetes CronJob, never a BullMQ repeating job (`mark/helm-chart/mark-jobs/templates/*cronjob.yaml`, `helm-charts/sn-support/templates/auto-escalate-cronjob.yaml`).
  - IBM `detect-secrets` runs as a pre-commit hook with a `.secrets.baseline`. Every org repo has one.
  - Commits follow Conventional Commits, and every PR references its Jira ticket. This is pending Kevin's agreement; see §11.
  - Docker images are multi-stage and run as a non-root user (ID 1001).
  - Configuration comes only from environment variables, checked at startup and listed in `.env.example`.
  - Secrets live in IBM Cloud Secrets Manager (`wiki/docs/team/development-secrets/ibm-cloud-secrets-manager.md`).
  - Logs are JSON on stdout. Each worker writes a heartbeat file for its liveness check (`core-services/src/jobs/worker-heartbeat.ts`).

## 4. Approaches considered

| | Approach | Trade-off | Verdict |
|---|---|---|---|
| A | Pull posts from every source, store them, count mentions per topic over time | Real, inspectable growth numbers, and easy to backtest. Needs an approved API per source; scraping X broadly is expensive ($0.005 per post read) | Good core, too costly for X |
| B | One Claude web-search call a day: "what's rising in tech?" | Uses only approved services and is quick to build. But it can't be backtested (search returns today's pages), and "growth" becomes the model's opinion, which breaks the plain-scoring rule | Rejected |
| **C** | **A's pipeline on the free sources that can filter by date (Hacker News, GitHub, advisories). Search and X counts only check topics that are already candidates; they never feed the counts.** | Backtestable and cheap. X adds signal without the cost of scraping. Search providers can be compared on the Jev backtest | **Picked by Goshanraj, 2026-12-10** |

Running the bot on a team Claude seat (claude.ai) was ruled out. Seats are meant for one person. A bot would depend on that person's login and usage limits, and is probably outside the plan terms. The approved API key is the right tool.

## 5. Sources

| Source | What we take | Date filter for backtest | Status |
|---|---|---|---|
| Hacker News (Algolia HN Search API, `search_by_date` with `created_at_i` filters) | All stories and Show HN posts in the window (title, URL, points, comment count, created time) plus per-day comment counts. No filtering at collection: the `min_comments` threshold is applied at clustering using comments received by `as_of`, and `min_points` only in live runs, since points are always today's total (ruling 2026-12-10). Live runs collect a trailing 2 days so late-posted stories are refreshed | Yes | Free; needs recording as approved |
| GitHub (REST search API) | Repos created or pushed recently and their star counts; trending topics | Creation date yes. Star history isn't available retroactively, so in a backtest stars are counted as of the run date (a known limit) | Free; needs recording as approved |
| Security advisories (GitHub Advisory Database, plus OSV for detail) | Advisories for the `pip` and `npm` ecosystems: ID (GHSA/CVE), package, affected range, fixed version, severity, published time | Yes | Free; needs recording as approved |
| Web search (`common/search.py`: Claude web search now; Tavily or Parallel after approval) | Context for candidate topics (articles, announcements), and job-demand checks | Provider-dependent. Not yet confirmed for Tavily or Parallel. Claude web search has none, so in backtests the brief's search step is skipped | Claude: approved (needs extending to scout). Others pending |
| X (pay-per-use API, counts endpoint only) | Hourly or daily post counts for a candidate topic's search terms | Pay-per-use access to past counts is unconfirmed | Pending approval and budget |
| Reddit (API) | Hot and new posts in chosen tech subreddits | Limited | Pending approval |
| Job postings (SKILLS-133087) | Employer-demand count per topic | Depends on the source | Source not chosen yet; see §11 |

Sources and their settings (subreddits, search terms, ecosystems, minimum severity) go in `config/sources.yaml`.

## 6. Architecture

### 6.1 Pipeline

```
K8s CronJob / local scheduler (daily, 07:00 America/Toronto)
  └─ radar scout trigger  → creates a run, enqueues collect jobs
scout.collect-queue      one job per source → raw_items (dedup by source + external id, and by URL)
topics.cluster-queue     Claude assigns new items to known topics or creates new ones; drops non-tech → topics, item_topics
topics.signal-queue      daily mention/engagement counts per topic and source (+ X counts for candidates) → topic_signals
topics.score-queue       plain formula + catalog check → topic_scores (with breakdown)
briefs.write-queue       Claude writes briefs for topics that pass the resend rule → briefs
digests.send-queue       posts the course-topic digest and the security digest to Slack → sends
```

Security advisories skip clustering. They go straight from `raw_items` to their own filter (§6.7) and into the security digest.

- **Jobs carry only `{run_id}`** (plus `source` for collect jobs). All data lives in database tables, as CLAUDE.md requires.
- **Each stage enqueues the next one when it finishes.** Collect fans out to one job per source. The last collect job to finish (checked by counting finished sources in the `runs` table) enqueues clustering. BullMQ flows (parent jobs that wait for their children) would be neater, but support for them in the Python `bullmq` package needs checking. If they work, the builder may use them.
- **Job settings** follow `core-services/src/jobs/config.ts`:
  - Finished and failed jobs are removed after 7 days.
  - Each job has a generated unique ID.
  - Collect jobs retry 3 times with exponential backoff (outside APIs fail sometimes). Other stages don't retry, so a failure is seen instead of paying for LLM calls twice.
- **Workers stay thin.** Each one calls a plain function in `src/radar/scout/` that takes a `run_id` and a database connection, so it can be tested and run without Redis.
- **One CLI runs a whole day in-process, with no queue:** `radar scout run [--as-of DATE]`. The backtest and tests use it.
- **Build order (Claude's call):** the in-process `radar scout run` comes first. The BullMQ workers and docker-compose wrap it afterwards, still within the MVP. The pipeline then works and can be backtested even if Redis or BullMQ setup slips.

### 6.2 Runtime

- **For the hackathon:** docker-compose on one machine with `redis`, `postgres`, `scout-worker` (consumes all scout queues) and `scheduler`. The scheduler is a small container that runs `radar scout trigger` daily. The builder picks how; supercronic is fine.
- **Later:**
  - a Helm chart in `helm-charts/skills-radar/`, with workers as a Deployment and the trigger as a CronJob (`concurrencyPolicy: Forbid`)
  - a release entry in `apps-faculty-deploy`
  - secrets from IBM Cloud Secrets Manager via ExternalSecret
  - production deploys need a full-time developer's approval
- **Image:** multi-stage, `python:3.12-slim` base (the org has no Python base image), uv for installing, non-root user 1001.

### 6.3 Storage (Postgres)

Moving from SQLite to Postgres is proposed to Kevin (§11). `common/db.py` returns a connection from `DATABASE_URL`.

**Whatever Kevin answers (Claude's call):**
- The scout uses Postgres from the start. Its tables live only in Postgres.
- The reach side stays on SQLite until Kevin moves it. The scout never edits `src/radar/reach/`.
- If Kevin says no, the scout keeps its own Postgres and reads `reach_stats` from his SQLite file for "how to promote".

Main tables:

- `runs`: `run_id`, `as_of` (date the run pretends is "today"), `mode` (live or backtest), `started_at`, `finished_at`, `sources_done`.
- `raw_items`: `source`, `external_id`, `url`, `title`, `text` (short excerpt), `created_at`, `metrics` (JSON: points, comments, stars), `fetched_at`, `run_id`.
  - Unique on (`source`, `external_id`). `url_norm` is indexed but **not unique** (ruling 2026-12-10): each source's item is kept, so a link posted on HN and in an advisory counts toward both sources, and HN reposts keep their comments.
  - **No author usernames are stored.**
- `topics`: `topic_id`, `name`, `canonical_name`, `aliases[]`, `kind` (`course` or `security`), `topic_type`, `description`, `first_seen`.
- `item_topics`: `item_id`, `topic_id`.
- `topic_signals`: `topic_id`, `date`, `source`, `mentions`, `engagement`.
- `topic_scores`: `run_id`, `topic_id`, `growth`, `newness`, `demand`, `catalog_gap`, `coverage` (`covered`, `partial` or `none`, plus matching catalog items), `score`, `breakdown` (JSON).
- `briefs`: `brief_id`, `topic_id`, `run_id`, `kind` (`brief` or `deep_dive`), `body`, `prompt` (prompt file stem, as `reach/tag.py` does), `created_at`.
- `sends`: `topic_id` (or `advisory_id`), `brief_id`, `channel`, `slack_ts`, `score_at_send`, `mentions_at_send`, `sent_at`, `status` (`pending`, `approved`, `rejected`, `too_early` or `already_covered`), `decided_at`. The deciding user is stored as a Slack user ID only.

**Backtest rule:** every query reads only rows with `created_at <= as_of`. A backtest writes to its own schema or database, so it never touches live data.

### 6.4 Clustering and dedup (SKILLS-133088)

Dedup works at three levels:
1. **Items.** The same post from the same source is stored once (unique keys above). The same URL from two sources is stored once per source, and each counts toward its own source's signals. Before calling the LLM, an unassigned item whose `url_norm` matches an already-assigned item inherits that topic.
2. **Topic names** (rules tightened in review, 2026-12-10, so new model generations are never merged into old ones).
   - New candidate names are normalized: lowercase; strip only dotted v-versions (`v0.2`); drop punctuation except `+#`; collapse whitespace. Then they're mapped through the canonical skill map from `skill-deduplication/changes_corrected.json`, copied into `config/skill_aliases.json`. Model-family entries such as "Llama" → "LlamaIndex" and "DeepSeek-R1" were removed.
   - A name merges into an existing topic automatically only on an exact canonical or alias match, or when all three hold: Levenshtein ratio ≥ 0.90, both names ≥ 8 characters, and the same numbers in both ("Claude Opus 5" never merges into "Claude Opus 4"). Otherwise the LLM decides.
3. **Topic meaning.** Claude gets a batch of new items (title + excerpt, about 100 per call) and, for each, the shortlisted known topics. It must either reuse an existing `topic_id`, create a new topic (name, one-line description, `kind`, and topic type: `framework_tool`, `technique`, `model_release`, `concept` or `news`; see §6.5), or mark the item "not tech" so it's dropped. It returns JSON via `ask_json`; the prompt lives at `prompts/cluster_v1.md`. "Jev decision model" and "TypeSafe Jev" end up as one topic, with the second name added to `aliases`.

If the topic list grows past about 500 and the fuzzy shortlist misses meaning-level matches, add a small local embedding model to build the shortlist. It runs on our own machine, so it needs no new service approval. It isn't needed for the first version.

### 6.5 Scoring (SKILLS-133089)

Revised on 2026-12-10 after two research passes (outside trend-detection methods, plus our own catalog and enrollment history). Plain arithmetic: every number is shown in the digest and stored in `topic_scores.breakdown`. Weights, caps and windows go in `config/scoring.yaml`.

**Nothing is filtered out by the score (Goshanraj, 2026-12-10).** Every new tech topic reaches the data scientists with its score and labels, and they decide. The score only sets the order. The only items dropped before scoring are non-tech items (clustering, §6.4) and `security` topics, which go to the security digest.

**What "good" means for us.** From `skill-deduplication/catalog_skills_network_2026-04-02.csv` (cumulative enrollments and first-release dates for 1,369 items):
- Hyped topics that paid off were **things learners build with** and that lasted months: RAG (Coursera course 42k enrollments), LangGraph / agentic AI (82 items; Coursera 37k), CrewAI (3.3k on one guided project).
- Being early on **model releases and buzzwords** did not pay off. DeepSeek guided projects launched within weeks and got 71–248 enrollments each; vibe coding got 57–133.
- **MCP** was the right kind of topic, but our first item came about a year after the hype began (2024-11 → 2025-11). This is the miss the scout exists to prevent.

The formula therefore rewards urgency and hands-on relevance, and labels topic type. It still sends model releases, ranked by score, as the user decided.

**Inputs, per topic, as of `as_of`:**
- `r` = items + Hacker News comments in days 0–2 (each counted on its own timestamp)
- `λ` = daily baseline = (count over days 3–30) / 28
- `daily[d]` = count on each of the last 7 days
- `sources` = distinct sources that saw the topic in the last 3 days (an HN thread plus GitHub star growth within 48h counts as two)
- `authors` = distinct authors in the last 3 days, counted without storing usernames (hash them in memory)
- `prior_year` = Hacker News mentions of the topic's name and aliases in the 365 days before the topic was first seen (one Algolia query)

**Urgency U (0–1).**
- `g = clip(log2((r/3 + 0.5) / (λ + 0.5)) / 4, 0, 1)`: per-day rate vs baseline; 16× or more = 1.0.
- `p = (days in last 7 with daily[d] > λ + 1) / 7`: a lasting rise, not a one-day spike.
- `b = min(sources − 1, 2) / 2`: whether sources agree.
- `U = 0.5·g + 0.3·p + 0.2·b`.
- A **significance check** `z = (r − 3λ) / sqrt(3λ + 1)` is stored and shown. If `z < 3`, the topic gets the label *noise?*. This is a Poisson-style test with a +1 floor, so 4 items on a zero baseline still passes (z = 4).

**Newness N (0–1).** `N = exp(−prior_year / 50)`. This uses a year of Hacker News history, not our own first-seen date, so perennial topics ("Python", "Kubernetes") never look new however fast they spike.

**Relevance R (0–1).**
- `teachable` = share met of: official docs or repo with install steps; a pip or npm package; free tier or open licence. Checked from collected items and GitHub metadata.
- `learn_intent = min(3 × share of items whose titles read as tutorials, i.e. "how to", "tutorial", "getting started", "Show HN", "example", 1)`
- `gap`: catalog coverage none = 1.0, partial = 0.5, covered = 0.1. Covered topics still appear, ranked low and labelled.
- `demand`: job-posting signal, only a small boost; 0 when unknown. It never penalises, because job postings lag social buzz by months.
- `R = 0.35·teachable + 0.25·learn_intent + 0.25·gap + 0.15·demand`

**Topic type T.** Clustering labels each topic `framework_tool`, `technique`, `model_release`, `concept` or `news`. That label is LLM output; the weight is plain config, set from our enrollment history above. Starting values: framework_tool 1.0, technique 0.9, concept 0.7, model_release 0.6, news 0.4. These change the order, never whether a topic is shown.

**Priority** `= N × U × R × T`, shown with each part. Multiplying means a topic must be new, rising and relevant at the same time to rank high.

**Labels shown with every topic:**
- stage, one of:
  - *too early*: one source, no docs, fewer than 3 authors
  - *sweet spot*: 2 or more sources, docs exist, elevated on at least 4 of the last 7 days, not covered
  - *saturated*: 7-day rate below its 28-day peak
- *already covered* (with the catalog items)
- *noise?* (z < 3)
- the topic type

**Minimum evidence to be listed:** 2 items from at least 2 authors. That's the floor below which a "topic" is just one post.

### 6.6 Catalog coverage (SKILLS-133090)

- **Query:** `GET {CURATOR_URL}/api/v3/catalog?archived=false&q=<canonical name>` (and `skills=<canonical name>`), with Basic auth `CURATOR_ACCESS_KEY:CURATOR_SECRET_KEY`. This is the same as `catalog/scripts/fetch-catalog-data.js` and `weekly-releases`.
- **Rule:**
  - `covered`: a published course or project has the topic as a skill, or in its name.
  - `partial`: the topic only shows up in descriptions.
  - `none`: no hits.
- The matching catalog items are stored so the brief can say "we have X, which touches on this".
- Results are cached for each run.
- **In backtests** (Claude's call), only catalog items whose `inserted_at` is on or before `as_of` count. Curator already sorts by `inserted_at`. If Curator doesn't return that field, the backtest report says coverage reflects today's catalog.

### 6.7 Security alerts (engineer audience)

- **Keep an advisory if** its ecosystem is `pip` or `npm`, its severity is high or critical, and it was published or updated since the last run. Advisories with no fix yet are sent too, marked "no fix yet" (ruling 2026-12-10), so engineers can mitigate. Advisories mentioned in collected Hacker News or GitHub items are ranked first.
- **No LLM is involved.** The alert is a template: package, affected versions, fixed version, severity, a one-line summary from the advisory, and links (GHSA/CVE).
- **Dedup is by advisory ID.** An advisory is sent again only if its severity rises or a fix appears where there was none.
- **Sent once a day** to the security channel. Engineers don't approve anything; the alerts are information only.

**Security topics from clustering** (Claude's call). Clustering sets `kind = security` only for a specific incident someone may need to act on: a named vulnerability, breach or compromised package. Broad security subjects like post-quantum cryptography are `course` topics.
- If a `security` topic matches an advisory (same package or CVE/GHSA), that advisory is ranked first.
- If it doesn't, it's listed under "in the news" in the security digest, with its links.
- Security topics are never scored or sent as course briefs.

### 6.8 Briefs (SKILLS-133091)

Full briefs are written for the 5 highest-priority new topics each day (`briefs_per_day` in `config/scoring.yaml`). Every other new topic is still listed in the digest (§6.10) with a **Write brief** button that queues a brief on demand (Claude's call, to keep Slack readable while leaving nothing out). Claude writes each one from the topic's stored items, plus web-search context in live runs only. Prompt: `prompts/brief_v1.md`. Each brief has:
- **why it's rising:** 2–3 bullets that each link a source item
- **who would learn it:** target learners and the jobs they hold
- **suggested lab outline:** 4–6 steps
- **score breakdown:** filled in from `topic_scores` by code, not by the LLM
- **catalog coverage:** filled in by code
- **how to promote:** later, from Kevin's `reach_stats` for the topic's tag. This depends on how the reach side maps scout topics to its tag `topic` values, and is left out until that's agreed.

**Approval → deep dive.** When a data scientist clicks Approve, a `briefs.write-queue` job runs `research()` from `common/llm.py`. Prompt: `prompts/deep_dive_v1.md`. It covers more sources, current state, existing courses elsewhere, prerequisites and a fuller lab plan. The result is posted as a threaded reply under the brief. Reject records the decision and does nothing else.

### 6.9 Resend rule

A course topic is listed in the digest only if:
- it has never been sent, or
- its 3-day mention count is at least 2× what it was when last sent (`mentions_at_send`, stored in `sends`), and it wasn't sent in the last 3 days.

The rule uses mentions, not the 0–1 score (Claude's call). "Grows a lot" means the chatter doubled, and a capped score can't double from 0.6.

This holds whether the last brief was approved, rejected or ignored. A re-sent brief says "sent before on DATE (approved/rejected); mentions since went from A to B".

### 6.10 Slack (SKILLS-133092)

- **Bolt for Python in Socket Mode.** Socket Mode needs no public URL, so it works with docker-compose on one machine.
- **The scout gets its own Slack app** (Claude's call). In Socket Mode, Slack spreads one app's events across every open connection, so if the scout and reach shared an app, each process would receive the other's button clicks. `common/slack.py` holds shared helpers only (client setup, message formatting). Each agent runs its own app and listener. The Approve/Reject handlers run in the `scout-worker` container.
- **Two channels,** set in `config/sources.yaml`: one for course topics (data scientists) and one for security (engineers).
- **The course digest is sent once a day:**
  - One parent message with **every** new or re-sent topic that day, ranked by priority. Each is one line: name, priority, U/N/R/T, stage and labels.
  - The top 5 each get a threaded full brief.
  - Every topic has buttons: **Approve**, **Reject**, **Too early**, **Already covered**. Topics without a brief also get **Write brief**.
  - Each button click is stored in `sends` as a label for tuning (§7). If there are no new topics, nothing is posted.
- **The security digest is sent once a day:** one message with the day's alerts and an "In the news" list of security stories that match no advisory, or nothing when both are empty (ruling 2026-12-10).
- **Follow `wiki/docs/team/privacy/slack-app-privacy.md`.**
- **This changes the plan:** CLAUDE.md and SKILLS-133092 say "weekly". Goshanraj decided on daily (2026-12-10) to get on trends first. Kevin has been told. CLAUDE.md, the Jira ticket and `decisions.md` need updating.

### 6.11 Code layout

```
src/radar/common/   db.py, search.py, slack.py (new, shared)  ·  llm.py (existing)
src/radar/scout/
  collect/          hn.py, github.py, advisories.py, x_counts.py, reddit.py (off until approved), jobs.py (later)
  cluster.py        dedup + Claude topic assignment
  signals.py        daily counts per topic and source
  catalog.py        Curator coverage check
  score.py          formula
  security.py       advisory filter + alert text
  brief.py          briefs and deep dives
  digest.py         Slack messages and approve/reject handlers
  pipeline.py       run(as_of) chains the stages in-process
  queues.py         queue names, job options, enqueue helpers
  worker.py         BullMQ workers (thin: call the functions above)
  backtest.py       replays a date range
config/             sources.yaml, scoring.yaml, skill_aliases.json
prompts/            cluster_v1.md, brief_v1.md, deep_dive_v1.md
tests/fixtures/     fake raw items, topics and advisories
```

## 7. Backtest and proof (SKILLS-133098 to 133102)

**Replay.**
- **Command:** `radar scout backtest --from DATE --to DATE`. It runs `pipeline.run(as_of=d)` for each day `d`, in a separate database or schema.
- **Backfill first.** The baseline window (30 days) and newness (365 days of Hacker News history) need data before the first replay day. Collect the previous 30 days into `raw_items` and cluster and count them without scoring. `prior_year` comes from a single Algolia count query per topic.
- **No future data:**
  - Collectors pass `before = as_of`.
  - Only counts are used: no points or stars, since those are today's totals.
  - Catalog coverage counts only items whose `inserted_at ≤ as_of`.
  - Web search is skipped unless the provider can filter by date.
  - Claude Opus 5.5's training ends June 2026, so Jev isn't in its knowledge. For 2024–25 topics the model *does* know the outcome, so backtests of those score topics from **keyword lists**, without LLM clustering. Clustering is tested separately on fixtures.

**Test set** (`backtest/topics.yaml`; every date checked before use):
- **Positives, from our own catalog (topics that paid off):** RAG, LangGraph / agentic AI, CrewAI, LLM fine-tuning, MCP (hype 2024-11-25; our first item 2025-11-10).
  - Outside positives: A2A (2025-04-09), OpenAI Agents SDK (2025-03-11), GraphRAG (2024-07-02), NIST post-quantum standards (2024-08-13), uv, Claude Code.
  - Jev (early access 2026-09-15).
- **Weak for us:** DeepSeek R1 (2025-01-20; our projects got 71–248 enrollments), vibe coding (2025-02-02).
- **Decoys that spiked and died:** Reflection 70B (2024-09-05), Rabbit R1 (2024-01-09), CrowdStrike outage (2024-07-19), xz backdoor (2024-03-29; news, not a course).
- **Perennial topics that must never look new:** Python, Kubernetes, ChatGPT, JavaScript, Docker.
- **"Mainstream date"** per topic: the first day Wikipedia page views pass 5× their prior median (Wikimedia REST API, free and keyless; treated as covered by the testing exception in §3).

**Metrics, per formula version.** Compare four versions: raw volume, the original draft, ratio only, and §6.5.
- **recall@5:** share of positives that reach the top 5 on some day before their mainstream date
- **lead time:** days between first top-5 appearance and the mainstream date, and between first top-5 appearance and *our* first catalog item (for MCP this should be about 11 months)
- **decoy rate:** days decoys spend in the top 5
- **perennial rate:** must be 0
- **weak-topic position:** DeepSeek and vibe coding should be listed but rank below the positives

**Pass bar to start with:** recall@5 ≥ 60%; median lead ≥ 14 days before mainstream; perennial topics never in the top 5; each decoy in the top 5 for ≤ 2 days; Jev in the top 5 between 2026-09-15 and 2026-09-19; post-quantum cryptography in the top 10 on a live run.

**Tuning.**
- Caps, the significance check and the persistence threshold are tuned on the backtest only, then frozen.
- After launch, button clicks (approve, reject, too early, already covered) are labels. After about 50, a logistic regression on the stored components *suggests* new weights; a person reviews them and edits `config/scoring.yaml`.
- Later (needs Curator credentials): compare 90-day enrollments of courses built from scout briefs with the median for the same platform and type, via `GET /api/v2/metrics`.

**Report:** daily top 10 with breakdowns, plus the metrics table, saved under `backtest/`. Raw data stays in `data/`.

**Search provider bake-off:** once Tavily and Parallel are approved, rerun with each and keep the one that gives the best lead time on the positives with the fewest decoys.

## 8. Configuration and secrets

Environment variables, checked at startup. A missing required variable stops the process with a clear message.
- `DATABASE_URL`, `REDIS_URL`
- `ANTHROPIC_API_KEY`
- `SLACK_BOT_TOKEN`, `SLACK_APP_TOKEN`
- `CURATOR_URL`, `CURATOR_ACCESS_KEY`, `CURATOR_SECRET_KEY`
- `GITHUB_TOKEN` (raises rate limits)
- later: `X_BEARER_TOKEN`, `REDDIT_CLIENT_ID` / `REDDIT_CLIENT_SECRET`, `TAVILY_API_KEY` / `PARALLEL_API_KEY`

All are listed in `.env.example`. Locally they're in `.env`, which is gitignored. Deployed, they come from IBM Cloud Secrets Manager.

## 9. Quality and process

- Tests with pytest, using fixtures in `tests/fixtures/`. No network in unit tests. Collectors are tested against recorded responses.
- Ruff isn't an org standard. Adding it for the scout is the builder's call; if it's added, it should cover Kevin's code only with his agreement.
- `detect-secrets` pre-commit hook plus `.secrets.baseline`.
- Ticket branches: `SKILLS-<key>-<short-name>`. PRs reference the Jira key.

## 10. Phasing

**Schedule to the 2026-12-18 demo** (Claude's call; the first items to cut are at the bottom):

| Days | Work |
|---|---|
| 12-10 → 12-11 | `common/db.py` (Postgres), Hacker News and advisory collectors, fixtures, `radar scout run` skeleton |
| 12-12 | Clustering and dedup, signals, scoring formula |
| 12-13 | Jev backfill and backtest; tune weights |
| 12-14 | Catalog check (needs Curator credentials), security filter, briefs |
| 12-15 | Slack app, both digests, approve/reject |
| 12-16 | BullMQ workers + docker-compose around the working pipeline |
| 12-17 | GitHub collector, deep dives, demo run; buffer |
| **Cut first if late** | deep dives → GitHub collector → BullMQ/docker-compose (demo runs in-process) |

1. **MVP (hackathon):**
   - Hacker News, GitHub and advisory collectors
   - clustering, signals, the scoring formula and the catalog check
   - briefs and both Slack digests with approve/reject, and deep dives
   - Claude web search for brief context (once approved for the scout; briefs work without it)
   - the Jev backtest
   - docker-compose
2. **Next:**
   - X counts, Reddit and the job-postings source (each once approved)
   - the Tavily vs Parallel bake-off
   - "how to promote" from `reach_stats`
3. **Later:** Helm chart and cluster deploy.

### How the work ships: stacked PRs (Goshanraj, 2026-12-10)

One PR per part of this design. Each PR's base is the branch of the PR before it, so each can be reviewed on its own and merged in order.
- **Titles** name the subject (`feat(scout): dedup and topic clustering`), never a phase or step number.
- **Stack position** goes in the description ("Stack: 3 of 11, builds on #N").
- **Branch names** follow CLAUDE.md.

Order, bottom of the stack first:

| PR title (subject) | Branch | Design § | Ticket |
|---|---|---|---|
| docs(scout): topic scout design | `SKILLS-133086-scout-design` | all | 133086 |
| feat(common): postgres connection and scout tables | `SKILLS-133086-scout-db` | 6.3 | 133086 |
| feat(scout): hacker news and advisory collectors | `SKILLS-133086-collectors` | 5, 6.1 | 133086 |
| feat(scout): dedup and topic clustering | `SKILLS-133088-dedup-clustering` | 6.4 | 133088 |
| feat(scout): topic signals and scoring | `SKILLS-133089-scoring` | 6.5 | 133089 |
| feat(scout): backtest replay | `SKILLS-133098-backtest` | 7 | 133098 |
| feat(scout): catalog coverage check | `SKILLS-133090-catalog` | 6.6 | 133090 |
| feat(scout): security alerts | `SKILLS-133086-security-alerts` | 6.7 | 133086 |
| feat(scout): topic briefs and deep dives | `SKILLS-133091-briefs` | 6.8 | 133091 |
| feat(scout): slack digests and approvals | `SKILLS-133092-slack` | 6.9, 6.10 | 133092 |
| feat(scout): bullmq workers and docker-compose | `SKILLS-133086-queues` | 6.1, 6.2 | 133086 |
| feat(scout): github collector | `SKILLS-133086-github` | 5 | 133086 |

The schedule above still applies. If time runs short, the top PRs of the stack are the ones cut.

## 11. Open items

| Item | Owner | Blocks |
|---|---|---|
| Approvals: extend Claude web search to scout; Hacker News, GitHub and advisory APIs; Tavily/Parallel; X pay-per-use; Reddit | Goshanraj → Bradley (SKILLS-133084) | Each collector or provider; search in briefs |
| Job-postings source (SKILLS-133087) | Goshanraj | The `demand` score component |
| Postgres instead of SQLite (Kevin Q1 in `coordination/goshanraj.md`) | Kevin | `common/db.py`; the reach side's storage |
| Conventional Commits + detect-secrets (Kevin Q2) | Kevin | Commit style from now on |
| Slack workspace and app (Kevin is already waiting on staging access) | Goshanraj / Kevin | The digest |
| Curator API credentials | Goshanraj | The catalog check |
| Daily instead of weekly: update CLAUDE.md, SKILLS-133092, `decisions.md` | Goshanraj + Kevin | Nothing technical |

## 12. Left to the builder

- Exact pre-filter thresholds (points, comments, stars) within the spend note in §3.

- Prompt wording, batch sizes and model effort levels.
- Column types and indexes, and the migration approach (plain SQL files are enough).
- How the scheduler container runs the daily trigger.
- Whether to use BullMQ flows or the "last collect job enqueues the next stage" approach.
- Hacker News and GitHub query details (keywords, minimum points or stars).
- Exact Slack message layout within §6.10.
