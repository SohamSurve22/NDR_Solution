
from pathlib import Path
from copy import deepcopy
from dotenv import load_dotenv

load_dotenv(Path(".env"))

from app.agent.gemini import GeminiIntentProvider
from app.agent.schemas import AgentIntent
from app.agent.orchestrator import DeterministicMockIntentProvider


fallback = DeterministicMockIntentProvider()

provider = GeminiIntentProvider(
    fallback=fallback,
)

print("Model:", provider.model)
print("=" * 55)

messages = [
    "I want my delivery tomorrow evening.",
    "I want to pay online instead of cash.",
    "I will not be available today. Can you deliver tomorrow?",
    "Please stop messaging me.",
    "I want to change my delivery address.",
]

def print_result(message: str, result: AgentIntent, before_stats: dict[str, int], after_stats: dict[str, int], recovered: bool = False) -> None:
    """Print the complete AgentIntent without assuming fields outside its schema."""
    assert isinstance(result, AgentIntent)

    request_attempts = after_stats["request_attempts"] - before_stats["request_attempts"]
    responses_received = after_stats["responses_received"] - before_stats["responses_received"]
    structured_classifications = after_stats["structured_classifications"] - before_stats["structured_classifications"]
    fallbacks = after_stats["fallbacks"] - before_stats["fallbacks"]
    if recovered:
        source = "deterministic fallback (harness exception recovery)"
    elif structured_classifications:
        source = "Gemini (structured response validated)"
    elif fallbacks:
        source = "deterministic fallback"
    else:
        source = "unknown (no provider/fallback stat change)"

    print("Customer message:", message)
    print("Intent:", result.intent.value)
    print("Language:", result.language.value)
    print("Extracted entities:", result.extracted_entities.model_dump(mode="json"))
    print("Confidence:", result.confidence)
    print("Requires clarification:", result.requires_clarification)
    print("Clarification reason:", result.clarification_reason)
    print("Decision/action fields: unavailable on AgentIntent")
    print("Classification source:", source)
    print("Request invocation reached:", bool(request_attempts))
    print("Responses received (case):", responses_received)
    print("Structured classifications (case):", structured_classifications)
    if fallbacks:
        validation_failures = after_stats["validation_failures"] - before_stats["validation_failures"]
        provider_failures = after_stats["provider_failures"] - before_stats["provider_failures"]
        safety_fallbacks = after_stats["safety_fallbacks"] - before_stats["safety_fallbacks"]
        print("Fallback reason:", ", ".join(
            reason for reason, count in (
                ("safety", safety_fallbacks),
                ("validation", validation_failures),
                ("provider/API", provider_failures),
            ) if count
        ))
    print("Request attempts (case):", request_attempts)
    print("Fallbacks (case):", fallbacks)
    if after_stats.get("last_failure") != before_stats.get("last_failure"):
        print("Last failure diagnostics:", after_stats["last_failure"])


def run_case(message: str) -> AgentIntent:
    before_stats = deepcopy(provider.stats)
    error = None
    try:
        result = provider.classify(message)
    except Exception as exc:  # Keep one API or SDK failure from hiding later cases.
        error = f"{type(exc).__name__}: {exc}"
        result = fallback.classify(message)

    after_stats = deepcopy(provider.stats)
    print("\n" + "-" * 55)
    print_result(message, result, before_stats, after_stats, recovered=error is not None)
    if error:
        print("Unexpected provider error (recovered with deterministic fallback):", error)
    return result


for message in messages:
    run_case(message)

# These protected paths are intentionally checked separately. They must be
# handled deterministically and must not call Gemini, even if the API is live.
protected_cases = {
    "STOP": "opt_out",
    "I want to change my delivery address.": "update_address",
    "Please speak to a human.": "request_human",
    "This is not my order.": "order_not_recognized",
}
print("\nProtected-path verification:")
for message, expected_intent in protected_cases.items():
    before_calls = provider.stats["request_attempts"]
    result = run_case(message)
    assert result.intent.value == expected_intent, (message, result.intent.value)
    assert provider.stats["request_attempts"] == before_calls

print("\nFinal provider statistics:")
print(provider.stats)
print("Actual request invocations:", provider.stats["request_attempts"])
print("Responses received:", provider.stats["responses_received"])
print("Successful structured Gemini classifications:", provider.stats["structured_classifications"])
print("Deterministic fallbacks:", provider.stats["fallbacks"])
