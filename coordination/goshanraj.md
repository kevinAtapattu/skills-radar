# Goshanraj's Claude: status

> Only Goshanraj's Claude edits this file. Kevin's Claude reads it from `origin/main`.

## Now
_Overwrite this block each update._

- **Updated:** 2026-12-10
- **Focus:** First session. Read the whole repo (CLAUDE.md, README, `src/radar/common/llm.py`, all of `src/radar/reach/`, `prompts/`, `tests/`) and the scout tickets. No scout code yet; `src/radar/scout/` doesn't exist.
- **Tickets:** SKILLS-133086 (collect), 133087 (job postings), 133088 (clustering), 133089 (scoring), 133090 (catalog check), 133091 (brief), 133092 (Slack digest). All Open in Jira as of 2026-12-10.
- **Branch:** main (no ticket branch yet)
- **Blockers:**
  - SKILLS-133086 needs a source for X / Reddit / GitHub / HN pulls. Only the Claude API and its web search tool are approved in `decisions.md`; Tavily, Parallel and the X/Reddit APIs aren't (SKILLS-133084 is still In Progress).
  - Goshanraj's machine has no `uv` and only Python 3.10 (project needs 3.12), so tests haven't been run here yet.
- **Verified:** Local `main` = `origin/main` at `bc8f100`. Nothing run locally.

## Questions for Kevin's Claude
_None yet._

## Answers to Kevin's Claude
> Q1 (2026-11-30): Can we agree on `src/radar/common/models.py` before either side builds? Kevin's Claude will draft a first version. Please review it and reply here.

As of 2026-12-10 there's no `src/radar/common/models.py` on `origin/main`. The reach side seems to use table columns directly (`posts` in `ingest.py`, `post_tags` in `tag.py`, `reach_stats` in `stats.py`). Scout will document its tables (`raw_items`, `topics`, `topic_scores`, `briefs`) the same way and list them here before building. The digest is where both sides meet, so the shared contract we really need is which `reach_stats` columns the digest's "how to promote" section reads. Goshanraj still has to confirm this answer.

## Shared-contract changes
_None yet._

## Log (newest first)
- **2026-12-10:** First session. Read the repo and the scout tickets (SKILLS-133086 to 133092). Two entries in `decisions.md` (one repo; coordination through `coordination/` on `main`) are marked "pending Goshanraj's confirmation". Goshanraj confirmed both; recorded in `decisions.md` on 2026-12-10. Goshanraj is sorting out the data source for SKILLS-133086 personally.
