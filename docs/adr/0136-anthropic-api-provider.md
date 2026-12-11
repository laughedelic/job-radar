# 0136: Anthropic API as the AI provider

- **Status**: Accepted
- **Date**: 2026-12-03
- Supersedes [0011](0011-openrouter-only.md) (OpenRouter as the sole AI provider).

## Context

This fork runs Job Radar for one person who already pays for the Anthropic API. Calls go straight to the Anthropic Messages API through the official Python SDK instead of through OpenRouter, using current Claude models.

## Decision

- Each account saves its own Anthropic API key (encrypted, kind `anthropic`) under **Connectors**; there is still no shared environment key and no provider selector. A key check lists one model, which proves the key without generating anything.
- Reviewed models and prices live in `providers.py`: Claude Haiku 5.5 for quick screening (internal stage name `jev`), Claude Sonnet 5.5 for verification and summaries (`low` effort by default), and Claude Opus 5.5 for search drafts. Settings fields are `ai_model`, `ai_effort` and `screening_model`. Default budgets rise to $2 per run and $20 per month to match the higher per-token prices.
- `anthropic_api.py` sends exactly one request per budget reservation: SDK retries are off (`max_retries=0`), redirects and ambient proxy settings are refused, and timeouts come from the run deadline. Structured outputs (`output_config.format`) carry the existing strict JSON schemas.
- Opus and Sonnet requests opt into server-side refusal fallback. Cost is computed from `usage.iterations` when present, so a declined first attempt and its fallback are both charged.
- Billing outcomes: HTTP 4xx and 529 settle at $0 as `rejected` (Anthropic does not bill requests it refuses before generating); timeouts, connection failures and other 5xx keep their reservation as `uncertain`; reported usage settles even when the envelope is unusable. One bounded retry inside the same reservation is allowed for a 429 whose `Retry-After` fits the run deadline.
- Failure codes become `anthropic_missing`, `anthropic_invalid`, `anthropic_credit`, `anthropic_limit`, `anthropic_rate`, `anthropic_overloaded` and `anthropic_forbidden`, classified from the documented status and error type only.
- Saved settings snapshots with the old OpenRouter fields are rejected as unsupported, in line with the pre-launch policy: start from a fresh database.

## Consequences

- Per-token prices are higher than the upstream OpenRouter defaults, mostly in the verification stage; the per-run and monthly limits still cap spend, and Haiku can be selected as the text model.
- Screening quality with Claude Haiku has not been re-measured against the upstream Jev pilot reports.
- Hosting is unchanged: the Docker Compose deployment remains the only supported setup.
