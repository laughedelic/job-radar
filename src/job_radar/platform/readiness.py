"""Read-only saved configuration facts shared by setup and first automatic runs."""
from job_radar.platform.bot import controller
from job_radar.platform import shared_telegram


def configuration(store, user_id, settings, schedule):
    credentials = store.secret_status(user_id)
    checks = {r['kind']: r['status'] for r in store.db.execute(
        'SELECT kind,status,secret_updated_at FROM connection_checks WHERE user_id=?', (user_id,))
        if credentials.get(r['kind']) == r['secret_updated_at']}
    unusable = {'invalid', 'expired', 'insufficient_funds', 'budget_exhausted', 'blocked'}
    paid = settings.screening != 'rules' or settings.summaries
    workspace = store.db.execute('SELECT setup_complete FROM workspace_state WHERE user_id=?', (user_id,)).fetchone()
    profile_saved = not workspace or bool(workspace['setup_complete'])
    telegram_ok = shared_telegram.is_usable(store, user_id, settings, credentials=credentials, checks=checks)
    owner = store.db.execute('SELECT email_verified_at FROM users WHERE id=?', (user_id,)).fetchone()
    notifications_chosen = bool(
        settings.notifications_configured
        or settings.email_enabled
        or settings.telegram_enabled
        or settings.telegram_commands_enabled
        or store.db.execute('SELECT 1 FROM app_runs WHERE user_id=? LIMIT 1', (user_id,)).fetchone()
    )
    telegram_commands_ok = not settings.telegram_commands_enabled or telegram_ok and bool(controller(settings))
    notifications_channels_ok = (
        (not settings.telegram_enabled or telegram_ok and bool(settings.telegram_chat.strip('-0')))
        and (not settings.email_enabled or bool(owner and owner['email_verified_at']))
        and telegram_commands_ok
    )
    complete = {
        'cv': settings.cv_context is not None,
        'target-role': len(settings.target_roles.strip()) >= 3 and profile_saved,
        'search-plan': store.search_initialized(user_id),
        'anthropic': not paid or 'anthropic' in credentials and checks.get('anthropic') not in unusable,
        'budget': not paid or settings.run_budget > 0 and store.spending(user_id) < settings.monthly_budget,
        'notifications': notifications_chosen and notifications_channels_ok,
        'telegram-commands': telegram_commands_ok,
        'schedule': bool(schedule['mode_selected']),
    }
    return {'credentials': credentials, 'checks': checks, 'paid': paid, 'notifications_chosen': notifications_chosen, 'complete': complete}
