"""Bounded provider responses and content-free, account-owned diagnostics."""
import json
import math
import re
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

MAX_RESPONSE_BYTES = 2 * 1024 * 1024
CODES = {
    'requested': 'Request started', 'received': 'Response received',
    'timeout': 'Provider timed out', 'network': 'Connection failed',
    'http_error': 'Provider rejected the request', 'provider_error': 'Provider reported an error',
    'envelope': 'Response envelope was invalid', 'usage': 'Provider accounting was invalid',
    'finish': 'Model did not finish a final answer', 'refusal': 'Model refused the request',
    'empty_content': 'Model returned no answer text', 'answer_json': 'Answer was not a JSON object',
    'schema': 'Answer did not match the requested schema',
    'accepted': 'Validated result',
}
SCOPES = {'jev': 'Preliminary screening', 'text': 'Job evaluation', 'search': 'Search suggestions'}
STOP_REASONS = ('end_turn', 'max_tokens', 'stop_sequence', 'tool_use', 'pause_turn', 'refusal', 'unknown')
# Documented Anthropic error types; anything else is recorded as "other".
ERROR_TYPES = {
    'invalid_request_error': 'Invalid request',
    'authentication_error': 'Authentication',
    'billing_error': 'Billing',
    'permission_error': 'Permission',
    'not_found_error': 'Not found',
    'request_too_large': 'Request too large',
    'rate_limit_error': 'Rate limit',
    'api_error': 'API error',
    'timeout_error': 'Timeout',
    'overloaded_error': 'Overloaded',
    'other': 'Other error',
}
ERROR_CODES = {
    'enforced_spend_limit_reached': 'Workspace spend limit reached',
    'other': 'Other reason',
}
PARSE_ERRORS = {
    'invalid_text': 'Answer text was missing or exceeded the size limit',
    'duplicate_key': 'Answer contained duplicate JSON keys',
    'non_finite': 'Answer contained a non-finite JSON number',
    'nesting': 'Answer exceeded the JSON nesting limit',
    'trailing_data': 'Answer contained extra data outside the JSON object',
    'json_syntax': 'Answer was not valid JSON',
    'non_object': 'Answer JSON was not an object',
}
SCHEMA_FIELDS = set(('value scope status findings criterion_id confidence evidence '
    'reason summary position_summary fit_summary concerns questions provider model stage bonus equity product_caution '
    'roles name query terms purpose categories fields seniority employment_types').split())


class Diagnostic(BaseModel):
    model_config = ConfigDict(extra='forbid')
    scope: Literal['jev', 'text', 'search']
    code: str
    http_status: int | None = Field(default=None, ge=100, le=999)
    finish: Literal[STOP_REASONS] | None = None
    response_bytes: int | None = Field(default=None, ge=0, le=MAX_RESPONSE_BYTES + 1)
    content_chars: int | None = Field(default=None, ge=0, le=MAX_RESPONSE_BYTES)
    schema_fields: list[str] = Field(default_factory=list, max_length=12)
    schema_errors: list[dict[str, str]] = Field(default_factory=list, max_length=12)
    schema_hash: str | None = Field(default=None, pattern=r'^[a-f0-9]{64}$')
    response_id: str | None = Field(default=None, pattern=r'^msg_[A-Za-z0-9]{1,100}$')
    retry_after_seconds: int | None = Field(default=None, ge=0, le=86400)
    error_type: Literal[tuple(ERROR_TYPES)] | None = None
    error_code: Literal[tuple(ERROR_CODES)] | None = None
    parse_error: Literal['invalid_text', 'duplicate_key', 'non_finite', 'nesting', 'trailing_data', 'json_syntax', 'non_object'] | None = None
    job_id: int | None = Field(default=None, gt=0)
    recovery_of: int | None = Field(default=None, gt=0)
    evaluator_version: str | None = Field(default=None, pattern=r'^[0-9]{1,3}\.[0-9]{1,3}\.[0-9]{1,3}$')
    application_version: str | None = Field(default=None, pattern=r'^[0-9]{1,3}\.[0-9]{1,3}\.[0-9]{1,3}$')
    prompt_hash: str | None = Field(default=None, pattern=r'^[a-f0-9]{64}$')
    response_format: Literal['json_schema'] | None = None
    max_output_tokens: int | None = Field(default=None, ge=1, le=32000)
    actual_model: str | None = None
    parse_offset: int | None = Field(default=None, ge=0, le=MAX_RESPONSE_BYTES)
    trailing_chars: int | None = Field(default=None, ge=0, le=MAX_RESPONSE_BYTES)
    trailing_kind: Literal['json_value', 'text', 'unknown'] | None = None
    # Only fixed adapter codes and source names; never exception messages,
    # unknown JSON keys, headers, prompts, source bodies or generated prose.

    @field_validator('actual_model')
    @classmethod
    def known_model(cls, value):
        from .providers import CLAUDE_MODELS
        if value is not None and value not in {*CLAUDE_MODELS, 'other'}:
            raise ValueError('Unknown model reference')
        return value

    @field_validator('code')
    @classmethod
    def known_code(cls, value):
        if value not in CODES:
            raise ValueError('Unknown diagnostic code')
        return value

    @field_validator('schema_fields')
    @classmethod
    def known_fields(cls, fields):
        if any(name not in SCHEMA_FIELDS for name in fields):
            raise ValueError('Unknown schema field')
        return fields

    @field_validator('schema_errors')
    @classmethod
    def fixed_schema_errors(cls, errors):
        for item in errors:
            if set(item) != {'path', 'type'} or item['type'] not in SCHEMA_ERROR_TYPES:
                raise ValueError('Invalid schema diagnostic')
            parts = item['path'].split('.')
            if not 1 <= len(parts) <= 8 or any(p not in SCHEMA_FIELDS | {'unknown'} and not re.fullmatch(r'[0-9]{1,3}', p) for p in parts):
                raise ValueError('Invalid schema path')
        return errors


