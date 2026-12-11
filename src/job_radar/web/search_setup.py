"""Read-only descriptions of the saved collection plan, never an editor draft."""
from job_radar.platform import discovery, search_preferences
from job_radar.platform.locations import COUNTRIES, MODES
from job_radar.platform.models import Settings
from job_radar.platform.search_preferences import SearchPreferences


def names(values, catalog):
    return ', '.join(catalog.get(value, value) for value in values)


def places(values):
    return '; '.join(values[:3]) + (f'; +{len(values)-3} more' if len(values)>3 else '')


def current_search(settings, usefulness=None):
    result={'roles':[],'paused':[],'locations':[]}
    entries=discovery.role_searches(settings.searches)
    for entry in entries:
        languages=settings.search_preferences.languages
        employment=settings.search_preferences.employment_types
        duration=settings.search_preferences.contract_duration
        details=[{'title':'Job titles','title,description':'Titles and descriptions',
                  'title,company,description,location':'All searchable text'}[entry.fields]]
        if employment:details.append(names(employment,search_preferences.EMPLOYMENT))
        if duration != 'any':details.append(search_preferences.CONTRACT_DURATION_LABELS[duration])
        if languages:details.append(names(languages,search_preferences.LANGUAGES))
        if entry.seniority:
            details.append('Seniority: '+', '.join(s.replace('_',' ').capitalize() for s in entry.seniority)+(' + unspecified' if entry.include_unspecified else ''))
        if entry.categories:details.append('Categories: '+', '.join(c.replace('_',' ').capitalize() for c in entry.categories))
        stats = usefulness.get(discovery.role_identity(entry)) if usefulness is not None else None
        result['roles' if entry.enabled else 'paused'].append({'name':entry.name,'details':' · '.join(details),'usefulness':stats})
    setup=settings.location_setup
    shared_office=(setup.hybrid.enabled and setup.onsite.enabled and
        setup.hybrid.anywhere==setup.onsite.anywhere and setup.hybrid.places==setup.onsite.places)
    for mode,title in MODES.items():
        arrangement=getattr(setup,mode)
        if not arrangement.enabled:continue
        if shared_office and mode=='onsite':continue
        if shared_office and mode=='hybrid':title='Hybrid or office'
        if mode=='remote':
            text='From '+places([d.place().label() for d in setup.destinations if 'remote' in d.modes])
        else:text=places([p.label() for p in arrangement.places]) if not arrangement.anywhere else 'Worldwide'
        result['locations'].append({'name':title,'value':text})
    if setup.remote.enabled and setup.remote_excluded_countries:
        result['locations'].append({'name':'Remote exclusions','value':places([COUNTRIES.get(c,c) for c in setup.remote_excluded_countries])})
    return result


def customization_values(settings):
    """Comparable private values only; never expose CV ciphertext or credentials."""
    locations = settings.location_setup.model_dump()
    locations['destinations'] = sorted(locations['destinations'], key=lambda d: (d['country'], d['city'], d['modes']))
    locations['remote_excluded_countries'] = sorted(locations['remote_excluded_countries'])
    return {
        'cv': settings.cv_context.text_hash if settings.cv_context else None,
        'target-role': settings.target_roles,
        'location': locations | {'country': settings.country, 'notes': settings.work_preferences.strip()},
        'experience': settings.background, 'skills': settings.additional_skills,
        'education': settings.education, 'search': settings.search_preferences.model_dump(),
        'posting-age': (settings.queue_max_age_days, settings.queue_fresh_days),
        'search-notes': settings.search_notes, 'filtering': settings.filtering_notes.strip(),
        'compensation': (settings.salary_min, settings.currency, settings.equity_expected),
        'products': (settings.product_anti_interests.strip(),),
        'weights': (sorted((c.id, c.weight) for c in settings.criteria if c.kind == 'rating'), settings.equity_weight),
        'criteria': sorted((c.model_dump(exclude={'weight'}) for c in settings.criteria), key=lambda c: c['id']),
    }


def customization_checklist(settings, generated, *, has_key, budget_available, setup_complete=True):
    """Read-only readiness and diffs against the latest usable generation snapshot."""
    current = customization_values(settings)
    previous = customization_values(Settings.model_validate_json(generated['settings_json'])) if generated else None
    defaults = customization_values(Settings())

    def row(ident, title, url, complete, *, detail='', compare=True, empty='Not added', filled='Ready'):
        if isinstance(complete, str):
            complete = bool(complete.strip())
        return {'id': ident, 'title': title, 'url': url, 'complete': bool(complete), 'detail': detail,
                'state': filled if complete else empty,
                'change': ('Changed' if current[ident] != previous[ident] else 'Unchanged') if previous and compare else None}

    location_summary = current_search(settings)['locations']
    required = [
        row('cv', 'CV', '/preferences/cv', current['cv'], empty='Missing'),
        row('target-role', 'Target role', '/preferences/target-role', len(current['target-role'].strip()) >= 3, empty='Missing'),
        row('location', 'Location preferences', '/preferences/location', True,
            detail='; '.join(p['name'] + ': ' + p['value'] for p in location_summary) + '. Used on the next run.'),
        row('connection', 'Anthropic API key', '/connections?section=keys', has_key, compare=False, empty='Missing', filled='Saved'),
        row('budget', 'AI budget', '/budget', budget_available, compare=False, empty='Unavailable'),
    ]
    optional = [
        row('experience', 'Additional experience', '/preferences/experience', current['experience']),
        row('skills', 'Additional skills', '/preferences/skills', current['skills']),
        row('education', 'Additional education', '/preferences/education', current['education']),
        row('search', 'Search preferences', '/preferences/search', settings.search_preferences != SearchPreferences(),
            detail='All employment types · all posting languages (no filter; CV used in review) · balanced breadth.' if settings.search_preferences == SearchPreferences() else '', empty='Using defaults'),
        row('search-notes', 'Search notes', '/preferences/search', current['search-notes']),
        row('posting-age', 'Posting age limit', '/preferences/search#posting-age', current['posting-age'] != defaults['posting-age'],
            detail=f'Collect postings up to {settings.queue_max_age_days} days old; prioritize the first {settings.queue_fresh_days} days.', empty='Using defaults'),
    ]
    matching = [
        row('filtering', 'Filtering notes', '/preferences/filtering', current['filtering']),
        row('compensation', 'Compensation', '/preferences/compensation', settings.salary_min > 0 or settings.equity_expected, empty='No target'),
        row('products', 'Product preferences', '/preferences/products', any(current['products'])),
        row('weights', 'Ranking weights', '/weights', current['weights'] != defaults['weights'], empty='Using defaults'),
        row('criteria', 'Evaluation criteria', '/criteria', current['criteria'] != defaults['criteria'], empty='Using defaults'),
    ]
    complete = sum(r['complete'] for r in required)
    return {'required': required, 'optional': optional, 'matching': matching, 'complete': complete,
            'ready': complete == len(required) and setup_complete, 'profile_save_required': not setup_complete and complete == len(required), 'generated_at': generated['created_at'] if generated else None}
