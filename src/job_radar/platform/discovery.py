"""Personal source searches; collection choices never become AI ranking criteria."""
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from job_radar.config import SearchConfig
from job_radar.platform.security import digest
from job_radar.platform.search_preferences import country_codes, city_names, language_codes

LEVELS = ('intern', 'junior', 'middle', 'senior', 'lead', 'staff', 'principal', 'c_level')
REGIONS = ('global', 'north_america', 'latam', 'eu', 'uk', 'mena', 'africa', 'apac', 'cis', 'none')
SEARCH_REQUIRED = 'Choose a search in Search setup before collecting positions.'
STARTERS = {
    'backend': ('Backend engineering', 'Server-side applications and services.',
                ('backend engineer', 'backend developer', 'Backendentwickler', 'Softwareentwickler Backend')),
    'frontend': ('Frontend engineering', 'Web interfaces and frontend applications.',
                 ('frontend engineer', 'frontend developer', 'front-end developer', 'Frontendentwickler')),
    'platform': ('Platform & reliability', 'Infrastructure, cloud platforms and reliability.',
                 ('platform engineer', 'site reliability engineer', 'DevOps engineer', 'cloud engineer')),
    'data': ('Data & AI', 'Data engineering, analytics and applied machine learning.',
             ('data engineer', 'data analyst', 'data scientist', 'machine learning engineer', 'analytics engineer')),
    'security': ('Security', 'Security engineering, analysis and operations.',
                 ('security engineer', 'security analyst', 'IT security specialist', 'cybersecurity analyst')),
    'design': ('Design & research', 'Product interfaces and user research.',
               ('UX designer', 'UI designer', 'product designer', 'user researcher')),
    'product': ('Product & projects', 'Product ownership and project delivery.',
                ('product manager', 'product owner', 'project manager', 'Projektmanager')),
    'clinical': ('Clinical research', 'Study coordination and clinical research support.',
                 ('study coordinator', 'clinical research coordinator', 'study nurse', 'Studienassistent', 'Studienkoordinator')),
    'operations': ('Business & operations', 'Business, supply-chain and operational analysis.',
                   ('business analyst', 'operations analyst', 'supply chain analyst', 'inventory analyst')),
    'commercial': ('Sales & customer success', 'Sales, account development and customer success.',
                   ('account executive', 'sales engineer', 'customer success manager', 'business development manager')),
}
PRESETS = {key: value[0] for key, value in STARTERS.items()} | {'custom': 'Start from scratch'}


class DiscoverySearch(BaseModel):
    model_config = ConfigDict(extra='forbid')
    name: str = Field(min_length=1, max_length=80)
    enabled: bool = True
    query: str = Field(min_length=1, max_length=600)
    fields: Literal['title', 'title,description', 'title,company,description,location'] = 'title'
    geography: Literal['country', 'countries', 'cities', 'region', 'anywhere', 'places'] = 'country'
    country: str = Field(default='DE', pattern=r'^[A-Z]{2}$')
    region: Literal['global','north_america','latam','eu','uk','mena','africa','apac','cis','none'] = 'eu'
    seniority: list[Literal['intern','junior','middle','senior','lead','staff','principal','c_level']] = Field(default_factory=list, max_length=8)
    include_unspecified: bool = True
    work_mode: list[Literal['remote','hybrid','onsite']] = Field(default_factory=list, max_length=3)
    categories: list[str] = Field(default_factory=list, max_length=15)
    countries: list[str] = Field(default_factory=list, max_length=50)
    cities: list[str] = Field(default_factory=list, max_length=50)
    regions: list[str] = Field(default_factory=list, max_length=9)
    employment_types: list[Literal['full_time','part_time','contract','internship']] = Field(default_factory=list, max_length=4)
    posting_languages: list[str] = Field(default_factory=list, max_length=20)

    @field_validator('countries')
    @classmethod
    def valid_countries(cls, values):
        return country_codes(values)

    @field_validator('cities')
    @classmethod
    def valid_cities(cls, values):
        return city_names(values)

    @field_validator('posting_languages')
    @classmethod
    def valid_languages(cls, values):
        return language_codes(values)

    @model_validator(mode='after')
    def valid(self):
        import re
        if not self.name.strip() or not self.query.strip() or any(ord(c)<32 for c in self.query) or len(self.query.split(' OR '))>5:
            raise ValueError('Give each search a name and query with at most five OR alternatives.')
        if any(not re.fullmatch(r'[a-z][a-z0-9_]{0,49}', c) for c in self.categories):
            raise ValueError('Categories must be source facet slugs, separated by commas.')
        if self.geography=='countries' and not self.countries:raise ValueError('Enter at least one country.')
        if self.geography=='cities' and not self.cities:raise ValueError('Enter at least one city.')
        if not set(self.regions)<=set(REGIONS) or len(set(self.regions))!=len(self.regions):raise ValueError('Choose valid, distinct regions.')
        if self.geography=='places' and not (self.countries or self.cities or self.regions):raise ValueError('Choose locations for this search.')
        for values in (self.seniority,self.work_mode,self.categories,self.employment_types):
            if len(set(values))!=len(values):raise ValueError('Remove duplicate filters.')
        return self


