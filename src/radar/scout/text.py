"""Plain text from collected HTML (HN story text is stored as raw HTML)."""
import html
import re

# The tags HN uses in story text (and a few common ones). Only these are stripped, so text
# like "Vec<T>" or "x < y" in a plain-text title survives. A tag cut off by the excerpt
# ("<a href=\"ht") is stripped too.
_TAG = re.compile(r"</?(p|a|i|b|em|strong|pre|code|br|div|span|ul|ol|li)\b[^>]*(>|$)", re.I)


def plain(s: str | None, limit: int | None = None) -> str:
    """`s` without HTML tags or entities, whitespace collapsed, cut to `limit` characters."""
    text = html.unescape(_TAG.sub(" ", s or ""))
    text = " ".join(text.split())
    return text[:limit] if limit else text


def slack_escape(s: str) -> str:
    """Escape the three characters Slack mrkdwn treats as control characters."""
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