SCHEMA_ERROR_TYPES = {'missing', 'extra_forbidden', 'literal_error', 'string_type', 'string_too_short', 'string_too_long',
    'list_type', 'dict_type', 'model_type', 'float_type', 'float_parsing', 'int_type', 'int_parsing', 'int_from_float',
    'greater_than', 'greater_than_equal', 'less_than_equal', 'finite_number', 'too_long', 'too_short', 'value_error',
    'date_from_datetime_parsing', 'date_type', 'other'}


def schema_metadata(exc):
    """Keep schema-owned names, never arbitrary extra keys or input values."""
    errors = exc.errors(include_input=False, include_url=False, include_context=False)
    return {'schema_fields': sorted({part for item in errors for part in item['loc']
                                    if isinstance(part, str) and part in SCHEMA_FIELDS})[:12],
            'schema_errors': [{'path': '.'.join(str(p) if type(p) is int and 0 <= p <= 999 else
                p if isinstance(p, str) and p in SCHEMA_FIELDS else 'unknown' for p in item['loc'][:8]) or 'unknown',
                'type': item['type'] if item['type'] in SCHEMA_ERROR_TYPES else 'other'} for item in errors[:12]]}


class ObjectJSONError(ValueError):
    def __init__(self, message, *, reason='json_syntax', counts=None):
        super().__init__(message)
        self.reason = reason if reason in PARSE_ERRORS else 'json_syntax'
        self.counts = counts or {}


def object_json(content):
    """Parse a complete object, including a harmless standalone JSON fence.

    Never salvage a fragment, repair claims, ignore trailing prose, allow
    duplicate keys or accept JavaScript NaN/Infinity as JSON numbers.
    """
    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise ObjectJSONError('Duplicate JSON key', reason='duplicate_key')
            result[key] = value
        return result
    def constant(_):
        raise ObjectJSONError('Non-finite JSON number', reason='non_finite')
    def number(value):
        result = float(value)
        if not math.isfinite(result):
            raise ObjectJSONError('Non-finite JSON number', reason='non_finite')
        return result
    if not isinstance(content, str) or len(content.encode()) > MAX_RESPONSE_BYTES:
        raise ObjectJSONError('Invalid answer text', reason='invalid_text')
    content = content.lstrip('\ufeff').strip()
    fenced = re.fullmatch(r'```(?:json)?[ \t]*\r?\n(.*?)\r?\n?[ \t]*```', content, re.S | re.I)
    if fenced:
        content = fenced[1].strip()
    depth, quoted, escaped = 0, False, False
    for char in content:
        if quoted:
            if escaped:
                escaped = False
            elif char == '\\':
                escaped = True
            elif char == '"':
                quoted = False
        elif char == '"':
            quoted = True
        elif char in '{[':
            depth += 1
            if depth > 64:
                raise ObjectJSONError('JSON nesting exceeds the parser limit', reason='nesting')
        elif char in '}]':
            depth -= 1
    try:
        result = json.loads(content, strict=False, object_pairs_hook=pairs, parse_constant=constant, parse_float=number)
    except ObjectJSONError:
        raise
    except json.JSONDecodeError as exc:
        reason = 'trailing_data' if exc.msg == 'Extra data' else 'json_syntax'
        counts = {'parse_offset': exc.pos}
        if reason == 'trailing_data':
            suffix = content[exc.pos:]
            kind = 'text'
            # Diagnostic only: never accept the first object or repair a suffix.
            try:
                json.JSONDecoder().raw_decode(suffix)
                kind = 'json_value'
            except (ValueError, RecursionError):
                pass
            counts.update(trailing_chars=len(suffix), trailing_kind=kind)
        raise ObjectJSONError('Invalid JSON answer', reason=reason, counts=counts) from None
    except RecursionError:
        raise ObjectJSONError('JSON nesting exceeds the parser limit', reason='nesting') from None
    if not isinstance(result, dict):
        raise ObjectJSONError('Expected a JSON object', reason='non_object')
    return result


def retry_delay(value):
    """Optional metadata must never prevent settlement of a valid bill."""
    if not isinstance(value, str) or len(value) > 128:
        return None
    value = value.strip()
    if re.fullmatch(r'[0-9]{1,10}', value):
        return min(int(value), 86400)
    try:
        date = parsedate_to_datetime(value)
        if date.tzinfo is None:
            return None
        return min(max(math.ceil((date - datetime.now(UTC)).total_seconds()), 0), 86400)
    except (ValueError, TypeError, OverflowError):
        return None
