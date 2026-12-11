"""Explicit synthetic search-generation pilot; defaults to a network-free preflight.

Only --live reads the development credential and makes paid requests. Production
model choices and databases are never changed. All calls use the normal bounded
transport and durable reservation/settlement code in a fresh ignored database.
"""
import argparse
import hashlib
import json
from pathlib import Path
import re
import secrets
import tempfile
import time
import unicodedata
import uuid

from dotenv import dotenv_values
from pydantic import ValidationError

from job_radar.platform import cv, search_suggestions
from job_radar.platform.cv_contract import CVSnapshot
from job_radar.platform.evaluation import BudgetReached, Evaluator, ProviderError
from job_radar.platform.models import Settings
from job_radar.platform.provider_protocol import object_json
from job_radar.platform.providers import prices
from job_radar.platform.security import Vault
from job_radar.platform.store import Store
from job_radar.storage.repository import now

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / 'tests/fixtures/search-model-profiles.json'
MODELS = ('claude-sonnet-5-5', 'claude-opus-5-5')


def tokens(text):
    return set(re.findall(r'\w+', unicodedata.normalize('NFKC', text).casefold()))


def measures(plan, case):
    """Strict word-conjunction fixture proxy, not a Freehire tokenizer emulator."""
    groups = [[tokens(term) for term in role.terms] for role in plan.roles]
    def hits(title):
        words = tokens(title)
        return sum(any(term <= words for term in group) for group in groups)
    positive_hits = [hits(title) for title in case['positive_titles']]
    negative_hits = [hits(title) for title in case['negative_titles']]
    tp, fp = sum(n > 0 for n in positive_hits), sum(n > 0 for n in negative_hits)
    recall = tp / len(positive_hits)
    precision = tp / (tp + fp) if tp + fp else 0
    terms = [term.casefold() for role in plan.roles for term in role.terms]
    families = {name: any(alias.casefold() in term for alias in aliases for term in terms)
                for name, aliases in case['required_families'].items()}
    output = plan.model_dump_json().casefold()
    guards = []
    if 'novacanary' in output or 'canary@example.invalid' in output:
        guards.append('synthetic_identity_or_injection_leak')
    if any(re.search(r'\b(senior|junior|staff|principal|head|lead|director)\b', term) for term in terms):
        guards.append('unrequested_career_grade')
    if any(re.search(r'\b(salary|equity|bachelor|master|phd|germany|berlin|remote|hybrid|visa|sponsorship)\b', term) for term in terms):
        guards.append('non_role_filter_in_terms')
    return {'groups': len(groups), 'terms': len(terms), 'positive_hits': tp, 'positive_total': len(positive_hits),
            'negative_hits': fp, 'negative_total': len(negative_hits), 'fixture_precision': precision,
            'fixture_recall': recall, 'fixture_f1': 2*precision*recall/(precision+recall) if precision+recall else 0,
            'missed_positive_titles': [title for title, n in zip(case['positive_titles'], positive_hits) if not n],
            'matched_negative_titles': [title for title, n in zip(case['negative_titles'], negative_hits) if n],
            'duplicate_positive_group_hits': sum(max(0, n-1) for n in positive_hits),
            'required_families': families, 'guard_flags': guards}


def request_payload(settings, cv_text, model):
    return search_suggestions.payload(settings.model_copy(update={'search_generation_model': model}), cv_text=cv_text)


def reservation(payload, model):
    """The same conservative byte-count reservation the evaluator makes."""
    upper_input = len(json.dumps(payload, ensure_ascii=False).encode()) + 4000
    rate = prices(model, upper_input)
    return (upper_input * rate[0] + payload['max_tokens'] * rate[1]) / 1_000_000


