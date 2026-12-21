"""Run one Relevance refresh in the hosted console through GitHub Actions."""

import json
import logging
import os
import re
import shlex
import time
from uuid import uuid4

import requests

from scripts.deploy_pythonanywhere import API, ROOT, RemoteDeploymentError, revision
from scripts.deploy_pythonanywhere_api import _bounded

logger = logging.getLogger(__name__)


def _check_response(response, stage):
    try:
        response.raise_for_status()
    except requests.HTTPError as error:
        raise RemoteDeploymentError(stage, 'http_rejected', response.status_code) from error


def run(session, console, clock=time):
    def get(path):
        with session.get(API + 'files/path' + (ROOT / 'data' / path).as_posix(),
                         timeout=(8, 15), allow_redirects=False, stream=True) as response:
            if response.status_code == 404:
                return {}
            _check_response(response, path)
            return json.loads(_bounded(response, 2048))

    with session.get(API + 'cpu/', timeout=(8, 15), allow_redirects=False, stream=True) as response:
        _check_response(response, 'cpu_quota')
        quota = json.loads(_bounded(response, 2048))
    limit, usage = quota['daily_cpu_limit_seconds'], quota['daily_cpu_total_usage_seconds']
    if type(limit) not in (int, float) or type(usage) not in (int, float) or not 0 <= usage or not 1 <= limit:
        raise ValueError('Invalid hosting CPU quota')
    budget = min(180, int(limit - usage) - 10)
    if budget < 20:
        logger.info('Relevance refresh deferred to preserve the free hosting CPU allowance')
        return

    active = get('active-release.json')
    sha = revision(active['sha'])
    run_id = uuid4().hex
    command = shlex.join([(ROOT / '.venv/bin/python').as_posix(), '-B', '-m',
                          'scripts.refresh_relevance_snapshots', '--report-id', run_id, '--cpu-seconds', str(budget)])
    with session.post(API + f'consoles/{console}/send_input/',
                      data={'input': f'cd {shlex.quote((ROOT / ".releases" / sha).as_posix())} && {command}\n'},
                      timeout=(8, 15), allow_redirects=False) as response:
        _check_response(response, 'console_input')
    deadline = clock.monotonic() + 225
    while clock.monotonic() < deadline:
        result = get('relevance-refresh-status.json')
        if result.get('run_id') == run_id:
            count = result.get('published')
            complete = result.get('complete')
            if type(count) is not int or count < 0 or type(complete) is not bool:
                raise ValueError('Invalid Relevance refresh report')
            logger.info('Hosted Relevance refresh confirmed: published=%d complete=%s', count, complete)
            return
        clock.sleep(5)
    raise TimeoutError('Hosted Relevance refresh was not confirmed')


def main():
    token = os.environ.get('PYTHONANYWHERE_API_TOKEN', '').strip()
    console = os.environ.get('PYTHONANYWHERE_CONSOLE_ID', '').strip()
    if os.environ.get('GITHUB_ACTIONS') != 'true' or not token or not re.fullmatch('[1-9][0-9]{0,11}', console):
        raise ValueError('Hosted Relevance refresh configuration is incomplete')
    with requests.Session() as session:
        session.headers['Authorization'] = 'Token ' + token
        run(session, console)


if __name__ == '__main__':
    logging.basicConfig(level=logging.INFO)
    try:
        main()
    except RemoteDeploymentError as error:
        logger.error('Hosted Relevance refresh stopped stage=%s reason=%s http_status=%s',
                     error.stage, error.reason, error.http_status)
        raise SystemExit(1) from error
    except (requests.RequestException, ValueError, KeyError, TimeoutError) as error:
        logger.error('Hosted Relevance refresh stopped (%s)', type(error).__name__)
        raise SystemExit(1) from error
