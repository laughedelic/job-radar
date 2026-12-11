"""Owner-scoped configuration readiness for Overview; never mutates or checks providers."""
from job_radar.platform import scheduling, search_preferences
from job_radar.platform.readiness import configuration
from job_radar.web.search_setup import current_search


def collection_preferences_detail(settings):
    prefs = settings.search_preferences
    employment = (', '.join(search_preferences.EMPLOYMENT[v] for v in prefs.employment_types)
                  if prefs.employment_types else 'All employment types (default)')
    duration = (f' · {search_preferences.CONTRACT_DURATION_LABELS[prefs.contract_duration]}'
                if prefs.contract_duration != 'any' else '')
    languages = (', '.join(search_preferences.LANGUAGES[v] for v in prefs.languages)
                 if prefs.languages else 'All posting languages (default · no filter)')
    return f"{employment}{duration} · {languages} · {settings.queue_max_age_days} day{'' if settings.queue_max_age_days == 1 else 's'} max ({settings.queue_fresh_days}d fresh)."


def configuration_checklist(store, user_id, settings):
    schedule = scheduling.get(store, user_id)
    saved = configuration(store, user_id, settings, schedule)
    credentials, paid, complete = saved['credentials'], saved['paid'], saved['complete']
    search_chosen = complete['search-plan']
    active_search = any(s.enabled for s in settings.searches)

    def row(ident, title, url, complete=True, state='Ready', missing='Missing', detail=''):
        return {'id': ident, 'title': title, 'url': url, 'complete': bool(complete),
                'state': state if complete else missing, 'detail': detail}

    search = [
        row('cv', 'Upload your CV', '/preferences/cv', complete['cv']),
        row('target-role', 'Describe your target role', '/preferences/target-role', complete['target-role'],
            missing='Save your target role' if len(settings.target_roles.strip()) >= 3 else 'Missing'),
        row('location', 'Location & attendance', '/preferences/location',
            detail='; '.join(p['name'] + ': ' + p['value'] for p in current_search(settings)['locations'])),
        row('search-preferences', 'Search preferences', '/preferences/search',
            state='Saved preferences', detail=collection_preferences_detail(settings)),
        row('search-plan', 'Choose your search', '/searches#search-start', search_chosen,
            state='Active' if active_search else 'Saved · paused', missing='Choose a search',
            detail='Use presets, generate from your profile or save manual queries. Previewing alone does not activate a search.' if not search_chosen else ''),
    ]
    matching = [
        row('criteria', 'Evaluation criteria', '/criteria', state=f'{len(settings.active_criteria())} enabled'),
        row('weights', 'Ranking weights', '/weights', state='Saved weights'),
        row('compensation', 'Compensation', '/preferences/compensation',
            state=f'{settings.currency} {settings.salary_min:,} annual base target' if settings.salary_min else 'Optional · no base target'),
        row('products', 'Product preferences', '/preferences/products',
            state='Saved' if settings.product_anti_interests.strip() else 'Optional · not added'),
        row('filtering', 'Filtering notes', '/preferences/filtering',
            state='Saved' if settings.filtering_notes.strip() else 'Optional · not added'),
    ]
    connections = [
        row('anthropic', 'Anthropic API key', '/connections?section=keys',
            complete['anthropic'],
            state=('Checked' if saved['checks'].get('anthropic') == 'valid' else 'Saved · not verified') if paid else 'Not needed · rules only',
            missing='Needs attention' if 'anthropic' in credentials else 'Missing',
            detail='Your key pays for enabled AI review. A saved key does not confirm provider credit.' if paid else ''),
        row('budget', 'AI budget', '/budget',
            complete['budget'],
            state=f'${settings.run_budget:.2f} per run · ${settings.monthly_budget:.2f} monthly' if paid else 'Not needed · rules only',
            missing='No available allowance'),
    ]
    channels = [name for enabled, name in [(settings.email_enabled, 'Email'), (settings.telegram_enabled, 'Telegram')] if enabled]
    notif_state = ', '.join(channels) if channels else 'Website only'
    notif_missing = (
        'Choose notifications' if not saved['notifications_chosen']
        else 'Finish connecting Telegram' if (settings.telegram_enabled or settings.telegram_commands_enabled) and not complete['telegram-commands'] or settings.telegram_enabled and not complete['notifications']
        else 'Verify your email'
    )
    notif_detail = (
        'All channels start off. Enable email, Telegram, or confirm website-only.'
        if not saved['notifications_chosen'] else ''
    )
    notifications_group = [
        row('notifications', 'Choose how to get notified', '/connections?section=notifications',
            complete['notifications'], state=notif_state, missing=notif_missing, detail=notif_detail),
    ]
    execution = [
        row('execution', 'AI evaluation', '/evaluation?section=ai',
            state={'rules': 'Rules screening', 'jev': 'Quick screening', 'llm': 'Text model review'}[settings.screening] +
                (' · AI summaries' if settings.summaries or settings.screening == 'llm' else ' · no AI summaries'),
            detail=f"{settings.max_jobs} evaluation{'' if settings.max_jobs == 1 else 's'} per run (configured in Collection)."),
        row('schedule', 'Choose how to run', '/schedule', complete['schedule'],
            state=schedule['interval_label'] if schedule['enabled'] else 'Manual runs only',
            missing='Choose manual or automatic',
            detail='Automatic waits for your confirmation on Overview to start the first run. Manual-only runs start from Overview.'),
    ]
    groups = [{'id': ident, 'title': title, 'rows': rows} for ident, title, rows in [
        ('search', 'Profile & search', search), ('matching', 'Filtering & ranking', matching),
        ('connections', 'Connectors & budget', connections), ('notifications', 'Notifications', notifications_group),
        ('execution', 'Pipeline execution', execution)]]
    rows = [r for group in groups for r in group['rows']]
    complete = sum(r['complete'] for r in rows)
    return {'groups': groups, 'complete': complete, 'total': len(rows), 'ready': complete == len(rows)}
