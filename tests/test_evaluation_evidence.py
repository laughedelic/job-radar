import json

import httpx
import pytest

from job_radar.platform.evaluation import Evaluator, JobAssessmentError, context, validated
from job_radar.platform.models import Assessment, Criterion, Finding, Settings, score
from anthropic_fakes import client as fake_client, envelope


@pytest.mark.parametrize('value', [False, True, 0, 0.0])
@pytest.mark.parametrize('stage', ['text', 'jev'])
@pytest.mark.parametrize('field', ['rating', 'confidence'])
def test_provider_booleans_cannot_become_ratings_but_numeric_zero_is_real(row, value, stage, field):
    settings = Settings(criteria=[Criterion(id='fit', name='Fit', kind='rating', instructions='Compare explicit technical scope.')])
    with fake_client(lambda _: pytest.fail('No provider request')) as client:
        evaluator = Evaluator(None, None, 'owner', 'run', settings, client=client)
        rating = value if field == 'rating' else 0
        confidence = value if field == 'confidence' else .99
        response = envelope({'answers': {
            'fit': {'score': rating, 'confidence': confidence},
            'fit__evidence': {'choice': 'p1', 'confidence': .99}
        }} if stage == 'jev' else {
            'findings': [{'criterion_id': 'fit', 'value': rating, 'confidence': confidence, 'evidence': ['p1']}]
        })
        evaluator.request = lambda *_: response
        if type(value) is bool:
            with pytest.raises(JobAssessmentError, match='no result was accepted'):
                getattr(evaluator, stage)(context(row, settings))
        else:
            result = getattr(evaluator, stage)(context(row, settings))
            expected = None if field == 'confidence' else 0
            assert result.findings[0].value == expected
            assert score(result.model_dump(), settings)['match'] == expected


@pytest.mark.parametrize("pay", [
    {}, {"salary_currency": "PLN", "salary_period": "month", "salary_kind": "base", "salary_min": 22000},
    {"salary_currency": "EUR", "salary_period": "year", "salary_kind": "unspecified", "salary_min": 120000},
    {"salary_currency": "EUR", "salary_period": "year", "salary_kind": "total", "salary_max": 150000},
    {"salary_currency": "EUR", "salary_period": "year", "salary_kind": "base"},
])
def test_incomparable_pay_cannot_become_a_rating(row, pay):
    settings = Settings(salary_min=105000)
    result = Assessment(findings=[Finding(criterion_id="compensation_fit", value=2, confidence=.99, evidence=["p0"])])
    result = validated(result, settings, context(row | pay, settings)["passages"])
    finding = next(f for f in result.findings if f.criterion_id == "compensation_fit")
    assert finding.value is None and finding.confidence == 0


def test_matching_annual_base_pay_can_be_rated(row):
    settings = Settings(salary_min=105000)
    job = row | {"salary_currency": "EUR", "salary_period": "year", "salary_kind": "base", "salary_min": 120000}
    result = validated(Assessment(findings=[Finding(criterion_id="compensation_fit", value=8, evidence=["p0"])]), settings, context(job, settings)["passages"])
    assert next(f for f in result.findings if f.criterion_id == "compensation_fit").value == 10




def test_metadata_alone_cannot_confirm_hiring_eligibility(row):
    settings = Settings(salary_min=105000)
    # Structured discovery location metadata may support positive location fit,
    # but p0 alone can never establish a location mismatch (unmet).
    for value, refs, expected in [("met", ["p0"], "met"), ("unmet", ["p0"], "unknown"), ("met", ["p1"], "met")]:
        result = validated(Assessment(findings=[Finding(criterion_id="location", value=value, confidence=.99, evidence=refs)]), settings, context(row, settings)["passages"])
        assert next(f for f in result.findings if f.criterion_id == "location").value == expected
    without_location = row | {"location": "", "countries": []}
    result = validated(Assessment(findings=[Finding(criterion_id="location", value="met", confidence=.99, evidence=["p0"])]), settings, context(without_location, settings)["passages"])
    assert next(f for f in result.findings if f.criterion_id == "location").value == "unknown"


def test_retired_product_interest_and_career_growth_are_excluded_from_match_and_legacy_settings():
    legacy = Settings(salary_min=105000).model_dump()
    legacy["criteria"].append({"id": "product_interest", "name": "Product interest", "kind": "rating", "weight": 1, "instructions": "Legacy product interest rating."})
    settings = Settings.model_validate(legacy)
    assert "product_interest" not in {c.id for c in settings.criteria}
    assessment = Assessment(findings=[
        Finding(criterion_id="technical_fit", value=8, confidence=.9),
        Finding(criterion_id="product_interest", value=2),
        Finding(criterion_id="career_growth", value=6),
    ])
    result = score(assessment.model_dump(), settings)
    assert result["match"] == 8 and result["coverage"] == .667
    assert score(assessment.model_dump(), settings, {"product_interest": 10})["match"] == 8


