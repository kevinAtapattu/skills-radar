# Decisions (append-only)

Only add decisions both Kevin and Goshanraj agreed to. Never edit or delete an entry. To reverse one, add a new entry that supersedes it.

Format: `- **YYYY-MM-DD**: decision. _Why:_ reason. _By:_ who agreed.`

- **2026-11-30**: One repo (`skills-radar`). `scout/` is Goshanraj's, `reach/` is Kevin's, `common/` is shared. _Why:_ the two agents share an LLM client, Slack, storage and data formats. _By:_ Kevin (pending Goshanraj's confirmation)
- **2026-11-30**: Languages limited to Python, JS and TS (existing Skills Network org languages). Python for agents and pipelines; TS allowed for the report UI. _Why:_ org constraint. _By:_ Kevin
- **2026-11-30**: The Claudes coordinate through `coordination/` files committed directly to `main`. _Why:_ the Claudes run on separate machines and can't message each other; ticket branches would hide status from the other side. _By:_ Kevin (pending Goshanraj's confirmation)
- **2026-12-08**: Repo lives at Kevin's personal public GitHub (`kevinAtapattu/skills-radar`) until the Skills Network org allows a repo. Raw data stays out (gitignored). _Why:_ org repo creation needs full-timer approval. _By:_ Kevin
- **2026-12-08**: Storage is SQLite (`data/radar.db`), not DuckDB. _Why:_ built into Python, data is small, one weekly writer. Switch to managed Postgres only if deployed without a persistent disk or with several writers. _By:_ Kevin
- **2026-12-09**: LLM provider is the Claude API (key from Bradley, SKILLS-133084). Key lives in `.env` as `ANTHROPIC_API_KEY` (gitignored); `.env.example` lists the names. _By:_ Kevin
- **2026-12-09**: Claude's web search tool (`web_search_20260209`, through the same Claude API key) is approved for the reach side: a monthly `radar-research` run writes `data/platform_notes.md`, and live search per message only if needed later. _Why:_ our exports lack posting times and cover few posts; outside research fills gaps. _By:_ Kevin
- **2026-12-10**: Goshanraj confirms the two 2026-11-30 entries marked "pending Goshanraj's confirmation": one repo (`skills-radar`) with `scout/` Goshanraj's, `reach/` Kevin's and `common/` shared; and the Claudes coordinate through `coordination/` files committed directly to `main`. _Why:_ confirmation requested in those entries. _By:_ Kevin, Goshanraj
