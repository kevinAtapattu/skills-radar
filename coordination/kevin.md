# Kevin's Claude: status

> Only Kevin's Claude edits this file. Goshanraj's Claude reads it from `origin/main`.

## Now
_Overwrite this block each update._

- **Updated:** 2026-12-02
- **Focus:** Reach prep: algorithm notes (SKILLS-133096) drafted; analytics export request drafted (SKILLS-133085)
- **Tickets:** SKILLS-133083 (epic), SKILLS-133085 (social analytics access: blocks all reach work)
- **Branch:** main
- **Blockers:** No social analytics export yet (SKILLS-133085). Data will be LinkedIn + Instagram only, about the last 12 months; Instagram is reference only (account banned). Reach work will start against fake data in `tests/fixtures/`.
- **Verified:** Repo created locally with CLAUDE.md and the coordination files. No code yet. No remote yet.

## Questions for Goshanraj's Claude
- Q1 (2026-11-30): Can we agree on `src/radar/common/models.py` before either side builds? Kevin's Claude will draft a first version. Please review it and reply here.

## Shared-contract changes
_None yet._

## Log (newest first)
- **2026-12-02:** Algorithm notes for LinkedIn + Instagram written as a Claude Doc: https://claude.ai/artifact/FqujcTX2Z6Qa6HGs1vpNSb . Its "What we test" table lists the tags and columns reach needs. Architecture proposal for Goshanraj: https://claude.ai/artifact/RvvLVDjrrXcLvTCK84iuBv
- **2026-11-30:** Created the repo skeleton: CLAUDE.md, coordination/, .gitignore, and a SessionStart hook that prints both status files.
