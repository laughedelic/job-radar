import json
import logging
import uuid

from job_radar.config import build_params
from job_radar.api.client import CollectionCancelled, APIError, RateLimitedError
from job_radar.filtering.classifier import classify
from job_radar.ingestion.normalize import normalize
from job_radar.storage.repository import now
from job_radar.platform.models import fingerprint

logger = logging.getLogger(__name__)


def _allocate_bonus_quota(candidates, pool):
    """Weighted water-filling allocation of unused fetch slots across eligible segments."""
    alloc = {c['search'].id: 0 for c in candidates}
    remaining = int(pool)
    active = list(candidates)
    while remaining > 0 and active:
        total_weight = sum(max(0.01, c['weight']) for c in active)
        exact = [(c, remaining * max(0.01, c['weight']) / total_weight) for c in active]
        granted = 0
        next_active = []
        remainders = []
        for c, share in exact:
            sid = c['search'].id
            cap_left = c['headroom'] - alloc[sid]
            take = min(cap_left, int(share))
            alloc[sid] += take
            granted += take
            if alloc[sid] < c['headroom']:
                next_active.append(c)
                remainders.append((share - int(share), c['weight'], sid, c['headroom'] - alloc[sid]))
        remaining -= granted
        if remaining <= 0:
            break
        if granted == 0:
            # Distribute leftover single slots by largest fractional share / quality weight.
            remainders.sort(key=lambda item: (item[0], item[1]), reverse=True)
            progressed = False
            for _, _, sid, cap_left in remainders:
                if remaining <= 0:
                    break
                if cap_left > 0:
                    alloc[sid] += 1
                    remaining -= 1
                    progressed = True
            if not progressed:
                break
            active = [c for c in next_active if alloc[c['search'].id] < c['headroom']]
        else:
            active = next_active
    return alloc


# Sweep progress marker for a query that finished within the current sweep.
SWEEP_DONE = 10000


