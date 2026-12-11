import hashlib
import json
from typing import Literal
from zoneinfo import available_timezones

from pydantic import BaseModel, ConfigDict, Field, StrictFloat, ValidationInfo, field_validator, model_validator
from job_radar.platform.providers import (
    DEFAULT_SCREENING_MODEL, DEFAULT_TEXT_MODEL, SCREENING_MODELS, SEARCH_MODELS, TEXT_MODELS,
)
from job_radar.platform.discovery import DiscoverySearch
from job_radar.platform.search_preferences import SearchPreferences, filtering_context
from job_radar.platform.cv_contract import CVSnapshot
from job_radar.platform.locations import WorkLocations

DEFAULT_TIMEZONE = "Europe/Berlin"
_ALL_TIMEZONES = frozenset(available_timezones())
TIMEZONES = tuple(sorted(tz for tz in _ALL_TIMEZONES if tz == "UTC" or ("/" in tz and not tz.startswith(("Etc/", "posix/", "right/")))))


def valid_timezone(value: str | None) -> str:
    tz = str(value or "").strip()
    if tz not in _ALL_TIMEZONES:
        raise ValueError("Choose a valid IANA timezone.")
    return tz


def normalize_timezone(value: str | None, default: str = DEFAULT_TIMEZONE) -> str:
    tz = str(value or "").strip()
    return tz if tz in _ALL_TIMEZONES else default

PROFILE_ROLE_INSTRUCTIONS = "Compare the advertised responsibilities, scope and requirements with the candidate's target_roles and experience. Respect their stated expectations and exclusions. Never infer suitability from years of experience or a standardized career ladder. Unclear or conflicting scope stays unknown."
LEGACY_LOCATION_INSTRUCTIONS = "Compare advertised permitted work locations and mandatory attendance against any selected destination and one of its enabled work modes. Remote means physically working from that destination. Selecting a destination means willingness to work there, including moving for hybrid/office work. Current residence does not limit other destinations. Do not assess relocation or visa sponsorship, or demand work-authorization evidence. Missing or conflicting work-location/attendance evidence stays unknown."
SIMPLE_LOCATION_INSTRUCTIONS = "Compare advertised permitted work locations and mandatory attendance against every selected destination and its enabled work modes (remote, hybrid, onsite). Remote means physically working from that destination. Selecting a destination means willingness to work there, including moving for hybrid/office work; current residence does not limit other destinations. Do not assess immigration, visa sponsorship, legal work authorization, relocation willingness or benefits. Return met when the posting explicitly permits at least one selected destination and enabled mode (including explicit worldwide/anywhere remote, or a covering region such as EU/Europe/EMEA containing a selected destination unless excluded). Return unmet when mandatory hybrid/office attendance contradicts every selected destination and enabled mode, OR when remote work is explicitly restricted to countries, states or regions that exclude every selected remote destination (for example, 'Remote - South Africa' or 'US only' when Germany is the only remote destination); a foreign work-country restriction is unmet even if that country is not listed in remote_excluded_countries, and must never be softened into unknown. Return unknown when permitted work locations or attendance are omitted, vague or conflicting — bare 'remote' or 'fully remote' with no stated country, region or explicit worldwide/anywhere permission is unknown, never met."

