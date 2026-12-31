"""PC-side support for the hosted worker: posting text on request, cleanup and alerts."""

import logging
import shutil
import sqlite3
import smtplib
import threading
import time

import requests

from backend import career_sources, failure_alerts, job_text
from scripts import job_text_cache, run_cloud_worker as worker
from scripts.run_pipeline import exclusive_cycle

logger = logging.getLogger(__name__)
TEXT_POLL_SECONDS = 30
CLEANUP_SECONDS = 6 * 60 * 60
MAX_CLEANUP_BATCHES = 20
MONITOR_SECONDS = 5 * 60
DETAIL_SECONDS = 60
MIN_FREE_PC_BYTES = 1024 * 1024 * 1024
STATE_FILENAME = 'failure_alerts.json'
LOOP_NAMES = {'hosted-fetch': 'The job fetching agent stopped on your PC.',
              'hosted-score-email': 'The job scoring agent stopped on your PC.',
              'hosted-catalog': 'The catalog fetching agent stopped on your PC.',
              'contact-worker': 'The contact lookup agent stopped on your PC.'}
HOSTED_ERRORS = (requests.RequestException, RuntimeError, ValueError, KeyError, TypeError)


def posting_text(job):
    """Read one posting for a waiting user, from the cache or its source."""
    prepared = career_sources.prepare_job(job_text_cache.hydrate(job), time.monotonic() + DETAIL_SECONDS)
    return job_text.parts(job_text.load(prepared['raw_json'])) or None


def deliver_text(client):
    for job in client.call('job-text')['jobs']:
        try:
            value = posting_text(job)
        except (requests.RequestException, ValueError, KeyError, TypeError) as error:
            logger.warning('Requested posting text unavailable: job_id=%s error=%s', job['id'], type(error).__name__)
            value = None
        client.call('job-text', dict(job_id=job['id'], parts=value))


def clean_up(client):
    for _ in range(MAX_CLEANUP_BATCHES):
        reply = client.call('maintenance', {})
        if reply['removed']:
            logger.info('Old closed jobs removed from the hosted database: count=%s', reply['removed'])
        if not reply['more']:
            return


def run_support(stop):
    """Failures here never stop fetching or scoring; each task is tried again later."""
    client = worker.HostedClient()
    next_cleanup = 0
    try:
        while not stop.is_set():
            try:
                deliver_text(client)
                if time.monotonic() >= next_cleanup:
                    clean_up(client)
                    next_cleanup = time.monotonic() + CLEANUP_SECONDS
            except HOSTED_ERRORS as error:
                logger.warning('Hosted support task deferred: error=%s', type(error).__name__)
            if stop.wait(TEXT_POLL_SECONDS):
                break
    finally:
        client.close()


def local_problems(data, seen):
    """Report loops that ended; `seen` remembers which ones ever ran here."""
    alive = {thread.name for thread in threading.enumerate()}
    seen.update(alive.intersection(LOOP_NAMES))
    problems = {'thread_' + name: LOOP_NAMES[name] for name in seen - alive}
    if shutil.disk_usage(data).free < MIN_FREE_PC_BYTES:
        problems['pc_disk'] = 'Your PC has less than 1 GB of free disk space, which can stop both agents.'
    return problems


def check(client, data, seen, now=None):
    now = time.time() if now is None else now
    problems, undecided = local_problems(data, seen), set()
    try:
        hosted, undecided = failure_alerts.hosted_problems(client.call('status'), now)
        # This PC is evidently running, so its silence is reported as separate loops instead.
        hosted.pop('worker_silent', None)
        problems.update(hosted)
    except worker.HostedOperationError as error:
        problems.update(failure_alerts.site_problem(error.status))
        undecided = _hosted_keys()
    except requests.RequestException:
        problems.update(failure_alerts.site_problem(None))
        undecided = _hosted_keys()
    failure_alerts.process(data / STATE_FILENAME, problems, now, failure_alerts.send_email, undecided)


def _hosted_keys():
    """Conditions that only a working site can confirm or clear."""
    return {'storage_full', 'storage_warning', 'email_paused'} | {
        f'{name}_{kind}' for name in failure_alerts.WORKER_NAMES for kind in ('stopped', 'failing')}


def run_monitor(data, stop):
    client = worker.HostedClient()
    seen = set()
    try:
        while not stop.wait(MONITOR_SECONDS):
            try:
                check(client, data, seen)
            except (*HOSTED_ERRORS, OSError, smtplib.SMTPException, sqlite3.Error) as error:
                logger.error('Failure alert check did not finish (%s); it will be tried again', type(error).__name__)
    finally:
        client.close()


class Services:
    def __init__(self, data):
        self.data, self.stop = data, threading.Event()
        self.alerts = bool(failure_alerts.recipient())
        self.threads = [threading.Thread(target=self._run, args=(run_support, self.stop),
                                         name='worker-support', daemon=True)]
        if self.alerts:
            self.threads.append(threading.Thread(target=self._run, args=(run_monitor, data, self.stop),
                                                 name='failure-monitor', daemon=True))
        else:
            logger.error('Failure emails are off: set ALERT_EMAIL, DIGEST_FROM_EMAIL and GMAIL_APP_PASSWORD privately')

    @staticmethod
    def _run(target, *args):
        try:
            target(*args)
        except Exception as error:
            # Final thread boundary; exception text can contain private infrastructure.
            logger.error('Worker service stopped (%s): %s', type(error).__name__, target.__name__)

    def finish(self, status):
        """Stop the services, then report an unexpected end of the whole worker."""
        self.stop.set()
        for thread in self.threads:
            thread.join(timeout=100)
        if not self.alerts or status == 130:  # 130 is a deliberate Ctrl+C.
            return
        try:
            failure_alerts.process(self.data / STATE_FILENAME, {
                'worker_stopped': 'The Jobspresso worker on your PC stopped. Fetching and scoring are paused '
                                  'until it starts again.'}, time.time(), failure_alerts.send_email,
                undecided=set(failure_alerts.load_state(self.data / STATE_FILENAME)))
        except (OSError, RuntimeError, ValueError, smtplib.SMTPException) as error:
            logger.error('Worker stop alert could not be sent (%s)', type(error).__name__)


def start(data):
    services = Services(data)
    for thread in services.threads:
        thread.start()
    return services
