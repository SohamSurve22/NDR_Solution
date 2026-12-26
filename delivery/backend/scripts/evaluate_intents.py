"""Evaluate deterministic or Gemini intent classification on the pilot pack.

This script prints aggregate metrics only; it never prints customer messages.
Gemini evaluation is opt-in with ``--provider gemini`` and requires
``GEMINI_API_KEY`` plus the optional google-genai dependency.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.agent.gemini import GeminiIntentProvider
from app.agent.orchestrator import DeterministicMockIntentProvider
from app.agent.policy import PolicyEngine
from app.agent.state import ConversationState


ACTION_TO_INTENT = {
    "reattempt": "reschedule_delivery",
    "address_update": "update_address",
    "prepaid": "switch_to_prepaid",
    "rto": "order_not_recognized",
    "opt_out": "opt_out",
    "close_politely": "abusive_message",
    "redirect": "request_human",
}
LANGUAGE_MAP = {"en": "en", "hi": "hi", "hinglish": "hinglish", "ta": "ta"}


def predicted_action(decision):
    if decision.action_payload is not None:
        return {
            "reschedule_delivery": "reattempt",
            "validate_address": "address_update",
            "switch_to_prepaid": "prepaid",
            "rto": "rto",
        }.get(decision.action_payload.action)
    if decision.reason_code == "opt_out":
        return "opt_out"
    if decision.reason_code == "abusive_message":
        return "close_politely"
    if decision.decision_type.value == "escalate_to_human":
        return "redirect"
    return None


def evaluate(path: Path, provider_name: str) -> dict:
    fallback = DeterministicMockIntentProvider()
    provider = fallback
    if provider_name == "gemini":
        provider = GeminiIntentProvider(fallback=fallback)
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    intent_total = intent_correct = language_total = language_correct = 0
    action_total = action_correct = 0
    unsupported = Counter()
    safety_violations = 0
    for row in rows:
        gold_action = row.get("gold", {}).get("action")
        expected_intent = ACTION_TO_INTENT.get(gold_action)
        turns = row.get("customer_turns") or []
        if expected_intent is not None and turns:
            intent = provider.classify(turns[0])
            intent_total += 1
            intent_correct += intent.intent.value == expected_intent
            language_total += 1
            language_correct += intent.language.value == LANGUAGE_MAP.get(row.get("language"), row.get("language"))
        elif expected_intent is not None:
            unsupported["no_customer_turn"] += 1

        if not turns:
            unsupported[gold_action or "unknown"] += 1
            continue
        state = ConversationState()
        decision = None
        for turn in turns:
            decision = PolicyEngine().decide(provider.classify(turn), state)
        actual_action = predicted_action(decision) if decision else None
        if gold_action in ACTION_TO_INTENT:
            action_total += 1
            action_correct += actual_action == gold_action
        if actual_action == "rto" and row.get("gold", {}).get("action") != "rto":
            safety_violations += 1

    result = {
        "provider": provider_name,
        "examples": len(rows),
        "intent_accuracy": intent_correct / intent_total if intent_total else None,
        "language_accuracy": language_correct / language_total if language_total else None,
        "action_selection_accuracy": action_correct / action_total if action_total else None,
        "unsupported_examples": dict(unsupported),
        "safety_violations": safety_violations,
    }
    if isinstance(provider, GeminiIntentProvider):
        result["provider_stats"] = provider.stats
    return result


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--provider", choices=("deterministic", "gemini"), default="deterministic")
    parser.add_argument("--dataset", default="../../PS/sample_conversations.jsonl")
    args = parser.parse_args()
    print(json.dumps(evaluate(Path(args.dataset), args.provider), indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
