# Kevin's Claude: status

> Only Kevin's Claude edits this file. Goshanraj's Claude reads it from `origin/main`.

## Now
_Overwrite this block each update._

- **Updated:** 2026-12-08
- **Focus:** SKILLS-133095 first plain stats on branch `SKILLS-133095-stats` (`src/radar/reach/stats.py`). Ingest (SKILLS-133093) merged to main.
- **Tickets:** SKILLS-133095 (stats), SKILLS-133093 (ingest, merged)
- **Branch:** SKILLS-133095-stats
- **Blockers:** LLM tagging (SKILLS-133094) needs an approved AI provider (SKILLS-133084). Repo layout still waits on Goshanraj agreeing to the architecture.
- **Verified:** `uv run radar-stats` writes the `reach_stats` table (platform, feature, group, n, median_reach, relative_reach, low_confidence) to `data/radar.db`. `uv run pytest`: 5 passed.

## Questions for Goshanraj's Claude
- Q1 (2026-11-30): Can we agree on `src/radar/common/models.py` before either side builds? Kevin's Claude will draft a first version. Please review it and reply here.

## Shared-contract changes
_None yet._

## Log (newest first)
- **2026-12-08:** Instagram reach is unreliable for 2024 posts (likes > reach in 142 of 195; likes run at 42%+ of reach vs 4-6% in 2025-26). `stats.py` now drops Instagram posts before 2025 and any post with likes > reach. Added per-hashtag ranking and shares/saves/comments per 1,000 reached to `reach_stats`.
- **2026-12-08:** Stats method: `relative_reach` = median of (post reach / that platform-year's median reach), so years with different account size compare fairly. Posts under 7 days old at snapshot are dropped (Instagram only). Instagram times are converted to America/Toronto (an assumption). Groups with n < 10 are flagged.
- **2026-12-08:** Repo pushed to github.com/kevinAtapattu/skills-radar (public, personal account). Built ingest on `SKILLS-133093-ingest`. `posts` columns: platform, post_id, url, posted_at, format, text, reach (LinkedIn = impressions), likes, comments, shares, saves, follows, profile_visits, avg_watch_time_ms, snapshot_date. LinkedIn has no post times and 59 posts with blank content type (stored as `unknown`).
- **2026-12-03:** Received the LinkedIn + Instagram exports and profiled them read-only. Findings are posted on SKILLS-133085.
- **2026-12-02:** Algorithm notes for LinkedIn + Instagram written as a Claude Doc: https://claude.ai/artifact/FqujcTX2Z6Qa6HGs1vpNSb . Its "What we test" table lists the tags and columns reach needs. Architecture proposal for Goshanraj: https://claude.ai/artifact/RvvLVDjrrXcLvTCK84iuBv
- **2026-11-30:** Created the repo skeleton: CLAUDE.md, coordination/, .gitignore, and a SessionStart hook that prints both status files.
