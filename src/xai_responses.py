"""Minimal xAI Responses API transport shared by local Grok jobs."""

from __future__ import annotations

import json
import re
from typing import Any, Dict

from src.config import resolve_env_value


def response_text(data: Dict[str, Any]) -> str:
    """Extract assistant text from either the convenience or raw Responses shape."""
    value = data.get("output_text")
    if isinstance(value, str) and value.strip():
        return value
    parts = []
    for item in data.get("output") or []:
        if not isinstance(item, dict) or item.get("type") != "message":
            continue
        for part in item.get("content") or []:
            if isinstance(part, dict) and part.get("type") == "output_text":
                parts.append(str(part.get("text") or ""))
    return "".join(parts)


def json_response_payload(data: Dict[str, Any]) -> Dict[str, Any]:
    """Decode an xAI JSON-schema response, tolerating surrounding prose."""
    text_value = response_text(data).strip()
    try:
        value = json.loads(text_value)
    except json.JSONDecodeError:
        match = re.search(r"\{.*\}", text_value, re.DOTALL)
        if not match:
            raise ValueError("xAI response contains no JSON object") from None
        value = json.loads(match.group())
    if not isinstance(value, dict):
        raise ValueError("xAI response is not a JSON object")
    return value


async def call_xai_responses(
    prompt: str,
    *,
    config: Dict[str, Any],
    settings: Dict[str, Any],
    schema: Dict[str, Any],
    schema_name: str,
) -> Dict[str, Any]:
    """Call ``/responses`` with web search and strict structured output."""
    import aiohttp

    api_key = resolve_env_value(config, settings["api_key_name"])
    if not api_key:
        raise ValueError(f"environment variable {settings['api_key_name']} is required")
    url = f"{settings['base_url'].rstrip('/')}/responses"
    payload = {
        "model": settings["model"],
        "input": [{"role": "user", "content": prompt}],
        "tools": [{"type": "web_search"}],
        "text": {
            "format": {
                "type": "json_schema",
                "name": schema_name,
                "schema": schema,
                "strict": True,
            }
        },
    }
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    timeout = aiohttp.ClientTimeout(total=settings["request_timeout"])
    async with aiohttp.ClientSession(timeout=timeout, trust_env=True) as session:
        async with session.post(url, headers=headers, json=payload) as response:
            if response.status != 200:
                body = await response.text()
                raise RuntimeError(f"xAI API error {response.status}: {body[:500]}")
            return json_response_payload(await response.json())


__all__ = [
    "call_xai_responses",
    "json_response_payload",
    "response_text",
]
