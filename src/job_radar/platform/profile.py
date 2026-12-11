"""Current CV-backed dashboard profile and section-scoped editing."""
import re
from job_radar.platform.models import Settings

PROFILE_SECTIONS = ('cv', 'target-role', 'experience', 'skills', 'education', 'filtering')
FACT_SECTIONS = {
    'experience': {
        'field': 'background',
        'label': 'Additional experience',
        'max_length': 6000,
        'title_placeholder': 'e.g. JVM & distributed systems',
        'body_placeholder': 'Responsibilities, architecture decisions, scale or projects that your CV leaves out',
    },
    'skills': {
        'field': 'additional_skills',
        'label': 'Additional skills',
        'max_length': 4000,
        'title_placeholder': 'e.g. Kubernetes & Terraform',
        'body_placeholder': 'Hands-on depth, tools, ecosystems or domain knowledge not fully represented in your CV',
    },
    'education': {
        'field': 'education',
        'label': 'Additional education',
        'max_length': 6000,
        'title_placeholder': 'e.g. MSc Computer Science',
        'body_placeholder': 'Degrees, certifications, coursework, research focus or self-directed study beyond your CV',
    },
}
MAX_FACT_ITEMS = 30
PREFERENCE_FIELDS = {
    'profile': ('target_roles',),
    'location': ('country', 'work_preferences'),
    'search': ('search_notes', 'queue_max_age_days', 'queue_fresh_days', 'queue_age_basis', 'source_window_days'),
    'compensation': ('currency', 'salary_min', 'equity_expected'),
    'products': ('product_anti_interests',),
    'weights': ('equity_weight',),
    'cv': (),
    'experience': ('background',),
    'skills': ('additional_skills',),
    'target-role': ('target_roles',),
    'education': ('education',),
    'filtering': ('filtering_notes',),
}
PREFERENCE_PATHS = {'/preferences': 'profile', '/weights': 'weights',
    **{'/preferences/'+section: section for section in ('location', 'search', 'compensation', 'products', *PROFILE_SECTIONS)}}
PROFILE_FIELDS = ('target_roles',)


def parse_facts(text: str) -> list[dict[str, str]]:
    """Parse stored profile text into repeatable Title + Description cards.

    Preserves legacy plain text as a single untitled card so existing profiles
    never lose content.
    """
    raw = (text or '').replace('\r\n', '\n').replace('\r', '\n').strip()
    if not raw:
        return [{'title': '', 'body': ''}]
    matches = list(re.finditer(r'(?m)^##[ \t]+([^\n]*)$', raw))
    if not matches:
        return [{'title': '', 'body': raw}]
    items: list[dict[str, str]] = []
    prefix = raw[:matches[0].start()].strip()
    if prefix:
        items.append({'title': '', 'body': prefix})
    for idx, match in enumerate(matches):
        title = match.group(1).strip()
        end = matches[idx + 1].start() if idx + 1 < len(matches) else len(raw)
        body = raw[match.end():end].strip()
        if title or body:
            items.append({'title': title, 'body': body})
    return items or [{'title': '', 'body': ''}]


def serialize_facts(entries: list[dict[str, str]]) -> str:
    """Serialize repeatable Title + Description cards into clean plain text."""
    blocks = []
    for entry in entries[:MAX_FACT_ITEMS]:
        title = ' '.join(str(entry.get('title', '')).replace('\r', ' ').replace('\n', ' ').split())[:120]
        body = str(entry.get('body', '')).replace('\r\n', '\n').replace('\r', '\n').strip()
        if title and body:
            blocks.append(f'## {title}\n{body}')
        elif title:
            blocks.append(f'## {title}')
        elif body:
            blocks.append(body)
    return '\n\n'.join(blocks)


def facts_from_form(data, field: str) -> list[dict[str, str]]:
    bodies = [str(v) for v in (data.getlist(field) if hasattr(data, 'getlist') else ([data[field]] if field in data else []))]
    titles = [str(v) for v in (data.getlist('fact_title') if hasattr(data, 'getlist') else [])]
    count = min(MAX_FACT_ITEMS, max(len(bodies), len(titles)))
    entries = [
        {'title': titles[i] if i < len(titles) else '', 'body': bodies[i] if i < len(bodies) else ''}
        for i in range(count)
    ]
    return entries or [{'title': '', 'body': ''}]


def edit_facts(data, field: str, action: str) -> list[dict[str, str]]:
    entries = facts_from_form(data, field)
    if action == 'add_fact':
        if len(entries) >= MAX_FACT_ITEMS:
            raise ValueError(f'Keep at most {MAX_FACT_ITEMS} items.')
        entries.append({'title': '', 'body': ''})
        return entries
    if action.startswith('remove_fact:'):
        raw_index = action.split(':', 1)[1]
        if not raw_index.isascii() or not raw_index.isdigit():
            raise ValueError('Choose an item to remove.')
        idx = int(raw_index)
        if 0 <= idx < len(entries):
            entries.pop(idx)
        return entries or [{'title': '', 'body': ''}]
    raise ValueError('Choose a valid action.')


def update_profile(values, data, *, setup=False, fields=PROFILE_FIELDS):
    fact_fields = {cfg['field'] for cfg in FACT_SECTIONS.values()}
    for key in fields:
        if key in fact_fields and (key in data or 'fact_title' in data):
            values[key] = serialize_facts(facts_from_form(data, key))
        elif key in data:
            values[key] = str(data[key]).strip()
    result = Settings.model_validate(values)
    if 'target_roles' in fields and 'target_roles' in data and len(result.target_roles.strip()) < 3:
        raise ValueError('Describe the roles or work you want next.')
    if setup and not ready(result):
        raise ValueError('Upload a CV and describe the roles you want before continuing.')
    return result


def ready(settings):
    return settings.cv_context is not None and len(settings.target_roles.strip()) >= 3


def needs_cv(settings):
    return not ready(settings)
