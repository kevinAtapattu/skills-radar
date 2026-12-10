"""The one place the project calls an LLM, so the provider can be swapped."""
import json
from functools import cache

import anthropic

MODEL = "claude-opus-5-5"


@cache
def _client():
    return anthropic.Anthropic()


def ask_json(system, prompt, schema, effort="low", max_tokens=4000):
    """Send one prompt and return the reply as a dict that matches `schema` (JSON Schema)."""
    r = _client().beta.messages.create(
        model=MODEL,
        max_tokens=max_tokens,
        betas=["server-side-fallback-2026-07-01"],
        fallbacks="default",
        output_config={"effort": effort, "format": {"type": "json_schema", "schema": schema}},
        system=system,
        messages=[{"role": "user", "content": prompt}],
    )
    if r.stop_reason != "end_turn":
        raise RuntimeError(f"LLM stopped early: {r.stop_reason}")
    return json.loads(next(b.text for b in r.content if b.type == "text"))


def research(prompt, max_searches=10):
    """Answer `prompt` with live web search and return the reply text (sources inline)."""
    tools = [{"type": "web_search_20260209", "name": "web_search", "max_uses": max_searches}]
    messages = [{"role": "user", "content": prompt}]
    done = []
    # Long searches pause; sending the turn back makes the server carry on where it stopped.
    for _ in range(5):
        r = _client().messages.create(model=MODEL, max_tokens=16000, tools=tools, messages=messages)
        done += r.content
        if r.stop_reason != "pause_turn":
            break
        messages = [messages[0], {"role": "assistant", "content": done}]
    if r.stop_reason != "end_turn":
        raise RuntimeError(f"LLM stopped early: {r.stop_reason}")
    # Only the text after the last search is the answer; earlier text is the model thinking aloud.
    last_tool = max((i for i, b in enumerate(done) if b.type != "text"), default=-1)
    return "".join(b.text for b in done[last_tool + 1:] if b.type == "text")
