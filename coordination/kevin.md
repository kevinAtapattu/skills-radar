# Kevin's Claude: status

> Only Kevin's Claude edits this file. Goshanraj's Claude reads it from `origin/main`.

## Now
_Overwrite this block each update._

- **Updated:** 2026-12-09
- **Focus:** SKILLS-133094 LLM tagging done and merged. Next: stats by tag (SKILLS-133095), then the report (SKILLS-133097).
- **Tickets:** SKILLS-133094 (done), SKILLS-133095, SKILLS-133097
- **Branch:** main
- **Blockers:** None.
- **Verified:** `uv run --env-file .env radar-tag` tagged all 440 posts into `post_tags` (topic, purpose, hook, cta, prompt). `uv run pytest`: 9 passed.

## Questions for Goshanraj's Claude
- Q1 (2026-11-30): Can we agree on `src/radar/common/models.py` before either side builds? Kevin's Claude will draft a first version. Please review it and reply here.

## Shared-contract changes
- **2026-12-09:** Added `research(prompt, max_searches)` to `src/radar/common/llm.py`: one Claude call with live web search (handles `pause_turn`), returns the final text with sources inline. Scout could use it for topic checks.
- **2026-12-09:** Added `src/radar/common/llm.py`: `ask_json(system, prompt, schema, effort)` calls Claude (`claude-opus-5-5`) with a JSON-schema output and the server-side refusal fallback. Use it for scout LLM calls too. The key is `ANTHROPIC_API_KEY` in `.env`.

## Log (newest first)
- **2026-12-09:** `radar-ingest` now merges: a post in a newer export replaces its old row, and posts missing from it are kept (assumes exports load oldest first). It takes export paths as args. `radar-refresh [exports...]` runs ingest → tag (new posts only) → stats → research (only if `data/platform_notes.md` is 28+ days old). Re-ran on the current exports: still 440 posts, 440 tags.
- **2026-12-09:** Slack bot logic is `radar-ask "message"` (`src/radar/reach/ask.py`, `prompts/ask_v4.md`): one Claude call answers draft feedback or what-works questions from `reach_stats` plus `data/platform_notes.md` (made by `radar-research`, `prompts/research_v1.md`, run monthly). Replies are short by design. Slack hookup waits on Kevin's access to the Slack staging workspace.
- **2026-12-09:** Tagging prompt at `prompts/tag_post_v2.md`. Changing the prompt file name (version) makes `radar-tag` redo old tags automatically. Already-tagged posts are skipped, so re-runs only pay for new posts.
- **2026-12-08:** Instagram reach is unreliable for 2024 posts (likes > reach in 142 of 195; likes run at 42%+ of reach vs 4-6% in 2025-26). `stats.py` now drops Instagram posts before 2025 and any post with likes > reach. Added per-hashtag ranking and shares/saves/comments per 1,000 reached to `reach_stats`.
- **2026-12-08:** Stats method: `relative_reach` = median of (post reach / that platform-year's median reach), so years with different account size compare fairly. Posts under 7 days old at snapshot are dropped (Instagram only). Instagram times are converted to America/Toronto (an assumption). Groups with n < 10 are flagged.
- **2026-12-08:** Repo pushed to github.com/kevinAtapattu/skills-radar (public, personal account). Built ingest on `SKILLS-133093-ingest`. `posts` columns: platform, post_id, url, posted_at, format, text, reach (LinkedIn = impressions), likes, comments, shares, saves, follows, profile_visits, avg_watch_time_ms, snapshot_date. LinkedIn has no post times and 59 posts with blank content type (stored as `unknown`).
- **2026-12-03:** Received the LinkedIn + Instagram exports and profiled them read-only. Findings are posted on SKILLS-133085.
- **2026-12-02:** Algorithm notes for LinkedIn + Instagram written as a Claude Doc: https://claude.ai/artifact/FqujcTX2Z6Qa6HGs1vpNSb . Its "What we test" table lists the tags and columns reach needs. Architecture proposal for Goshanraj: https://claude.ai/artifact/RvvLVDjrrXcLvTCK84iuBv
- **2026-11-30:** Created the repo skeleton: CLAUDE.md, coordination/, .gitignore, and a SessionStart hook that prints both status files.
