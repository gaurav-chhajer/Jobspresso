"""Outside watcher: reports a broken site or a silent PC, which neither can report itself."""

from datetime import datetime, timezone
import logging
import os
from pathlib import Path
import sys
import time

import requests

from backend import failure_alerts
from scripts import run_cloud_worker as worker

logger = logging.getLogger(__name__)
ATTEMPTS = 3
RETRY_SECONDS = 20
EXPIRY_WARNING_DAYS = 7
WEBAPPS_URL = 'https://www.pythonanywhere.com/api/v0/user/gauravchhajer/webapps/'


def site_state(client, sleep=time.sleep):
    """Return (status, None), or (None, code) after a few spaced attempts."""
    for attempt in range(ATTEMPTS):
        try:
            return client.call('status'), None
        except worker.HostedOperationError as error:
            code = error.status
        except requests.RequestException:
            code = None
        logger.warning('Site check failed: attempt=%s http_status=%s', attempt + 1, code)
        if attempt < ATTEMPTS - 1:
            sleep(RETRY_SECONDS)
    return None, code


def expiry_problem(token, now):
    """The free hosting plan switches the site off unless its owner extends it."""
    response = requests.get(WEBAPPS_URL, headers={'Authorization': 'Token ' + token},
                            timeout=(10, 30), allow_redirects=False)
    response.raise_for_status()
    dates = [app['expiry'] for app in response.json() if app.get('enabled') and app.get('expiry')]
    if not dates:
        return {}
    days = (datetime.fromisoformat(min(dates)).date() - datetime.fromtimestamp(now, timezone.utc).date()).days
    if days > EXPIRY_WARNING_DAYS:
        return {}
    return {'hosting_expiry': 'PythonAnywhere will switch the website off soon. Open its Web tab and extend it.'}


def check(client, state_path, now, token='', sleep=time.sleep):
    status, code = site_state(client, sleep)
    if status is None:
        problems = failure_alerts.site_problem(code)
        undecided = {'worker_silent', 'storage_full'}
    else:
        hosted, _ = failure_alerts.hosted_problems(status, now)
        # The PC reports everything else sooner; these also matter when it is off.
        problems = {key: hosted[key] for key in ('worker_silent', 'storage_full') if key in hosted}
        undecided = set()
    if token:
        try:
            problems.update(expiry_problem(token, now))
        except (requests.RequestException, ValueError, KeyError, TypeError) as error:
            logger.error('Hosting expiry could not be checked (%s)', type(error).__name__)
            undecided.add('hosting_expiry')
    # Attempts above already cover brief outages, so no further waiting is needed.
    return failure_alerts.process(state_path, problems, now, failure_alerts.send_email, undecided, grace={})


def main(argv):
    if len(argv) != 1:
        raise ValueError('Provide the alert state path')
    if not failure_alerts.recipient():
        raise ValueError('Configure ALERT_EMAIL privately')
    path = Path(argv[0])
    path.parent.mkdir(parents=True, exist_ok=True)
    client = worker.HostedClient()
    try:
        sent = check(client, path, time.time(), os.environ.get('PYTHONANYWHERE_API_TOKEN', '').strip())
    finally:
        client.close()
    logger.info('Production check finished: email_sent=%s', sent)
    return 0


if __name__ == '__main__':
    logging.basicConfig(level=logging.INFO)
    try:
        raise SystemExit(main(sys.argv[1:]))
    except Exception as error:
        # Final CLI boundary; exception text can contain private infrastructure.
        logger.error('Production check stopped (%s)', type(error).__name__)
        raise SystemExit(1) from error
