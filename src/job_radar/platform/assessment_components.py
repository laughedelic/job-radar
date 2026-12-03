"""Isolate optional output failures without weakening the findings contract."""
from pydantic import ValidationError

from job_radar.platform.models import Assessment, BenefitFlag


COMPONENTS = {
    'position_summary': 'posting summary', 'fit_summary': 'fit summary',
    'concerns': 'concerns', 'questions': 'interview questions',
    'bonus': 'bonus details', 'equity': 'equity details',
    'product_caution': 'product anti-interest check',
}


def normalize_components(parsed, settings):
    """Only fixed issue codes survive. Invalid optional values are discarded."""
    if not isinstance(parsed, dict):
        return parsed
    result = dict(parsed)
    defaults = Assessment().model_dump()
    issues = []
    # Provider/model/stage/issue metadata belongs to the application.
    for field in ('provider', 'model', 'stage', 'issues'):
        result.pop(field, None)
    if not result.get('position_summary') and isinstance(result.get('summary'), str):
        result['position_summary'] = result['summary'][:600]
    for field in COMPONENTS:
        if field == 'product_caution' and not settings.product_anti_interests.strip():
            result[field] = defaults[field]
            continue
        try:
            if field not in result or isinstance(result[field], str) and not result[field].strip():
                raise ValueError('Unavailable component')
            Assessment.model_validate({field:result[field]})
        except (ValidationError, ValueError):
            result[field] = defaults[field]
            issues.append(field)
    if not isinstance(result.get('summary'), str):
        result['summary'] = ''
    result['issues'] = issues
    return result


def component_notice(assessment):
    fields = [label for field, label in COMPONENTS.items() if field in assessment.get('issues', [])]
    return 'Assessment saved. Unavailable details: ' + ', '.join(fields) + '.' if fields else ''


def jev_component(answers, key):
    try:
        answer, support = answers[key], answers[key+'__evidence']
        value = answer['choice']
        if value not in {'yes','no','unknown'}:
            raise ValueError('Invalid benefit choice')
        confidences = [a.get('confidence',0) for a in (answer,support)]
        if any(type(v) not in {int,float} or not 0 <= v <= 1 for v in confidences):
            raise ValueError('Invalid confidence')
        return BenefitFlag(value=value, confidence=min(confidences),
            evidence=[support['choice']] if support.get('choice') else [],
            reason='Screening interpretation of the cited posting passage; confirm any eligibility conditions.'), False
    except (KeyError, ValueError, TypeError, AttributeError):
        return BenefitFlag(), True