def preset(name, country='DE'):
    if name not in PRESETS:raise ValueError('Choose an available preset.')
    if name=='custom':return [DiscoverySearch(name='My search',query='engineer',country=country)]
    query = ' OR '.join('"'+term+'"' if ' ' in term else term for term in STARTERS[name][2])
    base=dict(name=PRESETS[name],query=query,country=country,geography='anywhere')
    return [DiscoverySearch(**base)]


def starter_searches(values, country='DE'):
    if not 1 <= len(values) <= 10 or len(set(values)) != len(values) or not set(values) <= STARTERS.keys():
        raise ValueError('Choose between 1 and 10 different starter presets.')
    return [search for key in values for search in preset(key, country)]


def params(search, config):
    result={'q':search.query,'q_fields':search.fields,'description_format':'html',
            'open_within_days':config.open_within_days,'sort':'created_at','order':'desc'}
    if search.geography=='country':result['countries']=search.country
    elif search.geography=='countries':result['countries']=','.join(search.countries)
    elif search.geography=='cities':result['cities']=','.join(search.cities)
    elif search.geography=='region':result['regions']=search.region
    elif search.geography=='places':
        if search.countries:result['countries']=','.join(search.countries)
        if search.cities:result['cities']=','.join(search.cities)
        if search.regions:result['regions']=','.join(search.regions)
    if search.seniority:
        result['seniority']=','.join(search.seniority)
        result['seniority_include_unspecified']=str(search.include_unspecified).lower()
    if search.work_mode:result['work_mode']=','.join(search.work_mode)
    if search.categories:result['category']=','.join(search.categories)
    if search.employment_types:result['employment_type']=','.join(search.employment_types)
    if search.posting_languages:result['posting_language']=','.join(search.posting_languages)
    return result


def identity(search):
    """New empty fields must not rename existing personal source segments."""
    value=search.model_dump(exclude={'name','enabled'})
    for key in ('countries','cities','regions','employment_types','posting_languages'):
        if not value[key]:value.pop(key)
    return value


def role_searches(searches):
    """Strip only geography/attendance; deduplicate old expanded role copies."""
    from .models import fingerprint
    result=[]; seen={}
    for search in searches:
        role=search.model_copy(update={'geography':'anywhere','countries':[],'cities':[],'regions':[],
            'region':'eu','country':'DE','work_mode':[]})
        key=fingerprint(identity(role))
        if key not in seen:seen[key]=len(result);result.append(role)
        else:result[seen[key]].enabled=result[seen[key]].enabled or role.enabled
    return result


def effective_searches(settings, searches=None):
    entries=searches if searches is not None else settings.searches
    entries = [
        search.model_copy(update={
            'posting_languages': settings.search_preferences.languages,
            'employment_types': settings.search_preferences.employment_types,
        })
        for search in entries
    ]
    result=[]
    for role in role_searches(entries):
        for group in settings.location_setup.groups():
            places=group['choice']
            result.append(role.model_copy(update={'geography':'anywhere' if places.anywhere else 'places',
                'country':settings.country,'work_mode':group['modes'],
                'countries':[p.value for p in places.places if p.kind=='country'],
                'cities':city_names([p.value for p in places.places if p.kind=='city'])}))
    if len(result)>30:raise ValueError('Keep up to ten role queries and three working arrangements.')
    return result


def role_identity(search):
    from .models import fingerprint
    role = search.model_copy(update={'geography': 'anywhere', 'countries': [], 'cities': [], 'regions': [],
        'region': 'eu', 'country': 'DE', 'work_mode': []})
    return fingerprint(identity(role))


def segment_id(user_id, search):
    from .models import fingerprint
    return 'P' + digest(user_id)[:20] + '-' + fingerprint(identity(search))[:20]


