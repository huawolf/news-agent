"""Pre-LLM decision gate for duplicate and low-quality news filtering.

The gate uses OpenRouter's structured Decisions API so the decision model returns
one typed choice per candidate. Collection and report processing both call this
shared component before scoring.
"""
from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Sequence

from src.ai_failure_guard import AiProcessingPausedError, retry_ai_call
from src.config import get_decision_config
from src.llm import load_prompt

logger = logging.getLogger(__name__)

DECISION_KEEP = "keep"
DECISION_DUPLICATE = "duplicate"
DECISION_LOW_QUALITY = "low_quality"

PROMPT_CONTENT_MAX_CHARS = 1000


@dataclass(frozen=True)
class DecisionOutcome:
    """One model decision associated with the original input entry."""

    reference: str
    outcome: str
    confidence: float = 0.0


@dataclass
class DecisionResult:
    """Surviving entries and aggregate gate counts for one processing stage."""

    entries: List[Dict[str, Any]] = field(default_factory=list)
    outcomes: List[DecisionOutcome] = field(default_factory=list)
    duplicates: int = 0
    low_quality: int = 0
    errors: List[str] = field(default_factory=list)


def _time_text(value: Any) -> str:
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.isoformat()
    return str(value or "")


def _item_view(entry: Dict[str, Any], reference: str) -> Dict[str, Any]:
    return {
        "id": reference,
        "title": str(entry.get("title") or ""),
        "summary": str(entry.get("summary") or ""),
        "source": str(entry.get("source") or entry.get("source_name") or ""),
        "published_at": _time_text(entry.get("published")),
        "reported_assets": list(entry.get("assets") or []),
        "content": str(entry.get("content") or "")[:PROMPT_CONTENT_MAX_CHARS],
    }


def build_decision_request(
    entries: Sequence[Dict[str, Any]],
    config: Dict[str, Any],
    recent_titles: Optional[Sequence[Dict[str, Any]]] = None,
    *,
    batch_number: int = 1,
) -> Dict[str, Any]:
    """Build one Decisions API request from the shared prompt template."""
    settings = get_decision_config(config)
    references = [
        f"batch-{batch_number}-item-{index}"
        for index in range(1, len(entries) + 1)
    ]
    state = {
        "policy": load_prompt(settings["prompt"]),
        "items": [
            _item_view(entry, reference)
            for entry, reference in zip(entries, references, strict=True)
        ],
        "recent_high_score_titles": list(recent_titles or []),
        "batch_number": batch_number,
    }
    questions = {
        reference: {
            "type": "choice",
            "instructions": (
                f"Return the disposition for input item {reference} in "
                "state.items. Apply state.policy to both this item, every other "
                "item in the same batch, and state.recent_high_score_titles. "
                "Choose duplicate first, then low_quality, otherwise keep."
            ),
            "criteria": {
                DECISION_DUPLICATE: (
                    "The item describes the same core event as another current "
                    "item or a recent high-score title, even if wording, source, "
                    "language, numbers, detail, or timing differ."
                ),
                DECISION_LOW_QUALITY: (
                    "The item is not a duplicate, but is an aggregate, lacks "
                    "analyzable content, or has no actionable new fact or event."
                ),
                DECISION_KEEP: (
                    "The item is not a duplicate and contains one concrete, "
                    "analyzable event that can affect investment understanding."
                ),
            },
        }
        for reference in references
    }
    return {
        "model": settings["model"],
        "state": state,
        "questions": questions,
    }


async def _post_decision_request(
    payload: Dict[str, Any], settings: Dict[str, Any]
) -> Dict[str, Any]:
    api_key_name = settings["api_key_name"]
    api_key = str(os.environ.get(api_key_name) or "").strip(" '\"\t\r\n")
    if not api_key:
        raise ValueError(f"missing decision API key environment variable {api_key_name}")

    import aiohttp

    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    timeout = aiohttp.ClientTimeout(total=settings["request_timeout"])
    async with aiohttp.ClientSession(timeout=timeout, trust_env=True) as session:
        async with session.post(
            settings["endpoint"], headers=headers, json=payload
        ) as response:
            if response.status != 200:
                text = await response.text()
                raise RuntimeError(
                    f"Decision API error: {response.status} - {text[:1000]}"
                )
            data = await response.json()
    if not isinstance(data, dict):
        raise RuntimeError(
            f"Decision API returned non-object response: {type(data).__name__}"
        )
    return data


def _normalize_choice(value: Any) -> str:
    choice = str(value or "").strip().lower().replace("-", "_").replace(" ", "_")
    aliases = {
        "accept": DECISION_KEEP,
        "keep": DECISION_KEEP,
        "pass": DECISION_KEEP,
        "duplicate": DECISION_DUPLICATE,
        "dup": DECISION_DUPLICATE,
        "low_quality": DECISION_LOW_QUALITY,
        "low": DECISION_LOW_QUALITY,
        "reject": DECISION_LOW_QUALITY,
        "discard": DECISION_LOW_QUALITY,
    }
    return aliases.get(choice, "")


