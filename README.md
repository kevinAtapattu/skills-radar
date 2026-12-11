# Skills Radar

Two AI agents that spot fast-rising tech topics and show what makes our posts reach more people. Jira epic: SKILLS-133083.

**Using Claude Code?** Launch `claude` from this repo's root so `CLAUDE.md` loads. It explains how the two developers' Claudes share progress through `coordination/`.

## Reach: load the exports

Put the exports in `data/raw/` (`ig_analytics.db`, `past_year_data_linkedin.xls`), then:

```
uv run radar-ingest   # merges the exports (or any paths given) into the posts table in data/radar.db
uv run radar-stats    # writes reach_stats and prints what works
uv run --env-file .env radar-tag --limit 20   # LLM-tags untagged posts into post_tags
uv run --env-file .env radar-ask "message"   # what the Slack bot would reply, from reach_stats + research notes
uv run --env-file .env radar-research   # monthly: web-searches current LinkedIn/Instagram advice into data/platform_notes.md
uv run pytest
```

Monthly, with new exports (adds new posts, updates old ones, tags only new posts, redoes research only if it's a month old):

```
uv run --env-file .env radar-refresh path/to/new_export.xls path/to/ig_analytics.db
```

## Scout: run it

Settings come from `.env` (see `.env.example`): `AUTHOR_SALT`, `ANTHROPIC_API_KEY`, `SLACK_BOT_TOKEN` and `SLACK_APP_TOKEN` (without them no briefs or digests are sent), and optionally `GITHUB_TOKEN`, `CURATOR_*` or `CATALOG_CSV`, and `SCOUT_WEB_SEARCH`. In compose, `DATABASE_URL` and `REDIS_URL` are set to the `postgres` and `redis` services.

Posting also needs the two Slack channel IDs in `config/sources.yaml`: set `slack.course_channel` and `slack.security_channel` (they ship empty) before the first `docker compose up -d --build`. Without the bot token or either channel, a live run writes no briefs, posts no digests and logs one warning naming what is missing. `config/` is copied into the image, so rebuild (`docker compose up -d --build`) after any change to it.

For catalog coverage from a CSV export, put the file at `data/catalog.csv` (the default `CATALOG_CSV=data/catalog.csv`); compose mounts `./data` read-only at `/app/data`.

```
docker compose up -d --build                              # postgres, redis, scout-worker, scheduler
docker compose run --rm scout-worker radar-scout init-db  # once, and after new migrations
docker compose run --rm scout-worker radar-scout backfill --as-of <yesterday>  # once, before the first trigger
docker compose run --rm scout-worker radar-scout trigger  # start a live run now (the scheduler does it daily at 07:00 Toronto)
docker compose logs -f scout-worker                       # collect → cluster → signals → score → brief → digest
```

The backfill gives the scores their baseline: without it every topic's daily baseline (λ) is 0 (spec §6.5, §7). `<yesterday>` is a UTC date such as `2026-12-10`. It clusters about 30 days of Hacker News candidates with Claude, so it costs LLM calls once.

`radar-scout worker` consumes the queues; it needs `AUTHOR_SALT` and `ANTHROPIC_API_KEY`. `radar-scout slack` handles the digest buttons: once both Slack tokens are in `.env`, start it with `docker compose --profile slack up -d`. Without Docker, `uv run --env-file .env radar-scout run` runs a whole day in-process, no Redis needed.

If a run stops (failed job in the worker logs, `runs.finished_at` empty), fix the cause and run `radar-scout trigger --as-of <day>`; it starts a new run and never posts twice.

If you reset Postgres, also reset Redis: `docker compose exec redis redis-cli FLUSHALL`. Run ids restart at 1 after a reset, and Redis keeps finished jobs for 7 days under ids such as `collect-hn-1`, so the queues would ignore the new run's jobs (`enqueue` logs a warning naming the job id).

Sources: Hacker News stories, GitHub Advisory Database advisories, and new GitHub repositories with at least `github.min_stars` stars (`config/sources.yaml`). GitHub repos are collected in live runs only (`backfill` and backtests leave them out unless sources are given explicitly), since GitHub has no star history.

Backtest (replays past days in `bt_*` schemas, keyword clustering, no LLM): `docker compose up -d postgres`, then `uv run --env-file .env radar-scout backtest --all`.

## Secrets

Copy `.env.example` to `.env` and add the Claude API key. `.env` is gitignored. Commands that call Claude run with `uv run --env-file .env ...`.
