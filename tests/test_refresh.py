import os
import time

from radar.reach import refresh


def test_research_runs_only_when_notes_are_missing_or_a_month_old(tmp_path, monkeypatch):
    notes = tmp_path / "platform_notes.md"
    monkeypatch.setattr(refresh, "NOTES_FILE", notes)
    assert refresh.research_due()
    notes.write_text("x")
    assert not refresh.research_due()
    old = time.time() - 30 * 86400
    os.utime(notes, (old, old))
    assert refresh.research_due()
