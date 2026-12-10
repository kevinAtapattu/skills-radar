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
| Hacker News (Algolia HN Search API, `search_by_date` with `created_at_i` filters) | Stories and Show HN posts: title, URL, points, comment count, created time | Yes | Free; needs recording as approved |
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
  - Unique on (`source`, `external_id`) and on normalized `url`.
  - **No author usernames are stored.**
- `topics`: `topic_id`, `name`, `canonical_name`, `aliases[]`, `kind` (`course` or `security`), `description`, `first_seen`.
- `item_topics`: `item_id`, `topic_id`.
- `topic_signals`: `topic_id`, `date`, `source`, `mentions`, `engagement`.
- `topic_scores`: `run_id`, `topic_id`, `growth`, `newness`, `demand`, `catalog_gap`, `coverage` (`covered`, `partial` or `none`, plus matching catalog items), `score`, `breakdown` (JSON).
- `briefs`: `brief_id`, `topic_id`, `run_id`, `kind` (`brief` or `deep_dive`), `body`, `prompt` (prompt file stem, as `reach/tag.py` does), `created_at`.
- `sends`: `topic_id` (or `advisory_id`), `brief_id`, `channel`, `slack_ts`, `score_at_send`, `mentions_at_send`, `sent_at`, `status` (`pending`, `approved` or `rejected`), `decided_at`. The deciding user is stored as a Slack user ID only.

**Backtest rule:** every query reads only rows with `created_at <= as_of`. A backtest writes to its own schema or database, so it never touches live data.

### 6.4 Clustering and dedup (SKILLS-133088)

Dedup works at three levels:
1. **Items.** The same post from the same source is stored once (unique keys above). The same URL from two sources is one item that counts toward both sources' signals.
2. **Topic names.**
   - New candidate names are normalized: lowercase, strip versions and punctuation, and map through the 518-entry canonical skill map in `skill-deduplication/changes_corrected.json`, copied into `config/skill_aliases.json`.
   - Then a fuzzy match (Levenshtein similarity ≥ 0.85, as in `skill-deduplication/course-browser.html`) picks the 20 closest known topics.
3. **Topic meaning.** Claude gets a batch of new items (title + excerpt, about 100 per call) and, for each, the shortlisted known topics. It must either reuse an existing `topic_id`, create a new topic (name, one-line description, `kind`), or mark the item "not tech" so it's dropped. It returns JSON via `ask_json`; the prompt lives at `prompts/cluster_v1.md`. "Jev decision model" and "TypeSafe Jev" end up as one topic, with the second name added to `aliases`.

If the topic list grows past about 500 and the fuzzy shortlist misses meaning-level matches, add a small local embedding model to build the shortlist. It runs on our own machine, so it needs no new service approval. It isn't needed for the first version.

### 6.5 Scoring (SKILLS-133089)