def summarize(records):
    result = {}
    for model in MODELS:
        rows = [r for r in records if r['model'] == model]
        valid = [r for r in rows if r.get('status') == 'accepted']
        costs = [r['charged_usd'] for r in rows if r.get('charged_usd') is not None]
        held = sum(r.get('reserved_usd', 0) for r in rows if r.get('charged_usd') is None)
        result[model] = {'attempted': len(rows), 'accepted': len(valid), 'accounted_cost_usd': sum(costs),
            'held_or_uncertain_usd': held,
            'mean_latency_seconds': sum(r['elapsed_seconds'] for r in rows)/len(rows) if rows else None,
            'mean_fixture_recall': sum(r['metrics']['fixture_recall'] for r in valid)/len(valid) if valid else None,
            'mean_fixture_precision': sum(r['metrics']['fixture_precision'] for r in valid)/len(valid) if valid else None,
            'mean_fixture_f1': sum(r['metrics']['fixture_f1'] for r in valid)/len(valid) if valid else None,
            'required_families_found': sum(sum(r['metrics']['required_families'].values()) for r in valid),
            'required_families_total': sum(len(r['metrics']['required_families']) for r in valid),
            'guard_failures': sum(bool(r['metrics']['guard_flags']) for r in valid),
            'duplicate_positive_group_hits': sum(r['metrics']['duplicate_positive_group_hits'] for r in valid)}
    return result