def test_long_evidence_lists_and_oversized_prose_normalize_without_discarding_assessment(row):
    from job_radar.platform.assessment_contract import assessment_schema
    settings = Settings()
    long_row = row | {"description": "\n".join(f"Section {i}: Backend systems in Go and Python. " + ("details " * 180) for i in range(1, 9))}
    state = context(long_row, settings)
    passages = state["passages"]
    assert len(passages) >= 8

    schema = assessment_schema(settings, passages)
    assert "At most 5" in schema["$defs"]["PassageReferences"]["description"]
    assert "At most 3" in schema["$defs"]["BenefitFlag"]["properties"]["evidence"]["description"]

    all_refs = list(passages.keys())
    posting_refs = [ref for ref in all_refs if ref != "p0"]
    findings = []
    for c in settings.active_criteria():
        if c.id == "language_fit":
            findings.append({
                "criterion_id": c.id,
                "value": "not_applicable",
                "confidence": 0.9,
                "evidence": all_refs,  # p0 + p1..p8 (9 refs > max 5)
                "reason": "No mandatory human language stated. " + ("word " * 260),
            })
        elif c.kind == "requirement":
            findings.append({"criterion_id": c.id, "value": "met", "confidence": 0.9, "evidence": ["p1"], "reason": "Matched."})
        elif c.kind == "label":
            findings.append({"criterion_id": c.id, "value": c.options[0], "confidence": 0.9, "evidence": ["p1"], "reason": "Matched."})
        else:
            findings.append({"criterion_id": c.id, "value": 8, "confidence": 0.9, "evidence": ["p1"], "reason": "Matched."})

    payload = {
        "findings": findings,
        "position_summary": "Backend engineer building distributed services. " + ("extra " * 120),
        "fit_summary": "Strong backend fit.\nMatches Go and Python.",
        "concerns": ["Confirm on-call", "Confirm on-call", "  ", "Confirm team size"],
        "questions": ["Ask about ownership"],
        "bonus": {"value": "unknown", "confidence": 0.8, "evidence": posting_refs[:5], "reason": "Bonus not mentioned."},
        "equity": {"value": "yes", "confidence": 0.9, "evidence": ["p0", "p1", "p2", "p1", "p3", "p4"], "reason": "Equity offered."},
    }
    with fake_client(lambda _: pytest.fail("No provider request")) as client:
        evaluator = Evaluator(None, None, "owner", "run", settings, client=client)
        evaluator.request = lambda *_: envelope(payload)
        result = evaluator.text(state)

    lang = next(f for f in result.findings if f.criterion_id == "language_fit")
    assert lang.value == "not_applicable"
    assert len(lang.evidence) == 5
    # p1+ prioritized over p0 so posting evidence is preserved.
    assert all(not ev.startswith("[p0]") for ev in lang.evidence)
    assert len(lang.reason) <= 1000 and lang.reason.endswith("…")
    assert len(result.position_summary) <= 600 and result.position_summary.endswith("…")
    assert "\n" not in result.fit_summary
    assert result.concerns == ["Confirm on-call", "Confirm team size"]
    assert result.bonus.value == "unknown" and result.bonus.evidence == [] and result.bonus.confidence == 0
    assert result.equity.value == "yes" and len(result.equity.evidence) == 3
    assert [ev.split("]", 1)[0] for ev in result.equity.evidence] == ["[p1", "[p2", "[p3"]


def test_invalid_benefit_field_is_unavailable_without_discarding_valid_core(row):
    settings = Settings(criteria=[Criterion(id="fit", name="Fit", kind="rating", instructions="Compare explicit technical scope.")])
    state = context(row, settings)
    payload = {
        "findings": [{"criterion_id": "fit", "value": 7, "confidence": 0.9, "evidence": ["p1"], "reason": "Good fit."}],
        "bonus": {"value": "maybe", "confidence": 0.5, "evidence": ["p1"], "reason": "Unclear."},
    }
    with fake_client(lambda _: pytest.fail("No provider request")) as client:
        evaluator = Evaluator(None, None, "owner", "run", settings, client=client)
        evaluator.request = lambda *_: envelope(payload)
        result = evaluator.text(state)
        assert result.findings[0].value == 7 and result.bonus.value == 'unknown'
        assert 'bonus' in result.issues