LEGACY_LANGUAGE_INSTRUCTIONS = "Compare only explicit mandatory human-language requirements with the candidate's selected working languages and explicit CV/additions. Posting language, nationality and residence do not establish ability. Optional languages do not disqualify. If the complete supplied posting states no mandatory human-language requirement, return not_applicable. If a mandatory language or proficiency is not established by candidate evidence, return unknown for human confirmation, never unmet solely for an omission. Do not invent proficiency grades. Keep language uncertainty separate from location and role fit; it must not skip the brief or automatically exclude a position."
LANGUAGE_INSTRUCTIONS = "Compare only explicit mandatory human-language requirements with the candidate's selected working_languages and explicit CV/additions. Posting language, nationality and residence do not establish language ability. Optional or nice-to-have languages never disqualify. If the complete supplied posting states no mandatory human-language requirement, return not_applicable. When working_languages is non-empty, treat working_languages (together with explicit CV/additions) as the candidate's complete set of working languages: return met when all mandatory languages are covered, unmet when a mandatory language is absent from both working_languages and explicit CV/additions, and unknown only when the requirement itself or a required proficiency tier for a listed language is genuinely unclear. When working_languages is empty, return unknown rather than unmet if a mandatory language is simply omitted from the CV. Do not invent proficiency grades."
EDUCATION_INSTRUCTIONS = "Compare explicit mandatory education requirements with the supplied CV and additional education. Honor stated equivalent professional experience and alternatives. If the complete supplied posting states no mandatory education requirement, return not_applicable. A satisfied stated alternative is met; an explicit mandatory credential contradicted by candidate evidence is unmet. If a stated requirement or the relevant candidate qualification is unclear, return unknown. CV omissions do not prove lack of qualifications. Focus and interests are not credentials; never infer ability, seniority or institutional prestige."
EMPLOYMENT_INSTRUCTIONS = "Compare the advertised employment type and contract duration (from title, posting body and p0.employment_type) against the candidate's selected employment_types and contract_duration preferences. Fixed-term, temporary, parental-cover, freelance, B2B or time-limited contracts (e.g. '1 Year Contract', '12-month FTC', 'befristet') are limited duration even when also described as full-time (40h/week). Return unmet when the posting explicitly conflicts with selected employment_types (e.g. part-time, internship, working student or contractor when excluded) OR conflicts with contract_duration (e.g. limited-duration/fixed-term/contract when unlimited duration is required, or permanent/unlimited when limited duration is required). Return met when the posting explicitly satisfies all active employment_types and contract_duration preferences. For a complete supplied posting with no conflicting cue, return not_applicable when duration/employment type is simply unstated and either unlimited duration is requested or full_time is among selected employment_types; otherwise return unknown when unclear or conflicting."

LEGACY_PRODUCT_CATEGORY_OPTIONS = ["developer tools", "B2B SaaS", "fintech", "consumer", "infrastructure", "healthcare", "education", "commerce", "industrial", "energy", "public services", "professional services", "other"]
PRODUCT_CATEGORY_OPTIONS = ["developer tools", "B2B SaaS", "fintech", "crypto / web3", "consumer", "infrastructure", "healthcare", "education", "commerce", "industrial", "energy", "public services", "professional services", "other"]
PRODUCT_CAUTION_THRESHOLD = 0.75


def neutral_requirement(c, settings):
    # Only the exact built-in optional/dormant-safe checks permit this neutral result.
    return c.kind == 'requirement' and (
        (c.id, c.instructions) in {
            ('language_fit', LANGUAGE_INSTRUCTIONS),
            ('education_fit', EDUCATION_INSTRUCTIONS),
            ('employment_fit', EMPLOYMENT_INSTRUCTIONS),
        })


def dormant_criterion(c, settings):
    """Built-in employment/duration check stays dormant until a preference is set."""
    if c.id == 'employment_fit' and c.kind == 'requirement' and c.instructions == EMPLOYMENT_INSTRUCTIONS:
        return not settings.search_preferences.employment_types and settings.search_preferences.contract_duration == 'any'
    return False


def derived_criterion(criterion):
    """The built-in salary target rating has always been computed locally."""
    return criterion.id == 'compensation_fit' and criterion.kind == 'rating'


def fingerprint(value) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