def ingest(repo, client, config, profile, search_id=None, discovery_country=None, cancelled=None, owner_id=None, cursor_owner=None, app_run_id=None, *, classify_jobs=True, redistribute=False, segment_quality=None, pending_needed=None, max_per_query=100, sweep=False):
    def check():
        if cancelled and cancelled():raise CollectionCancelled
    selected = [s for s in config.searches if search_id is None or s.id == search_id]
    if not selected and search_id is not None:
        raise ValueError(f"unknown search: {search_id}")
    batch_id = str(uuid.uuid4())
    summaries = []
    batch_seen = set()
    pass1_state = []
    stopped_early = False
    for search in selected:
        if cancelled and cancelled():
            stopped_early = True
            break
        run_id = str(uuid.uuid4())
        with repo.transaction():
            repo.search(search)
            if owner_id:
                repo.db.execute('UPDATE searches SET owner_id=? WHERE id=?',(owner_id,search.id))
            repo.db.execute("""INSERT INTO ingestion_runs
                (id,batch_id,search_id,config_json,started_at,status) VALUES (?,?,?,?,?,'running')""",
                            (run_id, batch_id, search.id, json.dumps({"search": search.model_dump(), "settings": config.model_dump(exclude={"searches"}), "discovery_country": discovery_country or profile.country}), now()))
            if app_run_id:
                repo.db.execute('UPDATE ingestion_runs SET app_run_id=? WHERE id=?',(app_run_id,run_id))
        start_requests = client.requests
        counts = {"new": 0, "updated": 0, "duplicate": 0, "retrieved": 0}
        errors, status, coverage = [], "complete", []
        stop = False
        budget = search.max_records or config.max_records_per_search
        last_query_ctx = None
        try:
            owner = cursor_owner or owner_id
            rotation_key = 'rotation:'+fingerprint([build_params(search,config,q,country=discovery_country or profile.country) for q in search.queries])
            rotation = repo.db.execute('SELECT turn FROM discovery_cursors WHERE user_id=? AND query_key=?',(owner,rotation_key)).fetchone() if owner and budget<len(search.queries) else None
            rotation_start = rotation[0]%len(search.queries) if rotation else 0
            # Reserve a share for each synonym query rather than letting the first exhaust the budget.
            for index, query in enumerate(search.queries):
                check()
                quota = budget // len(search.queries) + ((index-rotation_start)%len(search.queries) < budget % len(search.queries))
                if not quota:
                    continue
                params = build_params(search, config, query, country=discovery_country or profile.country)
                query_key = fingerprint(params)
                owner = cursor_owner or owner_id
                cursor = repo.db.execute('SELECT * FROM discovery_cursors WHERE user_id=? AND query_key=?', (owner,query_key)).fetchone() if owner else None
                fresh_quota = max(1,quota*3//5) if quota>1 else 1
                refresh_size = fresh_quota
                back_quota = quota-fresh_quota
                next_offset = cursor['next_offset'] if cursor else fresh_quota
                turn = cursor['turn'] if cursor else 0
                if owner and quota==1 and cursor and turn%2:
                    fresh_quota,back_quota = 0,1
                windows = [('newest',0,fresh_quota)]
                if owner and back_quota:
                    windows.append(('backfill',max(fresh_quota,next_offset-min(2,back_quota//4)),back_quota))
                elif not owner:
                    windows = [('newest',0,quota)]  # Preserve legacy CLI paging.
                sweep_key = 'sweep:'+query_key
                if sweep:
                    # One-time sweep: read the whole window from the top, resuming where a sweep
                    # cut short by its deadline stopped. It never moves the routine cursor.
                    resume = repo.db.execute('SELECT next_offset FROM discovery_cursors WHERE user_id=? AND query_key=?', (owner,sweep_key)).fetchone() if owner else None
                    if resume and resume['next_offset']>=SWEEP_DONE:
                        continue  # Finished earlier in this sweep; keep the deadline for the rest.
                    start = resume['next_offset'] if resume else 0
                    windows = [('sweep',start,SWEEP_DONE-start)]  # each query to the source bound, not a budget share
                detail = {'query':index+1,'cap_reached':False,'next_offset':next_offset,'new':0,'updated':0,'duplicate':0,'retrieved':0,
                    'distinct_retrieved':0,'additional_in_run':0,'overlap_in_run':0,'rejected':0}
                earlier_queries, query_seen = set(batch_seen), set()
                coverage.append(detail)
                total = None
                for lane,offset,limit in windows:
                    if not limit or total is not None and lane=='backfill' and offset>=total:continue
                    if offset>=10000:offset=fresh_quota
                    args = {'page_size':config.page_size,'max_records':limit}
                    if offset:args['start_offset']=offset
                    for page, raw, request in client.pages(params, **args):
                        check()
                        page_counts = {k:0 for k in counts}
                        total = page.meta.total
                        end = request['offset']+request['limit']
                        exhausted = not page.source_count or end>=min(page.meta.total,10000)
                        if lane=='newest' and next_offset>=min(total,10000):next_offset=refresh_size
                        if lane=='backfill' or not cursor and not sweep:
                            next_offset = refresh_size if exhausted else end
                        detail.update(total=page.meta.total,cap_reached=page.meta.total>quota,
                                      query_bound_reached=page.meta.total>10000,next_offset=next_offset)
                        with repo.transaction():
                            page_ids = set()
                            for job, payload in zip(page.data, raw['data'], strict=True):
                                row = normalize(job, payload)
                                job_id, outcome = repo.upsert(row, search.id)
                                page_ids.add(job_id)
                                if owner_id:
                                    repo.db.execute('INSERT OR IGNORE INTO user_discoveries VALUES (?,?,?)',(owner_id,job_id,now()))
                                if classify_jobs:
                                    repo.save_classification(job_id, classify(row, profile))
                                page_counts[outcome] += 1
                                page_counts['retrieved'] += 1
                            repo.db.execute('INSERT INTO ingestion_pages (run_id,params_json,meta_json,record_count,fetched_at) VALUES (?,?,?,?,?)',
                                            (run_id, json.dumps(request), json.dumps(raw['meta']), page.source_count, now()))
                            if owner and sweep:
                                repo.db.execute('''INSERT INTO discovery_cursors VALUES (?,?,?,0,?)
                                    ON CONFLICT(user_id,query_key) DO UPDATE SET next_offset=excluded.next_offset,updated_at=excluded.updated_at''',
                                    (owner,sweep_key,SWEEP_DONE if exhausted or end>=SWEEP_DONE else end,now()))
                            elif owner:
                                repo.db.execute('''INSERT INTO discovery_cursors VALUES (?,?,?,?,?)
                                    ON CONFLICT(user_id,query_key) DO UPDATE SET next_offset=excluded.next_offset,turn=excluded.turn,updated_at=excluded.updated_at''',
                                    (owner,query_key,min(10000,next_offset),turn+1,now()))
                            if owner and budget<len(search.queries):
                                repo.db.execute("""INSERT INTO discovery_cursors VALUES (?,?,0,?,?)
                                    ON CONFLICT(user_id,query_key) DO UPDATE SET turn=excluded.turn,updated_at=excluded.updated_at""",
                                    (owner,rotation_key,rotation_start+budget,now()))
                            distinct_ids = page_ids-query_seen
                            page_detail = detail | {k:detail[k]+page_counts[k] for k in counts}
                            page_detail.update(distinct_retrieved=detail['distinct_retrieved']+len(distinct_ids),
                                additional_in_run=detail['additional_in_run']+len(distinct_ids-earlier_queries),
                                overlap_in_run=detail['overlap_in_run']+len(distinct_ids & earlier_queries),
                                rejected=detail['rejected']+len(page.rejected_records))
                            repo.db.execute('UPDATE ingestion_runs SET coverage_json=? WHERE id=?',(json.dumps(coverage[:-1]+[page_detail]),run_id))
                        detail.update(page_detail)
                        query_seen.update(page_ids)
                        batch_seen.update(page_ids)
                        for key in counts:counts[key]+=page_counts[key]
                        if page.rejected_records:
                            status = 'partial'
                            if not errors:errors.append('record_schema: Invalid vacancy records were skipped; valid positions were retained.')
                        check()
                last_query_ctx = {
                    'params': params, 'query_key': query_key, 'detail': detail, 'total': total,
                    'refresh_size': refresh_size, 'query_seen': query_seen, 'earlier_queries': earlier_queries,
                }
        except CollectionCancelled:
            status='cancelled'
        except RateLimitedError as exc:
            status='failed'
            errors.append(str(exc))
            stop = True
            if counts["retrieved"] == 0 and not any(s["retrieved"] > 0 for s in summaries):
                raise
        except APIError as exc:
            status='failed'
            errors.append(str(exc))
            stop = exc.code in {'transport_error','deadline','retry_later'} or exc.status in {401,403,429,500,502,503,504}
        except Exception as exc:
            status = "failed"
            # APIError messages are intentionally sanitized; validation failures do not dump payloads.
            message = str(exc) if type(exc).__name__ == "APIError" else type(exc).__name__
            errors.append(message)
            logger.error("search=%s run=%s error=%s", search.id, run_id, message)
        finally:
            requests = client.requests - start_requests
            with repo.transaction():
                repo.db.execute("""UPDATE ingestion_runs SET ended_at=?,status=?,api_requests=?,records_retrieved=?,
                    new_records=?,updated_records=?,duplicate_records=?,errors=? WHERE id=?""",
                                (now(), status, requests, counts["retrieved"], counts["new"], counts["updated"], counts["duplicate"], json.dumps(errors), run_id))
        summary = dict(search=search.id, run_id=run_id, batch_id=batch_id, status=status, api_requests=requests, **counts, errors=errors, coverage=coverage)
        summaries.append(summary)
        pass1_state.append({
            'search': search, 'summary': summary, 'run_id': run_id, 'budget': budget,
            'counts': counts, 'coverage': coverage, 'errors': errors, 'requests': requests, 'query_ctx': last_query_ctx,
        })
        logger.info("search=%s status=%s retrieved=%d new=%d updated=%d duplicates=%d",
                    search.id, status, counts["retrieved"], counts["new"], counts["updated"], counts["duplicate"])
        if status=='cancelled' or stop:
            stopped_early = True
            break

    # Pass 2: redistribute unused collection quota from dry queries to unexhausted, useful queries.
    owner = cursor_owner or owner_id
    if redistribute and owner and not stopped_early and len(pass1_state) > 1:
        unused_pool = sum(
            max(0, st['budget'] - st['counts']['retrieved'])
            for st in pass1_state
            if st['summary']['status'] in ('complete', 'partial')
        )
        if unused_pool > 0:
            needed = pending_needed() if pending_needed is not None else unused_pool
            eligible = []
            for st in pass1_state:
                ctx = st['query_ctx']
                if st['summary']['status'] not in ('complete', 'partial') or not ctx:
                    continue
                detail = ctx['detail']
                total = ctx['total']
                headroom = max(0, max_per_query - st['counts']['retrieved'])
                has_more = bool(
                    total is not None
                    and detail.get('cap_reached')
                    and st['counts']['retrieved'] < min(total, 10000)
                    and headroom > 0
                )
                if not has_more:
                    continue
                qstats = (segment_quality or {}).get(st['search'].id)
                if qstats and qstats.get('low_yield'):
                    detail['redistribution_skipped'] = 'low_yield'
                    with repo.transaction():
                        repo.db.execute('UPDATE ingestion_runs SET coverage_json=? WHERE id=?', (json.dumps(st['coverage']), st['run_id']))
                    continue
                if needed <= 0:
                    detail['redistribution_note'] = 'pending_target_met'
                    with repo.transaction():
                        repo.db.execute('UPDATE ingestion_runs SET coverage_json=? WHERE id=?', (json.dumps(st['coverage']), st['run_id']))
                    continue
                eligible.append({
                    'state': st, 'search': st['search'], 'headroom': headroom,
                    'weight': qstats['quality_weight'] if qstats else 0.5,
                })
            pool = min(unused_pool, needed) if needed > 0 else 0
            if eligible and pool > 0:
                bonus_map = _allocate_bonus_quota(eligible, pool)
                for entry in eligible:
                    if cancelled and cancelled():
                        break
                    bonus = bonus_map.get(entry['search'].id, 0)
                    if bonus <= 0:
                        continue
                    if pending_needed is not None:
                        rem_needed = pending_needed()
                        if rem_needed <= 0:
                            entry['state']['query_ctx']['detail']['redistribution_note'] = 'pending_target_met'
                            with repo.transaction():
                                repo.db.execute('UPDATE ingestion_runs SET coverage_json=? WHERE id=?', (json.dumps(entry['state']['coverage']), entry['state']['run_id']))
                            break
                        bonus = min(bonus, rem_needed)
                    st = entry['state']
                    ctx = st['query_ctx']
                    detail = ctx['detail']
                    search = st['search']
                    run_id = st['run_id']
                    base_retrieved = st['counts']['retrieved']
                    extra_start_requests = client.requests
                    cursor = repo.db.execute('SELECT * FROM discovery_cursors WHERE user_id=? AND query_key=?', (owner, ctx['query_key'])).fetchone()
                    start_offset = cursor['next_offset'] if cursor else base_retrieved
                    turn = cursor['turn'] if cursor else 1
                    total = ctx['total']
                    if total is not None and start_offset >= min(total, 10000):
                        continue
                    bonus_retrieved = 0
                    stop_pass2 = False
                    try:
                        for page, raw, request in client.pages(ctx['params'], page_size=config.page_size, max_records=bonus, start_offset=start_offset):
                            check()
                            page_counts = {k: 0 for k in st['counts']}
                            total = page.meta.total
                            end = request['offset'] + request['limit']
                            exhausted = not page.source_count or end >= min(page.meta.total, 10000)
                            next_offset = ctx['refresh_size'] if exhausted else end
                            with repo.transaction():
                                page_ids = set()
                                for job, payload in zip(page.data, raw['data'], strict=True):
                                    row = normalize(job, payload)
                                    job_id, outcome = repo.upsert(row, search.id)
                                    page_ids.add(job_id)
                                    if owner_id:
                                        repo.db.execute('INSERT OR IGNORE INTO user_discoveries VALUES (?,?,?)', (owner_id, job_id, now()))
                                    if classify_jobs:
                                        repo.save_classification(job_id, classify(row, profile))
                                    page_counts[outcome] += 1
                                    page_counts['retrieved'] += 1
                                repo.db.execute('INSERT INTO ingestion_pages (run_id,params_json,meta_json,record_count,fetched_at) VALUES (?,?,?,?,?)',
                                                (run_id, json.dumps(request), json.dumps(raw['meta']), page.source_count, now()))
                                repo.db.execute('''INSERT INTO discovery_cursors VALUES (?,?,?,?,?)
                                    ON CONFLICT(user_id,query_key) DO UPDATE SET next_offset=excluded.next_offset,turn=excluded.turn,updated_at=excluded.updated_at''',
                                    (owner, ctx['query_key'], min(10000, next_offset), turn, now()))
                                distinct_ids = page_ids - ctx['query_seen']
                                bonus_retrieved += page_counts['retrieved']
                                page_detail = detail | {k: detail[k] + page_counts[k] for k in st['counts']}
                                page_detail.update(
                                    total=total,
                                    cap_reached=total > (base_retrieved + bonus_retrieved),
                                    query_bound_reached=total > 10000,
                                    next_offset=next_offset,
                                    base_retrieved=base_retrieved,
                                    redistributed_retrieved=bonus_retrieved,
                                    distinct_retrieved=detail['distinct_retrieved'] + len(distinct_ids),
                                    additional_in_run=detail['additional_in_run'] + len(distinct_ids - ctx['earlier_queries']),
                                    overlap_in_run=detail['overlap_in_run'] + len(distinct_ids & ctx['earlier_queries']),
                                    rejected=detail['rejected'] + len(page.rejected_records),
                                )
                                repo.db.execute('UPDATE ingestion_runs SET coverage_json=? WHERE id=?', (json.dumps(st['coverage'][:-1] + [page_detail]), run_id))
                            detail.update(page_detail)
                            ctx['query_seen'].update(page_ids)
                            batch_seen.update(page_ids)
                            for key in st['counts']:
                                st['counts'][key] += page_counts[key]
                            if page.rejected_records:
                                st['summary']['status'] = 'partial'
                                if not st['errors']:
                                    st['errors'].append('record_schema: Invalid vacancy records were skipped; valid positions were retained.')
                            # Stop walking if this bonus page produced zero new records or hit end.
                            if exhausted or (page_counts['new'] == 0 and len(distinct_ids) == 0):
                                break
                            check()
                    except CollectionCancelled:
                        st['summary']['status'] = 'cancelled'
                        stop_pass2 = True
                    except APIError as exc:
                        st['summary']['status'] = 'partial'
                        st['errors'].append(str(exc))
                        stop_pass2 = exc.code in {'transport_error', 'deadline', 'retry_later'} or exc.status in {401, 403, 429, 500, 502, 503, 504}
                    except Exception as exc:
                        st['summary']['status'] = 'partial'
                        message = str(exc) if type(exc).__name__ == 'APIError' else type(exc).__name__
                        st['errors'].append(message)
                        logger.error("search=%s run=%s pass2_error=%s", search.id, run_id, message)
                    finally:
                        extra_requests = client.requests - extra_start_requests
                        st['requests'] += extra_requests
                        with repo.transaction():
                            repo.db.execute("""UPDATE ingestion_runs SET ended_at=?,status=?,api_requests=?,records_retrieved=?,
                                new_records=?,updated_records=?,duplicate_records=?,errors=? WHERE id=?""",
                                            (now(), st['summary']['status'], st['requests'], st['counts']['retrieved'], st['counts']['new'], st['counts']['updated'], st['counts']['duplicate'], json.dumps(st['errors']), run_id))
                        st['summary'].update(api_requests=st['requests'], **st['counts'])
                    if stop_pass2:
                        break
    if sweep and (cursor_owner or owner_id):
        _finish_sweep(repo, cursor_owner or owner_id, selected, config, discovery_country or profile.country)
    return summaries


def _finish_sweep(repo, owner, searches, config, country):
    """Clear sweep progress once every query has finished, so the next sweep starts afresh."""
    keys = ['sweep:'+fingerprint(build_params(search, config, query, country=country)) for search in searches for query in search.queries]
    marks = dict(repo.db.execute("SELECT query_key,next_offset FROM discovery_cursors WHERE user_id=? AND query_key LIKE 'sweep:%'", (owner,)).fetchall())
    if all(marks.get(key, 0)>=SWEEP_DONE for key in keys):
        with repo.transaction():
            repo.db.execute("DELETE FROM discovery_cursors WHERE user_id=? AND query_key LIKE 'sweep:%'", (owner,))