def _summarize_usefulness(job_ids, outcomes):
    discovered = len(job_ids)
    matches = sum(1 for jid in job_ids if outcomes.get(jid) == 'match')
    review = sum(1 for jid in job_ids if outcomes.get(jid) == 'review')
    mismatches = sum(1 for jid in job_ids if outcomes.get(jid) == 'mismatch')
    evaluated = matches + review + mismatches
    useful = matches + review
    useful_rate = (useful / evaluated) if evaluated else None
    useful_pct = round(useful_rate * 100) if useful_rate is not None else None
    low_yield = evaluated >= 10 and useful_rate is not None and useful_rate < 0.25
    quality_weight = 0.5 if evaluated < 5 else (0.0 if low_yield else max(0.15, (matches + 0.5 * review) / evaluated))
    if evaluated == 0:
        label, tone = 'No evaluations yet', 'tone-neutral'
    elif evaluated < 5:
        label, tone = f'{useful_pct}% useful ({evaluated} evaluated)', 'tone-neutral'
    elif low_yield:
        label, tone = f'{useful_pct}% useful · low yield', 'tone-negative'
    elif useful_rate >= 0.5:
        label, tone = f'{useful_pct}% useful', 'tone-positive'
    else:
        label, tone = f'{useful_pct}% useful', 'tone-review'
    if evaluated:
        breakdown = (
            f"{matches} match{'es' if matches != 1 else ''} · "
            f"{review} review · "
            f"{mismatches} mismatch{'es' if mismatches != 1 else ''} · "
            f"{discovered} discovered"
        )
    elif discovered:
        breakdown = f'{discovered} discovered · not evaluated yet'
    else:
        breakdown = ''
    return {
        'discovered': discovered,
        'evaluated': evaluated,
        'matches': matches,
        'review': review,
        'mismatches': mismatches,
        'useful': useful,
        'useful_rate': useful_rate,
        'useful_pct': useful_pct,
        'low_yield': low_yield,
        'quality_weight': quality_weight,
        'label': label,
        'tone': tone,
        'breakdown': breakdown,
    }


def _owner_job_outcomes(store, user_id, settings):
    """Owner-scoped historical outcomes per job_id for query usefulness & quota redistribution."""
    import json
    from .models import score
    by_segment = {}
    for row in store.db.execute(
        'SELECT m.search_id, m.job_id FROM job_search_matches m JOIN searches s ON s.id=m.search_id WHERE s.owner_id=?',
        (user_id,),
    ):
        by_segment.setdefault(row['search_id'], set()).add(row['job_id'])
    if not by_segment:
        return by_segment, {}
    decisions = {}
    for row in store.db.execute('SELECT job_id, state, overrides_json FROM user_jobs WHERE user_id=?', (user_id,)):
        decisions[row['job_id']] = (row['state'], json.loads(row['overrides_json'] or '{}'))
    tracked = {
        row[0] for row in store.db.execute(
            'SELECT DISTINCT job_id FROM applications WHERE user_id=? AND job_id IS NOT NULL', (user_id,)
        )
    }
    latest_evals = {}
    for row in store.db.execute(
        '''SELECT e.job_id, e.result_json FROM evaluations e
           WHERE e.user_id=? AND e.id=(SELECT MAX(e2.id) FROM evaluations e2 WHERE e2.user_id=e.user_id AND e2.job_id=e.job_id)''',
        (user_id,),
    ):
        latest_evals[row['job_id']] = row['result_json']
    outcomes = {}
    all_job_ids = set().union(*by_segment.values())
    for jid in all_job_ids:
        state, overrides = decisions.get(jid, ('new', {}))
        if state in ('want_to_apply', 'applied') or jid in tracked:
            outcomes[jid] = 'match'
        elif state == 'ignore':
            outcomes[jid] = 'mismatch'
        elif jid in latest_evals:
            try:
                assessment = json.loads(latest_evals[jid])
            except ValueError:
                continue
            status = score(assessment, settings, overrides)['status']
            outcomes[jid] = 'match' if status == 'match' else 'review' if status == 'review' else 'mismatch'
    return by_segment, outcomes


def segment_usefulness(store, user_id, settings):
    """Historical usefulness metrics per owner-scoped search segment ID."""
    by_segment, outcomes = _owner_job_outcomes(store, user_id, settings)
    return {sid: _summarize_usefulness(jids, outcomes) for sid, jids in by_segment.items()}


