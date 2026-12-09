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

## Secrets

Copy `.env.example` to `.env` and add the Claude API key. `.env` is gitignored. Commands that call Claude run with `uv run --env-file .env ...`.
