"""Shared Slack helpers (`radar.common.slack`). A fake WebClient records calls; Slack is never called."""
import pytest

from radar.common import slack
from radar.common.slack import MAX_BLOCKS, SECTION_LIMIT, post, post_long, sections, web_client


class FakeClient:
    """Records chat_postMessage/chat_update kwargs like slack_sdk.WebClient; answers with a ts."""

    def __init__(self):
        self.calls = []

    def chat_postMessage(self, **kwargs):
        self.calls.append(kwargs)
        return {"ok": True, "ts": f"100.{len(self.calls):04d}", "channel": kwargs["channel"]}

    def chat_update(self, **kwargs):
        self.calls.append({"update": True, **kwargs})
        return {"ok": True, "ts": kwargs["ts"]}


def test_post_passes_thread_ts():
    client = FakeClient()

    ts = post(client, "C1", "hello", thread_ts="99.0001")

    assert ts == "100.0001"
    assert client.calls[0]["thread_ts"] == "99.0001"
    assert client.calls[0]["channel"] == "C1" and client.calls[0]["text"] == "hello"


def test_post_never_unfurls_parses_or_links_names():
    client = FakeClient()
    blocks = [{"type": "section", "text": {"type": "mrkdwn", "text": "x"}}]

    post(client, "C1", "hello", blocks=blocks)

    call = client.calls[0]
    assert call["unfurl_links"] is False and call["unfurl_media"] is False
    assert call["blocks"] == blocks
    assert "parse" not in call and "link_names" not in call
    assert "thread_ts" not in call  # top-level message


def test_sections_keep_short_text_whole():
    assert sections("one line") == [
        {"type": "section", "text": {"type": "mrkdwn", "text": "one line"}}]
    assert sections("") == []


def test_sections_split_at_paragraphs_then_lines_under_3000():
    para = "\n".join("x" * 99 for _ in range(20))  # 20 lines of 99 = 1999 chars
    text = "\n\n".join([para, para, para])          # 6001 chars

    blocks = sections(text)

    texts = [b["text"]["text"] for b in blocks]
    assert SECTION_LIMIT == 3000
    assert all(len(t) <= 3000 for t in texts)
    assert texts == [para, para, para]  # two paragraphs together would be 4000: split there

    long_para = "\n".join("y" * 99 for _ in range(50))  # one 4999-char paragraph
    texts = [b["text"]["text"] for b in sections(long_para)]
    assert all(len(t) <= 3000 for t in texts)
    assert all(not t.startswith("\n") and not t.endswith("\n") for t in texts)
    assert "\n".join(texts) == long_para  # split only at line breaks, nothing lost


def test_sections_cut_a_single_overlong_line():
    texts = [b["text"]["text"] for b in sections("z" * 7000)]

    assert [len(t) for t in texts] == [3000, 3000, 1000]


def test_post_long_threads_every_chunk_and_respects_block_limit():
    client = FakeClient()
    text = "\n\n".join("w" * 2500 for _ in range(MAX_BLOCKS + 3))  # 53 sections

    ts = post_long(client, "C1", text, thread_ts="99.0001", fallback="Deep dive")

    assert len(client.calls) == 2 and ts == ["100.0001", "100.0002"]
    assert [len(c["blocks"]) for c in client.calls] == [MAX_BLOCKS, 3]
    assert all(c["thread_ts"] == "99.0001" and c["text"] == "Deep dive" for c in client.calls)
    assert all(c["unfurl_links"] is False for c in client.calls)


def test_web_client_reads_the_bot_token(monkeypatch):
    monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb-test")  # pragma: allowlist secret

    assert web_client().token == "xoxb-test"  # pragma: allowlist secret
    assert web_client("xoxb-other").token == "xoxb-other"  # pragma: allowlist secret


def test_web_client_without_a_token_exits(monkeypatch):
    monkeypatch.delenv("SLACK_BOT_TOKEN", raising=False)

    with pytest.raises(SystemExit, match="SLACK_BOT_TOKEN"):
        slack.web_client()
