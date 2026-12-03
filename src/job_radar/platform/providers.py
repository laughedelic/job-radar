"""Reviewed Claude model choices and Anthropic list prices (USD per million tokens)."""

# (label, input price, output price). Prices are Anthropic first-party list
# prices and are used both for conservative reservations and for settlement.
CLAUDE_MODELS = {
    "claude-opus-5-5": ("Claude Opus 5.5", 4.0, 20.0),
    "claude-sonnet-5-5": ("Claude Sonnet 5.5", 2.0, 10.0),
    "claude-haiku-5-5": ("Claude Haiku 5.5", .10, .50),
}
# Full job assessments and briefs.
TEXT_MODELS = dict(CLAUDE_MODELS)
# Preliminary rubric screening runs on every new posting, so it offers only the
# fast routes. It answers fixed multiple-choice questions and never writes a brief.
SCREENING_MODELS = {name: CLAUDE_MODELS[name] for name in ("claude-haiku-5-5", "claude-sonnet-5-5")}
# Search generation has its own reviewed route, independent of vacancy review.
SEARCH_MODELS = {name: CLAUDE_MODELS[name] for name in ("claude-opus-5-5", "claude-sonnet-5-5")}

DEFAULT_TEXT_MODEL = "claude-sonnet-5-5"
DEFAULT_SCREENING_MODEL = "claude-haiku-5-5"
DEFAULT_SEARCH_MODEL = "claude-opus-5-5"
EFFORT_LEVELS = ("low", "medium", "high")

# Claude Haiku 5.5 bills prompts above 100K input tokens at a higher tier.
LONG_PROMPT_TIERS = {"claude-haiku-5-5": (100_000, .50, 2.50)}
# Server-side refusal fallback ("default" routing) is available on these routes.
FALLBACK_MODELS = frozenset({"claude-opus-5-5", "claude-sonnet-5-5"})
# Prompt-cache multipliers relative to the input price. Job Radar does not set
# cache breakpoints, so these normally apply to zero tokens; the write premium
# keeps settlement conservative if a cache is ever reported.
CACHE_WRITE_MULTIPLIER = 1.25
CACHE_READ_MULTIPLIER = .1


def prices(model, input_tokens=0):
    """Input/output USD per million tokens, using the long-prompt tier when it applies."""
    _, input_price, output_price = CLAUDE_MODELS[model]
    tier = LONG_PROMPT_TIERS.get(model)
    if tier and input_tokens > tier[0]:
        return tier[1], tier[2]
    return input_price, output_price


def ceiling_prices():
    """The most expensive known route, for an iteration served by an unknown model."""
    candidates = [prices(model, 10**9) for model in CLAUDE_MODELS] + [prices(model) for model in CLAUDE_MODELS]
    return max(item[0] for item in candidates), max(item[1] for item in candidates)


def token_cost(model, input_tokens, output_tokens, cache_write=0, cache_read=0):
    prompt = input_tokens + cache_write + cache_read
    input_price, output_price = prices(model, prompt) if model in CLAUDE_MODELS else ceiling_prices()
    return (input_tokens * input_price + cache_write * input_price * CACHE_WRITE_MULTIPLIER
            + cache_read * input_price * CACHE_READ_MULTIPLIER + output_tokens * output_price) / 1_000_000


STRICT_UNSUPPORTED_KEYS = frozenset({
    'default', 'title', 'pattern', 'minLength', 'maxLength',
    'minItems', 'maxItems', 'minimum', 'maximum',
})


def strict_schema(schema):
    """Make Pydantic JSON schemas fit Anthropic structured outputs.

    Every object is closed and fully required. Numeric, string and array bounds
    are validated locally after parsing. An enum that already lists null needs
    no type union, which keeps schemas under the API's union-parameter limit.
    """
    if isinstance(schema, list):
        return [strict_schema(item) for item in schema]
    if not isinstance(schema, dict):
        return schema
    result = {}
    for key, value in schema.items():
        if key in STRICT_UNSUPPORTED_KEYS:
            continue
        if key in {'properties', '$defs'} and isinstance(value, dict):
            result[key] = {name: strict_schema(sub) for name, sub in value.items()}
        else:
            result[key] = strict_schema(value)
    if isinstance(result.get("type"), list) and isinstance(result.get("enum"), list):
        result.pop("type")
    if result.get("type") == "object":
        result["additionalProperties"] = False
        result["required"] = list(result.get("properties", {}))
    return result
