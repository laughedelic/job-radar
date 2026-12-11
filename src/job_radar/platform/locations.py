"""Shared attendance preferences; source geography is a union, never eligibility."""
import json
import unicodedata
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

# Public-domain IANA tzdb iso3166.tab (2025-07-01); bundled for offline names.
COUNTRIES = json.loads(Path(__file__).with_name('countries.json').read_text())
COUNTRIES.update(GB='United Kingdom', US='United States', KR='South Korea', KP='North Korea', XK='Kosovo')
def _alpha_key(value: str) -> str:
    return ''.join(c for c in unicodedata.normalize('NFKD', value) if not unicodedata.combining(c)).casefold()
COUNTRIES=dict(sorted(COUNTRIES.items(),key=lambda item:_alpha_key(item[1])))
_COUNTRY_BY_NAME = {name.casefold(): code for code, name in COUNTRIES.items()}
_COUNTRY_BY_NAME.update({'uk': 'GB', 'usa': 'US'})
MODES = {'remote':'Remote', 'hybrid':'Hybrid', 'onsite':'Office'}
_MODE_TOKENS = {label.casefold(): label for label in MODES.values()} | {'onsite': 'Office', 'on-site': 'Office'}
REGION_LABELS = {
    'eu': 'European Union', 'eea': 'EEA', 'europe': 'Europe', 'emea': 'EMEA',
    'americas': 'Americas', 'north_america': 'North America', 'latam': 'Latin America',
    'apac': 'APAC', 'worldwide': 'Worldwide', 'global': 'Worldwide',
}
_EMPTY_LOCATION_TOKENS = {'', '-', '–', '—', 'n/a', 'na', 'null', 'none', 'unspecified', 'unknown', 'tbd'}
_LOCATION_SUMMARY_LIMIT = 4
_MAX_HIGHLIGHTED_MATCHES = 3


def clean_location(value):
    """Strip empty comma/separator artifacts (e.g. ',', ', Germany', 'Berlin, ') to None or clean text."""
    if not isinstance(value, str):
        return None
    parts = []
    for raw_part in value.split(','):
        part = ' '.join(raw_part.strip().strip('-–—·;/').split())
        if part.casefold() in _EMPTY_LOCATION_TOKENS:
            continue
        if not parts or parts[-1].casefold() != part.casefold():
            parts.append(part)
    return ', '.join(parts) if parts else None


def _parse_list(raw):
    if isinstance(raw, list):
        return [str(x).strip() for x in raw if str(x).strip()]
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, list):
                return [str(x).strip() for x in parsed if str(x).strip()]
        except ValueError:
            pass
    return []


def preferred_countries(settings) -> list[str]:
    """Return ordered unique ISO-2 country codes from owner destinations and base country."""
    if settings is None:
        return []
    seen: set[str] = set()
    ordered: list[str] = []
    for raw in [*(getattr(dest, 'country', None) for dest in (getattr(settings, 'simple_destinations', None) or ())),
                getattr(settings, 'country', None)]:
        code = str(raw or '').strip().upper()
        if code and code in COUNTRIES and code not in seen:
            seen.add(code)
            ordered.append(code)
    return ordered