Plain arithmetic. Weights and windows go in `config/scoring.yaml`. Each component is scaled to 0–1 with **fixed caps** (Claude's call), not relative to that day's candidates, so scores mean the same thing on every day. Each component is stored in `breakdown`.

- **growth:** mentions in the last 3 days vs a 14-day baseline before that, per source, as a smoothed ratio `(recent + 1) / (baseline_scaled + 1)`. It's scaled as `min(log2(ratio) / 3, 1)`, so 8× or more growth = 1.0 and no growth = 0. Averaged over the sources that saw the topic, with a bonus when 2 or more independent sources agree.
  - **Mentions** = items plus comments. Hacker News comments count on their own timestamps (Algolia indexes them with `created_at_i`).
  - **Engagement** (points, stars) is only a tie-breaker in live runs, and isn't used in backtests. Algolia and GitHub return today's final numbers, which would leak the future (Claude's call).
- **newness:** `exp(-days_since_first_seen / 14)`. A topic first seen today scores 1.0.
- **demand:** employer-demand count from the job-postings source, scaled. If there's no job source yet, it's left out and the remaining weights are rescaled. The breakdown shows "no data".
- **catalog_gap:** `none` = 1.0, `partial` = 0.5, `covered` = 0.0 (§6.6).
- **score:** weighted sum. Starting weights: growth 0.45, newness 0.2, demand 0.15, catalog_gap 0.2. The Jev backtest is what tunes them.
- **Minimum evidence:** a topic needs at least 3 items in the last 3 days to be scored. This keeps one-off posts out.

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

- **Keep an advisory if** its ecosystem is `pip` or `npm`, its severity is high or critical, it was published or updated since the last run, and it has a fixed version. Advisories mentioned in collected Hacker News or GitHub items are ranked first.
- **No LLM is involved.** The alert is a template: package, affected versions, fixed version, severity, a one-line summary from the advisory, and links (GHSA/CVE).
- **Dedup is by advisory ID.** An advisory is sent again only if its severity rises or a fix appears where there was none.
- **Sent once a day** to the security channel. Engineers don't approve anything; the alerts are information only.

**Security topics from clustering** (Claude's call). Clustering sets `kind = security` only for a specific incident someone may need to act on: a named vulnerability, breach or compromised package. Broad security subjects like post-quantum cryptography are `course` topics.
- If a `security` topic matches an advisory (same package or CVE/GHSA), that advisory is ranked first.
- If it doesn't, it's listed under "in the news" in the security digest, with its links.
- Security topics are never scored or sent as course briefs.

### 6.8 Briefs (SKILLS-133091)

Briefs are written for the top topics that pass the resend rule (§6.9), at most 5 per day (`config/scoring.yaml`). Claude writes each one from the topic's stored items, plus web-search context in live runs only. Prompt: `prompts/brief_v1.md`. Each brief has:
- **why it's rising:** 2–3 bullets that each link a source item
- **who would learn it:** target learners and the jobs they hold
- **suggested lab outline:** 4–6 steps
- **score breakdown:** filled in from `topic_scores` by code, not by the LLM
- **catalog coverage:** filled in by code
- **how to promote:** later, from Kevin's `reach_stats` for the topic's tag. This depends on how the reach side maps scout topics to its tag `topic` values, and is left out until that's agreed.

**Approval → deep dive.** When a data scientist clicks Approve, a `briefs.write-queue` job runs `research()` from `common/llm.py`. Prompt: `prompts/deep_dive_v1.md`. It covers more sources, current state, existing courses elsewhere, prerequisites and a fuller lab plan. The result is posted as a threaded reply under the brief. Reject records the decision and does nothing else.

### 6.9 Resend rule

A course topic is briefed only if:
- it has never been sent, or
- its 3-day mention count is at least 2× what it was when last sent (`mentions_at_send`, stored in `sends`), and it wasn't sent in the last 3 days.

The rule uses mentions, not the 0–1 score (Claude's call). "Grows a lot" means the chatter doubled, and a capped score can't double from 0.6.

This holds whether the last brief was approved, rejected or ignored. A re-sent brief says "sent before on DATE (approved/rejected); mentions since went from A to B".

### 6.10 Slack (SKILLS-133092)

- **Bolt for Python in Socket Mode.** Socket Mode needs no public URL, so it works with docker-compose on one machine.
- **The scout gets its own Slack app** (Claude's call). In Socket Mode, Slack spreads one app's events across every open connection, so if the scout and reach shared an app, each process would receive the other's button clicks. `common/slack.py` holds shared helpers only (client setup, message formatting). Each agent runs its own app and listener. The Approve/Reject handlers run in the `scout-worker` container.
- **Two channels,** set in `config/sources.yaml`: one for course topics (data scientists) and one for security (engineers).
- **The course digest is sent once a day:** one parent message ("N rising topics today"), then one threaded message per brief with **Approve** / **Reject** buttons. If nothing passes, nothing is posted.
- **The security digest is sent once a day:** one message listing the day's alerts, or nothing.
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

- **Command:** `radar scout backtest --from 2026-09-08 --to 2026-09-22`. It runs `pipeline.run(as_of=d)` for each day `d`, in a separate database or schema.
- **No future data:**
  - Collectors pass `before = as_of` to every source.
  - Web search is skipped unless the provider can filter by date.
  - X counts are used only if past counts are available.
  - Briefs aren't judged in the backtest, only the ranking.
- **The model's own knowledge isn't a leak:** Claude Opus 5.5's training ends June 2026, before Jev.
- **Backfill first** (Claude's call). The 14-day baseline and `first_seen` need history, or every topic looks new on day one. Before the first day of a backtest or the first live run, collect the previous 28 days into `raw_items`, then cluster and count them without scoring. For the Jev window that means from 2026-08-11. For the live post-quantum check, it means the 28 days before the build day.
- **Pass:**
  - Jev ranks in the top 5 course topics on at least one day from 2026-09-15 to 2026-09-19.
  - A live run on the build day has post-quantum cryptography in the top 10.
- **Report:** the daily top 10 with score breakdowns, saved under `backtest/` (raw data stays in `data/`).
- **Search provider bake-off:** once Tavily and Parallel are approved, rerun the backtest with each as the search provider and keep the one that ranks Jev earliest with the least noise.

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