def role_usefulness(store, user_id, settings):
    """Historical usefulness aggregated per role query across its active location/work-mode variants."""
    by_segment, outcomes = _owner_job_outcomes(store, user_id, settings)
    by_role = {}
    for search in effective_searches(settings):
        rkey = role_identity(search)
        sid = segment_id(user_id, search)
        by_role.setdefault(rkey, set()).update(by_segment.get(sid, ()))
    return {rkey: _summarize_usefulness(jids, outcomes) for rkey, jids in by_role.items()}


# A one-time collection sweep reads each query to the end of the source's result window
# (freehire pages at most 10,000 results), newest first.
SWEEP_LIMIT = 10000


def source_window(settings):
    """Days of source indexing to search; defaults to the automatic age limit."""
    return settings.source_window_days or settings.queue_max_age_days


def collect(store, source, settings, user_id, cancelled, *, run_id=None):
    """Use the proven ingestion transaction/protocol, with opaque owner-scoped IDs."""
    from job_radar.config import Profile
    from job_radar.ingestion.pipeline import ingest
    from job_radar.platform.queue import plan_queue
    searches=[]
    for search in effective_searches(settings):
        if not search.enabled:continue
        searches.append(PersonalSegment(id=segment_id(user_id, search),name=search.name,search=search))
    sweep = settings.collection_sweep
    config=PersonalConfig(searches=searches,open_within_days=source_window(settings),
                        max_records_per_search=SWEEP_LIMIT if sweep else settings.collection_limit,
                        page_size=100 if sweep else PersonalConfig.model_fields['page_size'].default)
    redistribute = bool(settings.redistribute_collection_quota and len(searches) > 1 and not sweep)
    quality = segment_usefulness(store, user_id, settings) if redistribute else None
    def pending_needed():
        plan = plan_queue(store, user_id, settings, run_id=run_id)
        ready = sum(1 for item in plan.items if not item.complete and not item.queue['deferred'])
        return max(0, settings.max_jobs - ready)
    return ingest(store,source,config,Profile(),discovery_country=settings.country,
                  cancelled=cancelled,owner_id=user_id,cursor_owner=user_id,app_run_id=run_id,classify_jobs=False,
                  redistribute=redistribute,segment_quality=quality,pending_needed=pending_needed if redistribute else None,
                  sweep=sweep)


class PersonalSegment(BaseModel):
    id: str
    name: str
    search: DiscoverySearch
    max_records: int | None = None

    @property
    def geography(self):return self.search.geography

    @property
    def queries(self):return [self.search.query]


class PersonalConfig(SearchConfig):
    searches: list[PersonalSegment]


def owned_jobs_cte(name='owned_jobs'):
    """Materialize one owner's visible job IDs via indexed UNION instead of scanning global jobs."""
    return f'''WITH {name}(job_id) AS (
        SELECT job_id FROM user_discoveries WHERE user_id=?
        UNION SELECT job_id FROM user_jobs WHERE user_id=?
        UNION SELECT job_id FROM evaluations WHERE user_id=?
        UNION SELECT job_id FROM ai_attempts WHERE user_id=?
        UNION SELECT job_id FROM applications WHERE user_id=? AND job_id IS NOT NULL
        UNION SELECT rr.job_id FROM run_results rr JOIN app_runs ar ON ar.id=rr.run_id WHERE ar.user_id=?
    ) '''


def scope(alias='j'):
    """Keep discovered positions and all position-specific private work visible."""
    return f'''(EXISTS (SELECT 1 FROM user_discoveries ud WHERE ud.user_id=? AND ud.job_id={alias}.id)
        OR EXISTS (SELECT 1 FROM user_jobs uj WHERE uj.user_id=? AND uj.job_id={alias}.id)
        OR EXISTS (SELECT 1 FROM evaluations ev WHERE ev.user_id=? AND ev.job_id={alias}.id)
        OR EXISTS (SELECT 1 FROM ai_attempts at WHERE at.user_id=? AND at.job_id={alias}.id)
        OR EXISTS (SELECT 1 FROM applications ap WHERE ap.user_id=? AND ap.job_id={alias}.id)
        OR EXISTS (SELECT 1 FROM run_results rr JOIN app_runs ar ON ar.id=rr.run_id
                   WHERE ar.user_id=? AND rr.job_id={alias}.id))'''


def in_scope(store, user_id, job_id):
    return bool(store.db.execute('SELECT 1 FROM jobs j WHERE j.id=? AND ' + scope('j'), (job_id,) + (user_id,) * 6).fetchone())
