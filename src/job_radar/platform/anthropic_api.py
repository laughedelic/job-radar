"""Official Anthropic SDK adapter for budgeted, non-retrying Messages API calls.

Every call is one paid reservation. The SDK's automatic retries are disabled:
Job Radar decides about any repeated paid work itself (see ADR 0112/0131).
Nothing here logs or returns prompts, generated prose, headers or upstream
error messages; callers receive fixed codes and bounded metadata only.
"""
import os
import re

import anthropic
import httpx2

from job_radar.platform import provider_protocol, providers

DEFAULT_BASE_URL = "https://api.anthropic.com"
FALLBACK_BETA = "server-side-fallback-2026-07-01"
STOP_REASONS = frozenset(provider_protocol.STOP_REASONS) - {'unknown'}
ERROR_TYPES = frozenset(provider_protocol.ERROR_TYPES) - {'other'}
SPEND_LIMIT_CODE = 'enforced_spend_limit_reached'


def base_url():
    """Optional override, e.g. a Cloudflare AI Gateway Anthropic endpoint."""
    value = os.getenv("JOB_RADAR_ANTHROPIC_BASE_URL", "").strip().rstrip("/")
    return value if re.fullmatch(r"https://[A-Za-z0-9.-]+(?::[0-9]{1,5})?(?:/[A-Za-z0-9._~%/-]*)?", value or "") else DEFAULT_BASE_URL


def http_client():
    """A shared HTTP client with explicit timeouts, no redirects and no ambient proxies."""
    return anthropic.DefaultHttpxClient(timeout=httpx2.Timeout(75, connect=10), follow_redirects=False, trust_env=False)


def client(http, secret):
    # Refuse redirects even when an injected client enables them: a redirect
    # could carry the credential to another host.
    http.follow_redirects = False
    # An explicit key means the SDK never consults ambient credential variables.
    return anthropic.Anthropic(api_key=secret, http_client=http, max_retries=0, base_url=base_url())


def create(http, secret, params, *, seconds):
    """Send exactly one Messages request and return the SDK message object."""
    sdk = client(http, secret)
    options = dict(params, timeout=seconds)
    if params.get('model') in providers.FALLBACK_MODELS:
        # Refusal fallback re-runs a declined request server-side within this
        # same call; usage.iterations reports every billed attempt.
        options.update(betas=[FALLBACK_BETA], fallbacks='default')
    return sdk.beta.messages.create(**options)


def text(message):
    """Concatenated answer text, or None when the envelope has no content list."""
    blocks = getattr(message, 'content', None)
    if not isinstance(blocks, list):
        return None
    return ''.join(block.text for block in blocks
                   if getattr(block, 'type', None) == 'text' and isinstance(getattr(block, 'text', None), str))


def stop_reason(message):
    value = getattr(message, 'stop_reason', None)
    return value if value in STOP_REASONS else 'unknown'


def normalize(message):
    """The provider-neutral envelope used by screening, assessment and search generation."""
    return {'id': getattr(message, 'id', None), 'model': getattr(message, 'model', None),
            'stop_reason': stop_reason(message), 'text': text(message)}


def metadata(message):
    """Bounded counts and fixed enums only; never generated prose."""
    result = {'finish': stop_reason(message)}
    answer = text(message)
    if answer is not None:
        result['content_chars'] = min(len(answer), 2 * 1024 * 1024)
    model = getattr(message, 'model', None)
    if isinstance(model, str):
        result['actual_model'] = model if model in providers.CLAUDE_MODELS else 'other'
    ident = getattr(message, 'id', None)
    if isinstance(ident, str) and re.fullmatch(r'msg_[A-Za-z0-9]{1,100}', ident):
        result['response_id'] = ident
    return result


def usage_tokens(usage):
    """Return (input, output, cache write, cache read) token totals or None."""
    try:
        values = (usage.input_tokens, usage.output_tokens,
                  usage.cache_creation_input_tokens or 0, usage.cache_read_input_tokens or 0)
    except AttributeError:
        return None
    return values if all(type(v) is int and 0 <= v <= 2**63 - 1 for v in values) else None


def cost(model, usage):
    """USD charge for one call, including declined attempts and server-side fallbacks.

    `usage.iterations` is the per-attempt source of truth when present; top-level
    usage covers only the attempt that produced the returned message.
    """
    iterations = getattr(usage, 'iterations', None) or []
    if iterations:
        total = 0.0
        for entry in iterations:
            counts = usage_tokens(entry)
            if counts is None:
                return None
            served = getattr(entry, 'model', None) or model
            total += providers.token_cost(served, counts[0], counts[1], counts[2], counts[3])
        return total
    counts = usage_tokens(usage)
    if counts is None:
        return None
    return providers.token_cost(model, counts[0], counts[1], counts[2], counts[3])


def error_metadata(exc):
    result = {}
    if isinstance(getattr(exc, 'type', None), str):
        result['error_type'] = exc.type if exc.type in ERROR_TYPES else 'other'
    code = getattr(exc, 'error_code', None)
    if isinstance(code, str) and code:
        result['error_code'] = code if code == SPEND_LIMIT_CODE else 'other'
    return result


def failure_code(status, error_type=None, error_code=None):
    """Map documented statuses, error types and stable codes; never upstream text."""
    if status == 429 and error_code == SPEND_LIMIT_CODE:
        return 'anthropic_limit'
    if status == 401 or error_type == 'authentication_error':
        return 'anthropic_invalid'
    if status == 402 or error_type == 'billing_error':
        return 'anthropic_credit'
    if status == 403 or error_type == 'permission_error':
        return 'anthropic_forbidden'
    if status == 429 or error_type == 'rate_limit_error':
        return 'anthropic_rate'
    if status in {503, 529} or error_type == 'overloaded_error':
        return 'anthropic_overloaded'
    return 'provider_error'
