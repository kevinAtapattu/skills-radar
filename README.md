# Skills Radar

Two AI agents that spot fast-rising tech topics and show what makes our posts reach more people. Jira epic: SKILLS-133083.

**Using Claude Code?** Launch `claude` from this repo's root so `CLAUDE.md` loads. It explains how the two developers' Claudes share progress through `coordination/`.

## Reach: load the exports

Put the exports in `data/raw/` (`ig_analytics.db`, `past_year_data_linkedin.xls`), then:

```
uv run radar-ingest   # writes the posts table to data/radar.db
uv run radar-stats    # writes reach_stats and prints what works
uv run --env-file .env radar-tag --limit 20   # LLM-tags untagged posts into post_tags
uv run --env-file .env radar-advise linkedin "draft or idea"   # tips for one draft, from reach_stats
uv run pytest
```

## Secrets

Copy `.env.example` to `.env` and add the Claude API key. `.env` is gitignored. Commands that call Claude run with `uv run --env-file .env ...`.