class Criterion(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    id: str = Field(pattern=r"^[a-z][a-z0-9_]{1,39}$")
    name: str = Field(min_length=1, max_length=80)
    kind: Literal["requirement", "rating", "label"]
    instructions: str = Field(min_length=10, max_length=2000)
    enabled: bool = True
    weight: float = Field(default=1, ge=0, le=100)
    options: list[str] = Field(default_factory=list, max_length=15)
    low: str = Field(default="Evidence of poor fit", max_length=500)
    middle: str = Field(default="Evidence of adequate fit", max_length=500)
    high: str = Field(default="Evidence of excellent fit", max_length=500)

    @model_validator(mode="after")
    def label_options(self):
        if self.kind == "label" and (not self.options or len(set(self.options)) != len(self.options)):
            raise ValueError("Labels need distinct options")
        if any(len(x) > 80 or not x.strip() or x == "unknown" for x in self.options):
            raise ValueError("Invalid label option")
        return self


def default_criteria() -> list[Criterion]:
    items = [
        dict(id="location", name="Location fit", kind="requirement", instructions=SIMPLE_LOCATION_INSTRUCTIONS),
        dict(id="engineering_role", name="Role fit", kind="requirement", instructions=PROFILE_ROLE_INSTRUCTIONS),
        dict(id="technical_fit", name="Technical fit", kind="rating", weight=4, low="Concrete core responsibilities and technologies conflict with the candidate experience and stated expectations.", middle="Some relevant experience or transferable skills support the advertised work; material gaps remain.", high="Strong concrete overlap in advertised responsibilities and technologies, including relevant transferable skills; ignore workplace promises.", instructions="Compare the advertised technical stack and concrete engineering responsibilities against the candidate background. These are unverified employer claims, not established workplace facts. Unfamiliar languages are not automatic exclusions. Generic promises about growth, learning, mentorship, team quality or culture must never improve this score."),
        dict(id="compensation_fit", name="Salary target fit", kind="rating", weight=2, instructions="Check whether the minimum base salary target is inside or below the disclosed annual base pay bracket, converting major foreign currencies approximately when an explicit currency is stated. The upper bound reaching the target is sufficient; the lower bound need not reach it. Reaching the target scores 10, a known upper bound below it scores 0, otherwise unknown. Keep bonuses and equity separate; never estimate missing pay."),
        dict(id="specialization", name="Type of work", kind="label", options=["backend", "frontend", "fullstack", "mobile", "platform", "distributed systems", "data", "AI/ML", "security", "quality engineering", "design", "product", "management", "other"], instructions="Identify the primary type of work from advertised responsibilities, without assuming a software engineering role. Use other for a clearly described type outside the available options; missing or conflicting responsibilities stay unknown."),
        dict(id="product_category", name="Product category", kind="label", options=PRODUCT_CATEGORY_OPTIONS, instructions="Identify the product category if the supplied text establishes what the company builds."),
        dict(id="work_mode", name="Work mode", kind="label", options=["remote", "hybrid", "onsite"], instructions="Identify actual mandatory attendance requirements. Explicit hybrid/office requirements override a remote source tag."),
        dict(id="education_fit", name="Education requirements", kind="requirement", enabled=False, instructions=EDUCATION_INSTRUCTIONS),
        dict(id="language_fit", name="Language requirements", kind="requirement", instructions=LANGUAGE_INSTRUCTIONS),
        dict(id="employment_fit", name="Employment & duration fit", kind="requirement", instructions=EMPLOYMENT_INSTRUCTIONS),
    ]
    return [Criterion(**x) for x in items]


class Settings(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    snapshot_version: Literal[1] = 1
    background: str = Field(default='', max_length=6000)
    additional_skills: str = Field(default='', max_length=4000)
    cv_context: CVSnapshot | None = None
    target_roles: str = Field(default="", max_length=2000)
    work_preferences: str = Field(default="", max_length=2000)
    filtering_notes: str = Field(default="", max_length=2000)
    search_notes: str = Field(default="", max_length=2000)
    search_preferences: SearchPreferences = Field(default_factory=SearchPreferences)
    location_setup: WorkLocations = Field(default_factory=lambda: WorkLocations(destinations=[{'country':'DE','modes':['remote']}]))
    education: str = Field(default="", max_length=6000)
    country: str = Field(default="DE", pattern=r"^[A-Z]{2}$")
    timezone: str = Field(default=DEFAULT_TIMEZONE, max_length=64)
    salary_min: int = Field(default=0, ge=0, le=10000000)
    currency: str = Field(default="EUR", pattern=r"^[A-Z]{3}$")
    product_interests: str = Field(default="", max_length=3000)
    product_anti_interests: str = Field(default="", max_length=3000)
    equity_expected: bool = False
    equity_weight: float = Field(default=1, ge=0, le=100)
    criteria: list[Criterion] = Field(default_factory=default_criteria, max_length=30)
    screening: Literal["rules", "jev", "llm"] = "jev"
    summaries: bool = True
    # Claude model for full assessments and briefs.
    ai_model: str = DEFAULT_TEXT_MODEL
    ai_effort: Literal["low", "medium", "high"] = "low"
    # Frozen generation intents only; ordinary account forms never set this.
    # None means the reviewed default search-generation model.
    search_generation_model: str | None = None
    # Claude model for the preliminary multiple-choice rubric screening.
    screening_model: str = DEFAULT_SCREENING_MODEL
    run_budget: float = Field(default=2, ge=0, le=100)
    monthly_budget: float = Field(default=20, ge=0, le=1000)
    max_jobs: int = Field(default=30, ge=1, le=500)
    collection_limit: int = Field(default=10, ge=1, le=100)
    redistribute_collection_quota: bool = True
    # Skip automatic review when source tags list only places outside every destination.
    location_prefilter: bool = True
    searches: list[DiscoverySearch] = Field(default_factory=list, max_length=10)
    queue_fresh_days: int = Field(default=14, ge=1, le=365)
    queue_max_age_days: int = Field(default=60, ge=1, le=365)
    # "discovered" ages postings from when Job Radar first stored them, so a long-open
    # posting counts as new when it is first found; "posted" keeps the source date.
    queue_age_basis: Literal["posted", "discovered"] = "posted"
    # Source search window (freehire open_within_days); 0 follows queue_max_age_days.
    source_window_days: int = Field(default=0, ge=0, le=365)
    # Frozen collect-run intent only; account forms never set this.
    collection_sweep: bool = False
    queue_backlog_percent: int = Field(default=20, ge=0, le=100)
    reject_threshold: float = Field(default=.85, ge=.5, le=1)
    auto_reject: bool = True
    notifications_configured: bool = False
    email_enabled: bool = False
    telegram_mode: Literal["managed", "custom"] | None = None
    telegram_enabled: bool = False
    telegram_chat: str = Field(default="", pattern=r"^-?\d{0,20}$")
    telegram_commands_enabled: bool = False
    telegram_command_user: str = Field(default="", pattern=r"^(?:[1-9]\d{0,19})?$")
    notification_min: float = Field(default=7, ge=0, le=10)
    notification_limit: int = Field(default=5, ge=1, le=10)
    notify_review: bool = False
    notify_quiet: bool = False
    admin_pending_approval_telegram: bool = True

    @field_validator("timezone")
    @classmethod
    def check_timezone(cls, value: str) -> str:
        return valid_timezone(value)

    @model_validator(mode="before")
    @classmethod
    def supported_snapshot(cls, value, info: ValidationInfo):
        if (info.mode == 'json' or isinstance(value, dict) and 'snapshot_version' in value) and (
                not isinstance(value, dict) or type(value.get('snapshot_version')) is not int or value['snapshot_version'] != 1):
            raise ValueError('Unsupported settings snapshot. Use a fresh pre-launch database.')
        return value

    @model_validator(mode="after")
    def unique(self):
        # Product interest rating is retired; drop it cleanly from legacy saved settings.
        self.criteria = [c for c in self.criteria if c.id != "product_interest"]
        # Upgrade exact untouched built-in rubrics/options transparently; never alter custom edits.
        upgraded = []
        for c in self.criteria:
            if c.id == "location" and c.kind == "requirement" and c.instructions == LEGACY_LOCATION_INSTRUCTIONS:
                c = c.model_copy(update={"instructions": SIMPLE_LOCATION_INSTRUCTIONS})
            elif c.id == "language_fit" and c.kind == "requirement" and c.instructions == LEGACY_LANGUAGE_INSTRUCTIONS:
                c = c.model_copy(update={"instructions": LANGUAGE_INSTRUCTIONS})
            elif c.id == "product_category" and c.kind == "label" and c.options == LEGACY_PRODUCT_CATEGORY_OPTIONS:
                c = c.model_copy(update={"options": list(PRODUCT_CATEGORY_OPTIONS)})
            upgraded.append(c)
        ids = {c.id for c in upgraded}
        if "employment_fit" not in ids and {"location", "engineering_role"} <= ids and len(upgraded) < 30:
            upgraded.append(next(c for c in default_criteria() if c.id == "employment_fit"))
        self.criteria = upgraded
        if (self.ai_model not in TEXT_MODELS or self.screening_model not in SCREENING_MODELS
                or self.search_generation_model is not None and self.search_generation_model not in SEARCH_MODELS):
            raise ValueError("Choose a supported Claude model")
        if len({c.id for c in self.criteria}) != len(self.criteria):
            raise ValueError("Criterion IDs must be unique")
        if self.queue_fresh_days > self.queue_max_age_days:
            raise ValueError("Fresh window must not exceed the automatic age limit")
        return self

    def active_criteria(self):
        return [criterion for criterion in self.criteria if criterion.enabled and not dormant_criterion(criterion, self)]

    def ai_criteria(self):
        return [criterion for criterion in self.active_criteria() if not derived_criterion(criterion)]

    def evaluation_config(self):
        # Only semantic review inputs: weights, filenames, ciphertext nonces,
        # source-query configuration and UI state never invalidate paid results.
        result = self.model_dump(include={
            'background', 'additional_skills', 'target_roles', 'work_preferences',
            'filtering_notes', 'education', 'country', 'salary_min', 'currency',
            'product_anti_interests', 'screening', 'summaries',
            'ai_model', 'screening_model',
        })
        if self.ai_effort != 'low':
            result['ai_effort'] = self.ai_effort
        if self.cv_context:
            result['cv_text_hash'] = self.cv_context.text_hash
        result['work_preferences_structured'] = filtering_context(self)
        result['criteria'] = [criterion.model_dump(exclude={'weight'}) for criterion in self.active_criteria()]
        if self.screening == 'jev' and self.summaries:
            result['reject_threshold'] = self.reject_threshold
        return result


class Finding(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    criterion_id: str
    value: str | StrictFloat | None = None
    confidence: StrictFloat = Field(default=0, ge=0, le=1)
    evidence: list[str] = Field(default_factory=list, max_length=5)
    reason: str = Field(default="", max_length=1000)


class BenefitFlag(BaseModel):
    model_config = ConfigDict(extra='forbid', allow_inf_nan=False)
    value: Literal['yes', 'no', 'unknown'] = 'unknown'
    confidence: StrictFloat = Field(default=0, ge=0, le=1)
    evidence: list[str] = Field(default_factory=list, max_length=3)
    reason: str = Field(default='Not assessed or not clearly stated in the posting.', max_length=500)


class Assessment(BaseModel):
    model_config = ConfigDict(extra="forbid")
    findings: list[Finding] = Field(default_factory=list, max_length=30)
    summary: str = Field(default="", max_length=3000)
    position_summary: str = Field(default="", max_length=600)
    fit_summary: str = Field(default="", max_length=2000)
    concerns: list[str] = Field(default_factory=list, max_length=10)
    questions: list[str] = Field(default_factory=list, max_length=10)
    bonus: BenefitFlag = Field(default_factory=BenefitFlag)
    equity: BenefitFlag = Field(default_factory=BenefitFlag)
    product_caution: BenefitFlag = Field(default_factory=lambda: BenefitFlag(reason='No product anti-interest overlap established.'))
    issues: list[Literal['position_summary', 'fit_summary', 'concerns', 'questions', 'bonus', 'equity', 'product_caution']] = Field(default_factory=list, max_length=7)
    provider: str = "rules"
    model: str = "deterministic"
    stage: Literal["screened", "complete", "brief_skipped"] = "complete"


def confirmed_requirement_failure(assessment: dict, settings: Settings, overrides: dict | None = None) -> bool:
    findings = {finding['criterion_id']: finding for finding in assessment.get('findings', [])}
    overrides = overrides or {}
    return any(
        (overrides[c.id] == 'unmet' if c.id in overrides else
         assessment.get('stage') != 'screened' and assessment.get('provider') != 'jev'
         and findings.get(c.id, {}).get('value') == 'unmet' and findings[c.id].get('confidence', 0) >= settings.reject_threshold)
        for c in settings.active_criteria() if c.kind == 'requirement')


def brief_required(assessment: dict, settings: Settings, overrides: dict | None = None) -> bool:
    if settings.screening == 'llm':
        return True
    return settings.summaries and not (
        settings.screening == 'jev'
        and any((overrides or {}).get(c.id) == 'unmet' for c in settings.active_criteria() if c.kind == 'requirement'))


def assessment_complete(assessment: dict, settings: Settings, overrides: dict | None = None) -> bool:
    return assessment.get('stage') == 'complete' or (
        assessment.get('stage') == 'brief_skipped' and not brief_required(assessment, settings, overrides))


def score(assessment: dict, settings: Settings, overrides: dict | None = None) -> dict:
    findings = {f["criterion_id"]: f for f in assessment.get("findings", [])}
    overrides = overrides or {}
    weighted = known = total = 0.0
    unmet, unknown = [], []
    components = []
    cautions = []
    for c in settings.active_criteria():
        finding = findings.get(c.id, {})
        value = overrides.get(c.id, finding.get("value"))
        if c.id not in overrides and finding.get('confidence') == 0:
            value = 'unknown' if c.kind == 'requirement' else None
        if c.kind == "requirement":
            if value == "unmet":
                unmet.append(c.name)
            elif value != "met" and not (value == "not_applicable" and neutral_requirement(c, settings)):
                unknown.append(c.name)
        if c.kind == "rating":
            if c.weight == 0:
                continue
            if c.id == 'compensation_fit' and settings.salary_min == 0 and not (type(value) in {int, float} and c.id in overrides):
                continue
            total += c.weight
            if isinstance(value, (int, float)) and not isinstance(value, bool) and 0 <= value <= 10:
                weighted += value * c.weight
                known += c.weight
                components.append({"id": c.id, "name": c.name, "value": value, "weight": c.weight})
    if settings.equity_expected and settings.equity_weight > 0:
        total += settings.equity_weight
        flag = assessment.get('equity') or {}
        if flag.get('value') in {'yes', 'no'} and flag.get('confidence', 0) > 0 and flag.get('evidence'):
            value = 10.0 if flag['value'] == 'yes' else 0.0
            weighted += value * settings.equity_weight
            known += settings.equity_weight
            components.append({'id':'__equity_preference', 'name':'Equity availability', 'value':value, 'weight':settings.equity_weight})
    flag = assessment.get('product_caution') or {}
    if (settings.product_anti_interests.strip() and flag.get('value') == 'yes'
            and flag.get('confidence', 0) >= PRODUCT_CAUTION_THRESHOLD and flag.get('evidence')):
        cautions.append('Product overlaps your anti-interests')
    if settings.product_anti_interests.strip() and 'product_caution' in assessment.get('issues', []):
        cautions.append('Product anti-interest check unavailable')
    coverage = known / total if total else 0
    match = round(weighted / known, 1) if known else None
    rejected = confirmed_requirement_failure(assessment, settings, overrides)
    status = "excluded" if rejected else "review" if unmet or unknown or cautions or match is None else "match"
    result = {"match": match, "coverage": round(coverage, 3), "status": status,
            "unmet": unmet, "unknown": unknown, "components": components, "provisional": bool(unmet or unknown or coverage < 1)}
    if cautions:
        result['cautions'] = cautions
    return result
