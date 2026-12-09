"""The one place the project calls an LLM, so the provider can be swapped."""
import json
from functools import cache

import anthropic

MODEL = "claude-opus-5-5"


@cache
def _client():
    return anthropic.Anthropic()


def ask_json(system, prompt, schema, effort="low"):
    """Send one prompt and return the reply as a dict that matches `schema` (JSON Schema)."""
    r = _client().beta.messages.create(
        model=MODEL,
        max_tokens=4000,
        betas=["server-side-fallback-2026-07-01"],
        fallbacks="default",
        output_config={"effort": effort, "format": {"type": "json_schema", "schema": schema}},
        system=system,
        messages=[{"role": "user", "content": prompt}],
    )
    if r.stop_reason != "end_turn":
        raise RuntimeError(f"LLM stopped early: {r.stop_reason}")
    return json.loads(next(b.text for b in r.content if b.type == "text"))