def _dedupe_items(items: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        key = item.casefold()
        if key not in seen:
            seen.add(key)
            out.append(item)
    return out


def _summarize_places(items: list[str], *, is_countries: bool, pref_names: list[str], mode: str | None) -> tuple[str, str | None]:
    unique = _dedupe_items(items)
    if is_countries:
        unique.sort(key=_alpha_key)
    if len(unique) <= _LOCATION_SUMMARY_LIMIT:
        place_text = ', '.join(unique)
        full_list = None
    else:
        full_list = ', '.join(unique)
        matched: list[str] = []
        if pref_names:
            for pref in pref_names:
                pref_cf = pref.casefold()
                if is_countries:
                    hit = next((item for item in unique if item.casefold() == pref_cf), None)
                else:
                    hit = next((item for item in unique if item.casefold() == pref_cf or pref_cf in item.casefold().split()), None)
                if hit and hit not in matched:
                    matched.append(hit)
                    if len(matched) >= _MAX_HIGHLIGHTED_MATCHES:
                        break
        remaining = len(unique) - len(matched)
        if matched and remaining > 0:
            unit = ('other country' if remaining == 1 else 'other countries') if is_countries else ('other location' if remaining == 1 else 'other locations')
            place_text = f"{', '.join(matched)} + {remaining} {unit}"
        elif matched:
            place_text = ', '.join(matched)
        else:
            unit = 'countries' if is_countries else 'locations'
            place_text = f'{len(unique)} {unit}'
    if mode and mode.casefold() not in place_text.casefold():
        return f'{place_text} · {mode}', full_list
    return place_text, full_list


def location_details(job, *, settings=None, preferred=None) -> tuple[str | None, str | None]:
    """Return (display_summary, full_list_when_collapsed) without altering stored fields."""
    if not isinstance(job, dict):
        return clean_location(job), None
    pref_codes = list(preferred) if preferred is not None else preferred_countries(settings)
    pref_names = [COUNTRIES[c] for c in pref_codes if c in COUNTRIES]
    mode = MODES.get(str(job.get('work_mode') or '').strip().lower())
    cleaned = clean_location(job.get('location'))
    if cleaned:
        parts = [p.strip() for p in cleaned.split(',') if p.strip()]
        if len(parts) <= _LOCATION_SUMMARY_LIMIT:
            return cleaned, None
        extracted_mode = mode
        clean_parts: list[str] = []
        for idx, part in enumerate(parts):
            if idx == len(parts) - 1 and '·' in part:
                head, tail = part.rsplit('·', 1)
                tail_mode = _MODE_TOKENS.get(tail.strip().casefold())
                if tail_mode:
                    extracted_mode = extracted_mode or tail_mode
                    part = head.strip()
                    if not part:
                        continue
            bare_mode = _MODE_TOKENS.get(part.casefold())
            if bare_mode:
                extracted_mode = extracted_mode or bare_mode
                continue
            resolved = COUNTRIES.get(part.upper(), part) if len(part) == 2 and part.isalpha() else part
            clean_parts.append(resolved)
        if len(clean_parts) <= _LOCATION_SUMMARY_LIMIT:
            return cleaned, None
        known = sum(1 for p in clean_parts if p.casefold() in _COUNTRY_BY_NAME)
        is_countries = known >= max(1, (len(clean_parts) + 1) // 2)
        return _summarize_places(clean_parts, is_countries=is_countries, pref_names=pref_names, mode=extracted_mode)
    countries = [COUNTRIES.get(c.upper(), c.upper()) for c in _parse_list(job.get('countries'))]
    if countries:
        return _summarize_places(countries, is_countries=True, pref_names=pref_names, mode=mode)
    regions = [
        REGION_LABELS.get(r.casefold(), r.upper() if len(r) <= 4 else r.replace('_', ' ').title())
        for r in _parse_list(job.get('regions'))
    ]
    if regions:
        return _summarize_places(regions, is_countries=False, pref_names=pref_names, mode=mode)
    return mode, None


def display_location(job, *, settings=None, preferred=None):
    """Return cleaned location text, collapsing long multi-country lists cleanly, or None."""
    return location_details(job, settings=settings, preferred=preferred)[0]


def country(value):
    value = str(value).strip()
    if value.upper() in COUNTRIES: return value.upper()
    for code, name in COUNTRIES.items():
        if name.casefold() == value.casefold(): return code
    raise ValueError('Choose a country by name or its two-letter code.')


class Place(BaseModel):
    model_config = ConfigDict(extra='forbid')
    kind: Literal['country','city']
    value: str = Field(min_length=1,max_length=100)
    country: str = ''

    @model_validator(mode='after')
    def valid(self):
        if self.value != self.value.strip() or any(ord(c)<32 or c in ',;·<>' for c in self.value):
            raise ValueError('Choose a city or country; separate places with semicolons.')
        if self.kind=='country': self.value=country(self.value)
        if self.country: self.country=country(self.country)
        return self

    def label(self):
        if self.kind=='country':return COUNTRIES[self.value]
        return self.value+(' · '+COUNTRIES[self.country] if self.country else '')


class Arrangement(BaseModel):
    model_config = ConfigDict(extra='forbid')
    enabled: bool = False
    anywhere: bool = False
    places: list[Place] = Field(default_factory=list,max_length=50)

    @model_validator(mode='after')
    def valid(self):
        if self.enabled and not self.anywhere and not self.places:raise ValueError('Choose locations for each enabled working arrangement.')
        if self.anywhere and self.places:raise ValueError('Use Worldwide or selected places, not both.')
        keys=[(p.kind,p.value.casefold(),p.country) for p in self.places]
        if len(set(keys))!=len(keys):raise ValueError('Remove repeated places.')
        return self

    def text(self):
        return 'Worldwide' if self.anywhere else '; '.join(p.label() for p in self.places)


class Destination(BaseModel):
    model_config = ConfigDict(extra='forbid')
    country: str
    city: str = Field(default='',max_length=100)
    modes: list[Literal['remote','hybrid','onsite']] = Field(min_length=1,max_length=3)
    @field_validator('country')
    @classmethod
    def code(cls,value):return country(value)

    @field_validator('city')
    @classmethod
    def city_name(cls,value):return Place(kind='city',value=value).value if value else ''

    @field_validator('modes')
    @classmethod
    def unique_modes(cls,values):
        if len(set(values))!=len(values):raise ValueError('Choose each work mode once.')
        return sorted(values)

    def place(self):
        return Place(kind='city',value=self.city,country=self.country) if self.city else Place(kind='country',value=self.country)


class WorkLocations(BaseModel):
    """One persisted destination policy; arrangements are derived source queries."""
    model_config = ConfigDict(extra='forbid')
    base_city: str = Field(default='', max_length=100)
    remote_excluded_countries: list[str] = Field(default_factory=list, max_length=50)
    destinations: list[Destination] = Field(min_length=1, max_length=101)

    @field_validator('base_city')
    @classmethod
    def city(cls, value):
        return Place(kind='city', value=value).value if value else ''

    @field_validator('remote_excluded_countries')
    @classmethod
    def exclusions(cls, values):
        result = [country(value) for value in values]
        if len(set(result)) != len(result):
            raise ValueError('Remove repeated excluded countries.')
        return sorted(result)

    @model_validator(mode='after')
    def distinct(self):
        keys = [(destination.country, destination.city.casefold()) for destination in self.destinations]
        if len(set(keys)) != len(keys):
            raise ValueError('Use one destination per country/city; select all accepted work modes there.')
        for mode in ('hybrid', 'onsite'):
            if sum(mode in destination.modes for destination in self.destinations) > 50:
                raise ValueError('Choose up to 50 physical places for each work mode.')
        return self

    def arrangement(self, mode):
        destinations = [destination for destination in self.destinations if mode in destination.modes]
        return Arrangement(enabled=bool(destinations), anywhere=mode == 'remote',
                           places=[] if mode == 'remote' else [destination.place() for destination in destinations])

    @property
    def remote(self):
        return self.arrangement('remote')

    @property
    def hybrid(self):
        return self.arrangement('hybrid')

    @property
    def onsite(self):
        return self.arrangement('onsite')

    def groups(self):
        groups = {}
        for mode in MODES:
            choice = self.arrangement(mode)
            if not choice.enabled:
                continue
            key = (choice.anywhere, tuple(sorted((place.kind, place.value, place.country) for place in choice.places)))
            groups.setdefault(key, {'modes': [], 'choice': choice})['modes'].append(mode)
        return list(groups.values())


# Freehire tags each posting with coarse source regions derived from its advertised
# places; `eu` covers wider Europe (Norway, Switzerland, Ukraine, the Balkans) while
# the UK and CIS stay separate. Plain "Europe" also maps to `eu`, so it can cover UK
# destinations too. Countries missing here (including ones the source dictionary does
# not resolve, such as Cuba) disable the location prefilter.
SOURCE_REGION_COUNTRIES = {
    'eu': frozenset('AD AL AT BA BE BG CH CY CZ DE DK EE ES FI FO FR GI GR HR HU IE IS IT LI LT LU LV '
                    'MC ME MK MT NL NO PL PT RO RS SE SI SK SM UA VA XK'.split()),
    'uk': frozenset('GB GG IM JE'.split()),
    'north_america': frozenset('US CA'.split()),
    'latam': frozenset('AR BO BR CL CO CR DO EC GT HN MX NI PA PE PY SV UY VE'.split()),
    'apac': frozenset('AU BD BN BT CN FJ HK ID IN JP KH KR LA LK MM MN MO MV MY NP NZ PG PH PK SG TH TW VN'.split()),
    'mena': frozenset('AE BH DZ EG IL IQ JO KW LB LY MA OM PS QA SA TN YE'.split()),
    'africa': frozenset('AO BW CI CM ET GH KE MU MZ NA NG RW SN TZ UG ZA ZM ZW'.split()),
    'cis': frozenset('AM AZ BY GE KG KZ RU TJ TM UZ'.split()),
}
_SOURCE_REGION = {code: region for region, codes in SOURCE_REGION_COUNTRIES.items() for code in codes}
# Extra source regions whose postings may still include a destination country.
_ALSO_COVERING = {'GB': {'eu'}, 'GG': {'eu'}, 'IM': {'eu'}, 'JE': {'eu'}}


def outside_destinations(job, setup: WorkLocations) -> bool:
    """True only when source tags name places and none of them can cover a destination.

    Source geography is never proof of eligibility, so this is a conservative signal for
    skipping automatic AI review: untagged postings, worldwide tags, any destination
    country, any source region containing a destination and any unrecognized region tag
    keep the posting, and a destination country with no known source region disables
    the check entirely.
    """
    countries = {code.upper() for code in _parse_list(job.get('countries'))}
    regions = {region.casefold() for region in _parse_list(job.get('regions'))} - {'none'}
    if not countries and not regions or 'global' in regions:
        return False
    wanted = {destination.country for destination in setup.destinations}
    if countries & wanted:
        return False
    covering = {_SOURCE_REGION.get(code) for code in wanted}
    if None in covering:
        return False
    if regions - SOURCE_REGION_COUNTRIES.keys():
        return False  # An unrecognized region tag could cover a destination.
    covering |= {region for code in wanted for region in _ALSO_COVERING.get(code, ())}
    return not regions & covering