def _parse_answers(
    response: Dict[str, Any], references: Sequence[str]
) -> List[DecisionOutcome]:
    answers = response.get("answers")
    if not isinstance(answers, dict):
        raise RuntimeError("Decision API response has no answers object")

    outcomes: List[DecisionOutcome] = []
    for reference in references:
        answer = answers.get(reference)
        if not isinstance(answer, dict):
            raise RuntimeError(f"Decision API omitted answer {reference}")
        choice = _normalize_choice(answer.get("choice"))
        probabilities = answer.get("probabilities")
        if not choice and isinstance(probabilities, dict) and probabilities:
            raw_choice = max(
                probabilities,
                key=lambda key: float(probabilities.get(key) or 0.0),
            )
            choice = _normalize_choice(raw_choice)
        if not choice:
            raise RuntimeError(
                f"Decision API returned invalid choice for {reference}: "
                f"{answer.get('choice')!r}"
            )
        try:
            confidence = float(answer.get("confidence") or 0.0)
        except (TypeError, ValueError):
            confidence = 0.0
        outcomes.append(DecisionOutcome(reference, choice, confidence))
    return outcomes


async def _decide_chunk(
    entries: Sequence[Dict[str, Any]],
    config: Dict[str, Any],
    settings: Dict[str, Any],
    recent_titles: Sequence[Dict[str, Any]],
    *,
    batch_number: int,
) -> List[DecisionOutcome]:
    payload = build_decision_request(
        entries,
        config,
        recent_titles,
        batch_number=batch_number,
    )

    async def call_decision_api() -> List[DecisionOutcome]:
        response = await _post_decision_request(payload, settings)
        return _parse_answers(response, list(payload["questions"]))

    return await retry_ai_call(
        stage="decision",
        operation="decision_api",
        pipeline="decision",
        config=config,
        call=call_decision_api,
        context={
            "batch_number": batch_number,
            "batch_size": len(entries),
            "model": settings["model"],
            "endpoint": settings["endpoint"],
        },
    )


async def decide_entries(
    entries: Sequence[Dict[str, Any]],
    config: Dict[str, Any],
    recent_titles: Optional[Sequence[Dict[str, Any]]] = None,
) -> DecisionResult:
    """Filter collected or reported entries before the scoring LLM.

    Disabled decisions pass every entry through. When enabled, a failed batch is
    fail-closed: its candidates are not sent to a downstream LLM and the error is
    returned to the caller for logging or retry.
    """
    settings = get_decision_config(config)
    if not entries:
        return DecisionResult()
    if not settings["enabled"]:
        outcomes = [
            DecisionOutcome(f"item-{index}", DECISION_KEEP)
            for index in range(1, len(entries) + 1)
        ]
        return DecisionResult(entries=list(entries), outcomes=outcomes)

    result = DecisionResult()
    history = list(recent_titles or [])
    batch_size = settings["batch_size"]
    batch_number = 0
    for offset in range(0, len(entries), batch_size):
        batch_number += 1
        chunk = list(entries[offset : offset + batch_size])
        try:
            outcomes = await _decide_chunk(
                chunk,
                config,
                settings,
                history,
                batch_number=batch_number,
            )
        except AiProcessingPausedError:
            raise
        except Exception as error:  # noqa: BLE001 - preserve caller failure handling
            message = str(error)
            result.errors.append(message)
            logger.warning("decision gate dropped batch=%d reason=%s", batch_number, message)
            continue

        for entry, outcome in zip(chunk, outcomes, strict=True):
            if (
                outcome.outcome == DECISION_KEEP
                and outcome.confidence < settings["min_keep_confidence"]
            ):
                outcome = DecisionOutcome(
                    outcome.reference,
                    DECISION_LOW_QUALITY,
                    outcome.confidence,
                )
            result.outcomes.append(outcome)
            if outcome.outcome == DECISION_KEEP:
                result.entries.append(entry)
                history.insert(
                    0,
                    {
                        "id": f"current-{batch_number}-{outcome.reference}",
                        "title": str(entry.get("title") or ""),
                        "first_seen_at": _time_text(entry.get("published")),
                    },
                )
                if len(history) > settings["recent_titles_limit"]:
                    del history[settings["recent_titles_limit"] :]
            elif outcome.outcome == DECISION_DUPLICATE:
                result.duplicates += 1
            else:
                result.low_quality += 1

    logger.info(
        "decision gate completed input=%d kept=%d duplicates=%d low_quality=%d errors=%d",
        len(entries),
        len(result.entries),
        result.duplicates,
        result.low_quality,
        len(result.errors),
    )
    return result
