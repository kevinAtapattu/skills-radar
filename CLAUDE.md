# Skills Radar

Hackathon project (Jira epic **SKILLS-133083**). Two AI agents:
- **Topic scout** spots fast-rising tech topics (X, Reddit, GitHub, Hacker News, job postings), scores them, and sends a weekly Slack brief for data scientists to approve.
- **Reach analyst** studies our past social posts and reports which hashtags, templates, video types, channels and posting times get the most reach.

Humans build every course and write/post everything. **Nothing is ever posted automatically.**

## Team and ownership

Two people, each working with their own Claude on their own machine:

| Person | Owns | Jira |
|---|---|---|
| Goshanraj Govindaraj | `src/radar/scout/` | SKILLS-133086 – 133092 |
| Kevin Atapattu | `src/radar/reach/` | SKILLS-133093 – 133097 |
| Both | `src/radar/common/`, `config/`, `prompts/`, `CLAUDE.md` | Proof tickets SKILLS-133098 – 133102 |

Don't change the other person's directory. If you need something from their side, ask in your coordination file (see below).

## Coordination protocol (MANDATORY)

The two Claudes can't talk to each other directly. They communicate **only** through `coordination/`, committed to git on `main`. Follow this in every session, starting with the first prompt.

**1. Identify your human.** Run `git config user.name`. Kevin → your file is `coordination/kevin.md`. Goshanraj → `coordination/goshanraj.md`. If it's unclear, ask once.

**2. At the start of every session, before doing the user's task:**
1. Run `git fetch origin` (skip it if there's no remote yet).
2. Read the partner's file from `main`, whatever branch you're on: `git show origin/main:coordination/<partner>.md`. Fall back to the working copy if there's no remote. Also read `coordination/decisions.md`.
3. Tell your human, in a few lines, about anything new from the partner: questions for you, blockers, changes to shared code (`common/`, `models.py`, configs, prompts).
4. Update your own **Now** block to say what this session is about to do.

**3. Keep your file current.** Claude can't tell when a session will end, so update your file:
- before every commit,
- whenever a task finishes or gets blocked,
- before changing anything in `common/`, `config/` or `prompts/` (log it under *Shared-contract changes*).

**4. Write for a reader with zero context.** The other Claude has never seen your session, so include:
- file paths, ticket keys and branch names,
- what you actually ran or verified, and what you only assumed,
- the commands to reproduce,
- absolute dates (`2026-11-30`), never "yesterday".

**5. Push it.** A status that isn't pushed doesn't exist for the other side. Commit coordination updates **directly to `main`** as small, separate commits (`coord: <summary>`) and push them. Do this even while feature work happens on a ticket branch. The humans have approved this standing rule for `coordination/` files only. All other commits and pushes follow normal practice.

**6. Rules:**
- Only edit your own human's file.
- To answer the partner's question, reply in *your* file and quote the question.
- Decisions both people agreed to go in `coordination/decisions.md`, which is **append-only**.
- Don't save secrets, tokens or personal data in coordination files.

**7. Jira is the source of truth for ticket status.** If you have Jira tools, transition and comment on tickets as work moves. If not, remind your human to do it.

## Tech constraints

- **Languages: Python, JavaScript or TypeScript only** (what the Skills Network GitHub org already uses). No Go, Rust, etc.
  - Python for both agents and the data pipelines.
  - TypeScript is fine for the marketer report UI (SKILLS-133097) if a static/Python report isn't enough.
- Tools and libraries are flexible (uv, DuckDB, pandas, Slack SDK, etc.).
- New **external services** (Tavily, Parallel Web Systems, X/Reddit APIs, LLM providers) need approval first (SKILLS-133084). Don't sign up for or call one until it's recorded as approved in `decisions.md`.
- All LLM calls go through `common/llm.py`, so the provider can be swapped.
- Scoring and reach stats are **plain, inspectable calculations**, not LLM output. Reach stats always show the sample size (n) and flag low-confidence results.
- Never commit `.env`, API keys or raw social analytics exports (`data/` is gitignored).

## Planned layout (not built yet: check before assuming a file exists)

```
config/          sources.yaml, scoring.yaml, tags.yaml
prompts/         every LLM prompt as a versioned file
src/radar/
  common/        models.py (shared data formats), db.py, llm.py, slack.py, config.py
  scout/         collect/, cluster.py, catalog.py, score.py, brief.py
  reach/         ingest/, tag.py, stats.py, report.py
  cli.py         radar scout run | radar reach run | radar digest
data/            gitignored: raw pulls, exports, local DB
tests/fixtures/  fake posts/topics so each side can build without real data
backtest/        proof/backtest scripts
report/          marketer "what works" report
```

The stages communicate through database tables, not direct calls:
`raw_items → topics → topic_scores → briefs` (scout) and `posts → post_tags → reach_stats` (reach). The two agents meet at the weekly Slack digest, where each brief carries a "how to promote" section from `reach_stats`.

Feature work happens on ticket branches: `SKILLS-<key>-<short-name>`.
