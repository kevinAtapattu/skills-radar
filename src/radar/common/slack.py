"""Shared Slack helpers: client setup, posting, and Block Kit text sections.

Shared by both agents (spec docs/superpowers/specs/2026-12-10-scout-design.md §6.10). Each
agent runs its own Slack app and listener; nothing here registers handlers. Every message is
posted with link and media unfurling off, and never with `parse="full"` or `link_names`, so
text from collected items can't expand into previews or ping people.
"""
import os

from slack_sdk import WebClient

from radar.common.config import require_env

SECTION_LIMIT = 3000  # Block Kit: a section's text is at most 3,000 characters
MAX_BLOCKS = 50       # Block Kit: at most 50 blocks per message
TOKEN_ENV = "SLACK_BOT_TOKEN"


def web_client(token: str | None = None) -> WebClient:
    """A WebClient for `token`, default env SLACK_BOT_TOKEN (exits naming it when unset)."""
    return WebClient(token=token or require_env(TOKEN_ENV)[TOKEN_ENV])


def slack_configured() -> bool:
    """Whether a bot token is set in the environment."""
    return bool(os.environ.get(TOKEN_ENV))


def post(client, channel: str, text: str, blocks: list | None = None,
         thread_ts: str | None = None) -> str:
    """Post a message (threaded under `thread_ts` when given) and return its `ts`.

    `text` is the notification fallback when `blocks` are given. Raises the client's error
    (slack_sdk.errors.SlackApiError) when Slack refuses the message.
    """
    kwargs = {"channel": channel, "text": text, "unfurl_links": False, "unfurl_media": False}
    if blocks is not None:
        kwargs["blocks"] = blocks
    if thread_ts is not None:
        kwargs["thread_ts"] = thread_ts
    return client.chat_postMessage(**kwargs)["ts"]


def update(client, channel: str, ts: str, text: str, blocks: list | None = None) -> None:
    """Replace the text (and blocks) of message `ts`."""
    kwargs = {"channel": channel, "ts": ts, "text": text}
    if blocks is not None:
        kwargs["blocks"] = blocks
    client.chat_update(**kwargs)


def section(text: str, block_id: str | None = None) -> dict:
    """One mrkdwn section block. `text` must already fit in SECTION_LIMIT."""
    block = {"type": "section", "text": {"type": "mrkdwn", "text": text}}
    if block_id is not None:
        block["block_id"] = block_id
    return block


def _pack(parts: list[str], sep: str, limit: int) -> list[str]:
    """Join `parts` with `sep` greedily into chunks of at most `limit` characters.

    A part longer than `limit` is returned as its own chunk, for the caller to split further.
    """
    chunks: list[str] = []
    for part in parts:
        if chunks and len(chunks[-1]) + len(sep) + len(part) <= limit:
            chunks[-1] += sep + part
        else:
            chunks.append(part)
    return chunks


def split_text(text: str, limit: int = SECTION_LIMIT) -> list[str]:
    """`text` cut into pieces of at most `limit` characters.

    Pieces break at paragraph breaks (blank lines) where possible, else at line breaks, and
    only a single line longer than `limit` is cut mid-line. Empty pieces are dropped.
    """
    out: list[str] = []
    for para in _pack([p for p in text.split("\n\n") if p.strip()], "\n\n", limit):
        if len(para) <= limit:
            out.append(para)
            continue
        for chunk in _pack([ln for ln in para.split("\n") if ln.strip()], "\n", limit):
            out += [chunk[i:i + limit] for i in range(0, len(chunk), limit)]
    return out


def sections(text: str, limit: int = SECTION_LIMIT) -> list[dict]:
    """mrkdwn `text` as section blocks, each within Slack's 3,000-character limit."""
    return [section(t) for t in split_text(text, limit)]


def post_long(client, channel: str, text: str, thread_ts: str | None = None,
              fallback: str | None = None) -> list[str]:
    """Post long mrkdwn `text` as split sections, MAX_BLOCKS per message; return each `ts`.

    Every message goes under `thread_ts` (or is top-level when None). `fallback` is the
    notification text (default: the first section, which is at most 3,000 characters).
    """
    blocks = sections(text)
    if not blocks:
        return []
    fallback = fallback or blocks[0]["text"]["text"]
    return [post(client, channel, fallback, blocks=blocks[i:i + MAX_BLOCKS], thread_ts=thread_ts)
            for i in range(0, len(blocks), MAX_BLOCKS)]
