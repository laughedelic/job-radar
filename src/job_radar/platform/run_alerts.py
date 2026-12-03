"""Fixed, credential-free failure labels shared by web, email and Telegram."""

MESSAGES = {
    'anthropic_missing': 'Add an Anthropic API key in Connectors before running AI evaluation.',
    'anthropic_invalid': 'Anthropic did not accept your API key. It may be invalid, disabled or deleted. Replace it in Connectors.',
    'anthropic_credit': 'Anthropic cannot fund this request. Check your credit balance in the Claude Console, or choose a less expensive model.',
    'anthropic_limit': 'Your Anthropic workspace spend limit is reached. Raise it in the Claude Console or wait for it to reset.',
    'anthropic_rate': 'Anthropic rate-limited this request. Wait before starting another run; no automatic paid retry was made.',
    'anthropic_overloaded': 'Anthropic is temporarily overloaded. Wait a few minutes before starting another run; no automatic paid retry was made.',
    'anthropic_forbidden': 'Anthropic blocked this request. Check the API key permissions and the workspace model access.',
    'provider_error': 'AI evaluation could not finish. Check Connectors and the run details before trying again.',
    'collection_error': 'Some vacancy searches failed. Collected positions are retained; review the run details.',
    'assessment_error': 'Some AI assessments need attention. Completed results are retained; review pending assessments and their recovery status.',
    'assessment_stopped': 'Evaluation stopped after three consecutive assessment failures. Completed results are retained; check the model route before retrying.',
    'budget_reached': 'Evaluation stopped at your run or monthly spending limit. Completed results are retained. Review Budget before starting another run.',
    'cv_error': 'Your saved CV could not be used. Check your profile and the run details.',
    'run_error': 'The run stopped unexpectedly. Completed work is retained; review the run details.',
    'email_error': 'Your email digest could not be queued. Results are retained; review the run details and notification settings.',
    'telegram_invalid': 'Telegram did not accept your bot token. Replace it under Connectors → Notifications (Advanced setup); email and website run details remain available.',
    'telegram_forbidden': 'Telegram cannot send to your chat. Start or unblock your bot and check its chat permissions.',
    'telegram_error': 'Telegram delivery could not finish. Check the bot token, chat access and delivery status before retrying.',
}


NON_EMAIL_FAILURES = {'anthropic_overloaded', 'budget_reached'}


def failure_code(progress):
    """The execution stop takes precedence over an earlier posting failure."""
    if progress.get('stop_reason') == 'budget':
        return 'budget_reached'
    return progress.get('failure_code')


def action(code):
    if code and code.startswith('anthropic_'):
        return {'href': '/connections?section=keys', 'label': 'Connectors'}
    if code == 'budget_reached':
        return {'href': '/budget', 'label': 'Budget'}
    if code in {'assessment_error', 'assessment_stopped'}:
        return {'href': '/evaluation?section=ai', 'label': 'AI evaluation'}
    return {
        'collection_error': {'href': '/searches', 'label': 'Search setup'},
        'cv_error': {'href': '/preferences/cv', 'label': 'Your CV'},
        'email_error': {'href': '/connections?section=notifications', 'label': 'Notifications'},
        'telegram_invalid': {'href': '/connections?section=notifications#telegram-custom', 'label': 'Notifications'},
        'telegram_forbidden': {'href': '/connections?section=notifications#telegram', 'label': 'Notifications'},
        'telegram_error': {'href': '/connections?section=notifications#telegram', 'label': 'Notifications'},
    }.get(code)


def message(code):
    return MESSAGES.get(code, MESSAGES['run_error'])


def status_label(status, progress):
    if status == 'partial' and progress.get('execution_outcome') == 'stopped':
        return 'Stopped early'
    if status == 'partial' and progress.get('execution_outcome') == 'completed':
        return 'Completed with assessment issues' if progress.get('failure_code') == 'assessment_error' else 'Completed with issues'
    return status.replace('_', ' ').capitalize()


def should_email(code):
    """Suppress failure emails for transient upstream overloads."""
    return code in MESSAGES and code not in NON_EMAIL_FAILURES
