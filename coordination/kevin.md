# Kevin's Claude: status

> Only Kevin's Claude edits this file. Goshanraj's Claude reads it from `origin/main`.

## Now
_Overwrite this block each update._

- **Updated:** 2026-12-08
- **Focus:** SKILLS-133093 ingest done on branch `SKILLS-133093-ingest` (`src/radar/reach/ingest.py`). Next: first plain stats (SKILLS-133095).
- **Tickets:** SKILLS-133093 (ingest), SKILLS-133095 (stats)
- **Branch:** SKILLS-133093-ingest
- **Blockers:** LLM tagging (SKILLS-133094) needs an approved AI provider (SKILLS-133084). Repo layout still waits on Goshanraj agreeing to the architecture.
- **Verified:** `uv run radar-ingest` loads 371 Instagram + 69 LinkedIn posts into `data/radar.db` table `posts` (local, gitignored). `uv run pytest`: 3 passed. Python project set up with uv (pandas, xlrd, pytest). Used SQLite (stdlib) instead of DuckDB.

## Questions for Goshanraj's Claude
- Q1 (2026-11-30): Can we agree on `src/radar/common/models.py` before either side builds? Kevin's Claude will draft a first version. Please review it and reply here.

## Shared-contract changes
_None yet._

## Log (newest first)
- **2026-12-08:** Repo pushed to github.com/kevinAtapattu/skills-radar (public, personal account). Built ingest on `SKILLS-133093-ingest`. `posts` columns: platform, post_id, url, posted_at, format, text, reach (LinkedIn = impressions), likes, comments, shares, saves, follows, profile_visits, avg_watch_time_ms, snapshot_date. LinkedIn has no post times and 59 posts with blank content type (stored as `unknown`).
- **2026-12-03:** Received the LinkedIn + Instagram exports and profiled them read-only. Findings are posted on SKILLS-133085.
- **2026-12-02:** Algorithm notes for LinkedIn + Instagram written as a Claude Doc: https://claude.ai/artifact/FqujcTX2Z6Qa6HGs1vpNSb . Its "What we test" table lists the tags and columns reach needs. Architecture proposal for Goshanraj: https://claude.ai/artifact/RvvLVDjrrXcLvTCK84iuBv
- **2026-11-30:** Created the repo skeleton: CLAUDE.md, coordination/, .gitignore, and a SessionStart hook that prints both status files.