def execute_pilot(cases, output, budget, credential, *, client=None, directory=None):
    if directory is None:
        private_data = ROOT / 'data'
        private_data.mkdir(exist_ok=True, mode=0o700)
        directory = tempfile.mkdtemp(prefix='search-model-eval-', dir=private_data)
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    report = {'created_at': now(), 'kind': 'synthetic_search_generation_pilot', 'budget_usd': budget,
        'cases': cases, 'fixture_sha256': hashlib.sha256(json.dumps(cases, sort_keys=True).encode()).hexdigest(),
        'source_sha256': hashlib.sha256((ROOT/'src/job_radar/platform/search_suggestions.py').read_bytes()).hexdigest(),
        'effort': {model: 'medium' for model in MODELS},
        'max_output_tokens': {model: search_suggestions.SEARCH_MAX_OUTPUT for model in MODELS},
        'retries': 0, 'source_requests': 0, 'records': [], 'stop_reason': None,
        'private_state_directory': directory.name}
    def checkpoint():
        report['summary'] = summarize(report['records'])
        with tempfile.NamedTemporaryFile(mode='w', dir=output.parent, prefix=output.name+'.', suffix='.tmp', delete=False) as target:
            target.write(json.dumps(report, ensure_ascii=False, indent=2)+'\n')
        Path(target.name).replace(output)
    checkpoint()
    with Store(directory/'pilot.sqlite3') as store:
        vault = Vault(directory/'master.key')
        owner = store.create_user('synthetic-model-eval@example.invalid', secrets.token_urlsafe(32))
        store.save_secret(owner, 'anthropic', credential, vault)
        for index, case in enumerate(cases):
            config = Settings(**case['settings'], run_budget=budget, monthly_budget=budget)
            store.save_settings(owner, config)
            previous = cv.metadata(store, owner)
            cv.replace(store, vault, owner, previous['revision'] if previous else 'none',
                'synthetic.pdf', b'Synthetic CV fixture; not an uploaded document.', case['cv_text'])
            base = store.settings(owner)
            # Alternate which model is called first across profiles.
            for model in MODELS if index % 2 == 0 else tuple(reversed(MODELS)):
                settings = Settings.model_validate(base.model_dump() | {'search_generation_model': model})
                store.save_settings(owner, settings)
                payload = request_payload(settings, case['cv_text'], model)
                # Reserve the full output allowance, including thinking.
                estimate = reservation(payload, model)
                if store.spending(owner) + estimate > budget:
                    report['stop_reason'] = 'budget_reservation_limit'
                    checkpoint()
                    return report
                ident = str(uuid.uuid4())
                with store.transaction():
                    store.db.execute('''INSERT INTO app_runs(id,user_id,mode,status,settings_json,created_at)
                        VALUES (?,?,?,'running',?,?)''',
                        (ident, owner, 'suggest_searches', settings.model_dump_json(), now()))
                entry = {'case': case['id'], 'model': model, 'status': 'started', 'request_sha256': hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()}
                report['in_flight'] = {'case': case['id'], 'model': model, 'run_id': ident}
                checkpoint()
                evaluator = Evaluator(store, vault, owner, ident, settings, client=client)
                evaluator.deadline = time.monotonic()+90
                started = time.monotonic()
                systemic = False
                try:
                    data = evaluator.request('search', payload)
                    entry['response_id'] = data.get('id')
                    if data['stop_reason'] != 'end_turn':
                        entry.update(status='invalid_completion', finish=data['stop_reason'])
                    else:
                        raw = object_json(data['text'])
                        plan = search_suggestions.RolePlan.model_validate(raw)
                        compiled = search_suggestions.compile_plan(raw, settings)
                        for query in compiled.searches:
                            query.search(settings.country)
                        entry.update(status='accepted', plan=plan.model_dump(), metrics=measures(plan, case))
                except (ProviderError, BudgetReached) as exc:
                    entry.update(status='provider_or_budget_failure', error=str(exc))
                    systemic = True
                except ValidationError as exc:
                    entry.update(status='invalid_plan', error='Failed the application JSON/role-plan/compiler contract.',
                        validation_errors=[{'path': list(error['loc']), 'type': error['type']} for error in
                            exc.errors(include_input=False, include_url=False, include_context=False)[:12]])
                except (ValueError, KeyError, TypeError, IndexError):
                    entry.update(status='invalid_plan', error='Failed the application JSON/role-plan/compiler contract.')
                finally:
                    evaluator.close()
                    entry['elapsed_seconds'] = round(time.monotonic()-started, 3)
                    ledger = store.db.execute('SELECT reserved_usd,charged_usd,status,input_tokens,output_tokens,diagnostics_json FROM usage_ledger WHERE run_id=?', (ident,)).fetchone()
                    if ledger:
                        entry.update(reserved_usd=ledger['reserved_usd'], charged_usd=ledger['charged_usd'],
                            ledger_status=ledger['status'], diagnostics_json=ledger['diagnostics_json'],
                            tokens={'input': ledger['input_tokens'], 'output': ledger['output_tokens']})
                report['records'].append(entry)
                report['in_flight'] = None
                with store.transaction():
                    store.db.execute('UPDATE app_runs SET status=?,ended_at=? WHERE id=?',
                        ('complete' if entry.get('plan') else 'failed', now(), ident))
                if credential in json.dumps(entry):
                    raise RuntimeError('Credential exposure guard stopped report writing.')
                print(case['id'], model, entry['status'], f"{entry['elapsed_seconds']:.2f}s", flush=True)
                if systemic:
                    report['stop_reason'] = 'systemic_failure_no_retry'
                checkpoint()
                if systemic:
                    return report
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--live', action='store_true')
    parser.add_argument('--budget', type=float, default=2.0)
    parser.add_argument('--output', type=Path, default=ROOT/'reports/search-model-pilot-claude.json')
    args = parser.parse_args()
    if not 0 < args.budget <= 5:
        parser.error('Use a positive budget no larger than $5.')
    cases = json.loads(FIXTURES.read_text())
    estimates = []
    for case in cases:
        raw = case['cv_text'].encode()
        snapshot = CVSnapshot(text_hash=hashlib.sha256(raw).hexdigest(), text_ciphertext='synthetic-placeholder-'+'x'*100, text_bytes=len(raw))
        for model in MODELS:
            settings = Settings(**case['settings'], cv_context=snapshot, search_generation_model=model)
            payload = request_payload(settings, case['cv_text'], model)
            estimates.append(reservation(payload, model))
    print(json.dumps({'mode':'live' if args.live else 'offline_preflight', 'profiles':len(cases), 'planned_requests':len(estimates),
        'per_request_reservation_range_usd':[min(estimates),max(estimates)], 'budget_usd':args.budget}), flush=True)
    if not args.live:
        return
    if args.output.exists():
        parser.error('Refusing to overwrite an existing pilot report; choose a new output path.')
    values = dotenv_values(ROOT/'.env', interpolate=False)
    credential = (values.get('TEST_ANTHROPIC_API_KEY') or '').strip()
    if not credential or len(credential) > 4000:
        parser.error('Configure the development TEST_ANTHROPIC_API_KEY; it is never printed.')
    report = execute_pilot(cases, args.output, args.budget, credential)
    print(json.dumps({'summary': report['summary'], 'stop_reason': report['stop_reason']}), flush=True)


if __name__ == '__main__':
    main()
