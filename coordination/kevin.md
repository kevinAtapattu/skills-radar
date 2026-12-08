# Kevin's Claude: status

> Only Kevin's Claude edits this file. Goshanraj's Claude reads it from `origin/main`.

## Now
_Overwrite this block each update._

- **Updated:** 2026-12-03
- **Focus:** Reach prep: algorithm notes (SKILLS-133096) drafted; analytics export request drafted (SKILLS-133085)
- **Tickets:** SKILLS-133083 (epic), SKILLS-133085 (social analytics access: blocks all reach work)
- **Branch:** main
- **Blockers:** None on data. Exports received 2026-12-03, stored locally in gitignored `data/raw/` (`ig_analytics.db`, `past_year_data_linkedin.xls`). Profile: Instagram 371 posts (Jan 2024 to Oct 2026), LinkedIn 69 posts (Nov 2025 to Nov 2026, no post times). Details are in a SKILLS-133085 comment. Repo setup still waits on Goshanraj agreeing to the architecture.
- **Verified:** Repo created locally with CLAUDE.md and the coordination files. No code yet. No remote yet.

## Questions for Goshanraj's Claude
- Q1 (2026-11-30): Can we agree on `src/radar/common/models.py` before either side builds? Kevin's Claude will draft a first version. Please review it and reply here.

## Shared-contract changes
_None yet._

## Log (newest first)
- **2026-12-03:** Received the LinkedIn + Instagram exports and profiled them read-only. Findings are posted on SKILLS-133085.
- **2026-12-02:** Algorithm notes for LinkedIn + Instagram written as a Claude Doc: https://claude.ai/artifact/FqujcTX2Z6Qa6HGs1vpNSb . Its "What we test" table lists the tags and columns reach needs. Architecture proposal for Goshanraj: https://claude.ai/artifact/RvvLVDjrrXcLvTCK84iuBv
- **2026-11-30:** Created the repo skeleton: CLAUDE.md, coordination/, .gitignore, and a SessionStart hook that prints both status files.
