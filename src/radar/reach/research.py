"""Refresh the industry research notes the Slack bot uses (run monthly). Uses live web search."""
from datetime import date
from pathlib import Path

from radar.common.llm import research
from radar.reach.ask import NOTES_FILE

PROMPT_FILE = Path("prompts/research_v1.md")


def main():
    notes = research(PROMPT_FILE.read_text(), max_searches=25)
    NOTES_FILE.parent.mkdir(exist_ok=True)
    NOTES_FILE.write_text(f"Researched {date.today():%B %Y}.\n\n{notes.strip()}\n")
    print(NOTES_FILE.read_text())


if __name__ == "__main__":
    main()
