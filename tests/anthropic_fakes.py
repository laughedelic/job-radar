"""Offline Anthropic Messages API fakes for the SDK's httpx2 transport."""
import json

import anthropic
import httpx2

API_KEY = "fake-anthropic-only-key"
SCREENING_MODEL = "claude-haiku-5-5"
TEXT_MODEL = "claude-sonnet-5-5"


def client(handler):
    """An SDK-compatible HTTP client that never leaves the process."""
    return anthropic.DefaultHttpxClient(transport=httpx2.MockTransport(handler))


def authorized(request):
    """The SDK sends an explicit API key as a bearer credential."""
    return request.headers.get("authorization") == f"Bearer {API_KEY}"


def payload(request):
    return json.loads(request.content)


def schema(request):
    return payload(request)["output_config"]["format"]["schema"]


def is_screening(request):
    return "answers" in schema(request)["properties"]


def prompt(request):
    """The JSON user message the application sent."""
    return json.loads(payload(request)["messages"][-1]["content"])


def message(content, *, model=TEXT_MODEL, stop_reason="end_turn", input_tokens=50, output_tokens=10,
            ident="msg_test", status=200, usage=None, headers=None):
    text = content if isinstance(content, str) else json.dumps(content)
    body = {"id": ident, "type": "message", "role": "assistant", "model": model,
            "content": [{"type": "text", "text": text}] if text else [],
            "stop_reason": stop_reason, "stop_sequence": None,
            "usage": usage if usage is not None else {
                "input_tokens": input_tokens, "output_tokens": output_tokens,
                "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0}}
    return httpx2.Response(status, json=body, headers=headers)


def error(status, error_type, *, error_code=None, headers=None, text="private-provider-error-text"):
    details = {"error_code": error_code} if error_code else None
    body = {"type": "error", "error": {"type": error_type, "message": text,
                                       **({"details": details} if details else {})},
            "request_id": "req_test"}
    return httpx2.Response(status, json=body, headers=headers)


def screening_answers(request, *, score=1.6, confidence=.99):
    answers = {}
    for name, question in prompt(request)["questions"].items():
        if question["type"] == "score":
            answers[name] = {"score": score, "confidence": confidence}
        else:
            answers[name] = {"choice": "p0" if name.endswith("__evidence") else next(iter(question["criteria"])),
                             "confidence": confidence}
    return {"answers": answers}


def assessment(request):
    """A complete, valid text assessment or brief for the requested schema."""
    properties = schema(request)["properties"]
    result = {"position_summary": "Build backend services and own distributed systems.",
              "fit_summary": "Strong backend overlap with your Python experience.",
              "concerns": ["Confirm on-call"], "questions": ["What is the promotion path?"]}
    result.update({name: {'value': 'unknown', 'confidence': 0, 'evidence': [], 'reason': 'Not established in the supplied posting.'}
                   for name in ('bonus', 'equity')})
    if 'product_caution' in properties:
        result['product_caution'] = {'value': 'unknown', 'confidence': 0, 'evidence': [], 'reason': 'Product overlap is not established.'}
    if 'findings' in properties:
        result["findings"] = [{"criterion_id": c["id"], "value": "met" if c["kind"] == "requirement" else 8 if c["kind"] == "rating" else c["options"][0],
                               "confidence": .99, "evidence": ["p1" if c["id"] == "technical_fit" else "p0"], "reason": "Supplied evidence."}
                              for c in prompt(request)["criteria"]]
    return result


def reply(request):
    """Default handler: answer screening and text requests successfully."""
    body = payload(request)
    assert request.url.host == "api.anthropic.com" and request.url.path == "/v1/messages"
    assert request.headers.get("authorization", "").startswith("Bearer ")
    if is_screening(request):
        assert body["model"] == SCREENING_MODEL
        return message(screening_answers(request), model=body["model"], **SCREENING_USAGE)
    assert body["model"] in {"claude-opus-5-5", "claude-sonnet-5-5", "claude-haiku-5-5"}
    return message(assessment(request), model=body["model"], **TEXT_USAGE)


# Small token counts keep the charges easy to assert at list prices:
# Claude Haiku 5.5 screening costs $0.000042 and a Claude Sonnet 5.5 text call $0.0002.
SCREENING_USAGE = {"input_tokens": 320, "output_tokens": 20}
TEXT_USAGE = {"input_tokens": 50, "output_tokens": 10}
SCREENING_COST = .000042
TEXT_COST = .0002


def kind(request):
    """'screening' for the rubric pass, otherwise 'text'."""
    return "screening" if is_screening(request) else "text"


def content(response):
    """The JSON answer inside a faked Messages response."""
    return json.loads(json.loads(response.content)["content"][0]["text"])


def replace_content(response, answer, **changes):
    """The same faked response with a different answer (and envelope changes)."""
    body = json.loads(response.content)
    body["content"] = [{"type": "text", "text": answer if isinstance(answer, str) else json.dumps(answer)}]
    body.update(changes)
    return httpx2.Response(response.status_code, json=body)


def envelope(text, *, stop_reason="end_turn", model=TEXT_MODEL):
    """What Evaluator.request returns, for tests that stub the transport away."""
    return {"id": "msg_test", "model": model, "stop_reason": stop_reason,
            "text": text if isinstance(text, str) else json.dumps(text)}
