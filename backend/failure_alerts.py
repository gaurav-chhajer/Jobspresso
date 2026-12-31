"""Decide when an operational problem deserves an email, and compose it safely.

Messages hold fixed text and counts only: no names, addresses or exception text.
"""

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import tempfile

from backend import hosted_storage

REMINDER_SECONDS = 24 * 60 * 60
STALE_SECONDS = 3 * 60 * 60
# How long a condition must last before the first email. Everything else is immediate.
GRACE_SECONDS = {'site': 10 * 60, 'score_failing': 30 * 60, 'catalog_failing': 60 * 60}
WORKER_NAMES = {'fetch': 'Job fetching', 'score': 'Job scoring', 'catalog': 'Catalog fetching'}


def _age(stamp, now):
    return now - datetime.fromisoformat(stamp).timestamp()


def hosted_problems(status, now):
    """Return (problems, undecided). A running worker proves neither failure nor recovery."""
    storage, workers = status['storage'], status['workers']
    problems, undecided = {}, set()
    percent = storage['percent']
    if percent >= 100:
        problems['storage_full'] = ('Website storage is full. New jobs are being held on your PC and the site stays '
                                    'online, but nothing new appears until space is freed.')
    elif percent >= hosted_storage.WARNING_PERCENT:
        problems['storage_warning'] = 'Website storage is above %d%% of its limit.' % hosted_storage.WARNING_PERCENT
    if status['email_paused']:
        problems['email_paused'] = ('Job-match emails to users are paused after a failed send. Check the sent mail, '
                                    'then clear the pause marker.')
    ages = {name: _age(value['updated_at'], now) for name, value in workers.items()}
    if not ages or min(ages.values()) > STALE_SECONDS:
        problems['worker_silent'] = ('Neither agent has reported for over %d hours. Your PC may be off, asleep, '
                                     'signed out or offline.' % (STALE_SECONDS // 3600))
        # Individual agents cannot be judged while the whole PC is silent.
        return problems, {f'{name}_{kind}' for name in WORKER_NAMES for kind in ('stopped', 'failing')}
    for name, label in WORKER_NAMES.items():
        if name not in workers or ages[name] > STALE_SECONDS:
            problems[name + '_stopped'] = label + ' has not reported for over %d hours.' % (STALE_SECONDS // 3600)
            undecided.add(name + '_failing')
        elif name == 'fetch':
            # Some boards are always waiting to retry, so only missing successes matter.
            saved = workers[name].get('last_success_at')
            if saved is None or _age(saved, now) > STALE_SECONDS:
                problems['fetch_failing'] = 'No company board has been saved for over %d hours.' % (STALE_SECONDS // 3600)
        elif workers[name]['state'] == 'failed':
            problems[name + '_failing'] = label + ' keeps failing. Its work stays queued.'
        elif workers[name]['state'] == 'running':
            undecided.add(name + '_failing')
    return problems, undecided


def site_problem(status_code):
    return {'site': 'The website is not working (%s).' % (
        'HTTP %d' % status_code if status_code is not None else 'no response')}


def review(state, problems, now, undecided=(), reminder=REMINDER_SECONDS, grace=None):
    """Return (observed, message, after_sending); the caller persists one of the two states."""
    grace = GRACE_SECONDS if grace is None else grace
    observed = {key: dict(value) for key, value in state.items()
                if key in problems or key in undecided or value['sent_at'] is not None}
    due, recovered = [], []
    for key, text in problems.items():
        entry = observed.setdefault(key, dict(since=now, sent_at=None, text=text))
        entry['text'] = text
        if (now - entry['since'] >= grace.get(key, 0) and
                (entry['sent_at'] is None or now - entry['sent_at'] >= reminder)):
            due.append(key)
    for key in observed:
        if key not in problems and key not in undecided:
            recovered.append(key)
    if not due and not recovered:
        return observed, None, observed
    after = {key: dict(value) for key, value in observed.items() if key not in recovered}
    for key in due:
        after[key]['sent_at'] = now
    lines = []
    if due:
        lines += ['Problems found:', ''] + [
            '- %s (since %s UTC)' % (observed[key]['text'], datetime.fromtimestamp(
                observed[key]['since'], timezone.utc).strftime('%Y-%m-%d %H:%M')) for key in due] + ['']
    if recovered:
        lines += ['Working again:', ''] + ['- ' + observed[key]['text'] for key in recovered] + ['']
    lines += ['You get one email when a problem starts, a reminder each day it continues, and one when it ends.']
    subject = ('Jobspresso problem: %d item%s need%s attention' % (
        len(due), '' if len(due) == 1 else 's', 's' if len(due) == 1 else '') if due else 'Jobspresso is working again')
    return observed, dict(subject=subject, text='\n'.join(lines)), after


def load_state(path):
    path = Path(path)
    if not path.is_file():
        return {}
    value = json.loads(path.read_text(encoding='utf-8'))
    if (not isinstance(value, dict) or any(
            not isinstance(entry, dict) or set(entry) != {'since', 'sent_at', 'text'} or
            type(entry['since']) not in (int, float) or not isinstance(entry['text'], str) or
            entry['sent_at'] is not None and type(entry['sent_at']) not in (int, float)
            for entry in value.values())):
        raise ValueError('Saved alert state is invalid')
    return value


def save_state(path, state):
    path = Path(path)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile('w', encoding='utf-8', dir=path.parent, prefix=path.name + '.',
                                         suffix='.tmp', delete=False) as stream:
            temporary = Path(stream.name)
            json.dump(state, stream)
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def process(path, problems, now, send, undecided=(), grace=None):
    """Send at most one email. A failed send leaves it due for the next check."""
    observed, message, after = review(load_state(path), problems, now, undecided, grace=grace)
    save_state(path, observed)
    if message is None:
        return False
    send(message['subject'], message['text'])
    save_state(path, after)
    return True


def recipient():
    return os.environ.get('ALERT_EMAIL', '').strip()


def send_email(subject, text):
    from backend import pipeline_skeleton as pipeline
    pipeline.deliver_account_email(recipient(), subject, text)
