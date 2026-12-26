"""Process hosted admin and Reach Out pack lookups from the configured PC."""

import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import re
import threading

import requests

from backend import contact_discovery, hosting, prospeo_contacts, reach_out_packs, reach_out_pc
from scripts.run_cloud_worker import HostedClient, HostedInputsChanged
from scripts.run_pipeline import exclusive_cycle


ROOT = Path(__file__).resolve().parents[1]
POLL_SECONDS = 10
logger = logging.getLogger(__name__)


def process_pack(client, task):
    if (set(task) != {'lookup_id', 'claim_token', 'company', 'person_id', 'check_budget'}
            or not all(isinstance(task[k], str) and reach_out_pc.TOKEN.fullmatch(task[k])
                       for k in ('lookup_id', 'claim_token'))
            or not prospeo_contacts.bounded_text(task['company'], 200)
            or task['person_id'] is not None and (not isinstance(task['person_id'], str)
                or not re.fullmatch(r'[A-Za-z0-9_-]{1,100}', task['person_id']))
            or type(task['check_budget']) is not bool):
        raise ValueError('Invalid Reach Out pack task')
    available, result, error, called = None, None, None, False
    person_id = task['person_id']
    key = os.environ['PROSPEO_API_KEY'].strip()
    try:
        if task['check_budget']:
            account = prospeo_contacts.request_data('account-information', key)
            account = account.get('response') if isinstance(account, dict) else None
            amount = account.get('remaining_credits') if isinstance(account, dict) else None
            if type(amount) is not int or amount < 0:
                raise prospeo_contacts.ProspeoError('prospeo_invalid_response')
            available = min(amount, reach_out_packs.MAX_PROVIDER_CREDITS)
            if not available:
                raise prospeo_contacts.ProspeoError(reach_out_pc.EXHAUSTED)
        endpoint, payload = (('search-person', reach_out_packs.search_payload(task['company']))
                             if person_id is None else ('enrich-person', reach_out_packs.reveal_payload(person_id)))
        called = True
        result = prospeo_contacts.request_data(endpoint, key, payload)
    except prospeo_contacts.ProspeoError as issue:
        error = str(issue)
        if error not in reach_out_pc.PROVIDER_ERRORS:
            error = 'prospeo_invalid_response'
    except requests.RequestException:
        error = 'provider_transport'
    try:
        reply = client.call('contacts/pack-result', {
            'lookup_id': task['lookup_id'], 'claim_token': task['claim_token'],
            'available': available, 'called': called, 'result': result, 'error_code': error,
        })
    except HostedInputsChanged:
        logger.warning('Hosted Reach Out claim expired or changed before result acknowledgement')
        return True
    if reply.get('saved') is not True:
        raise RuntimeError('Hosted Reach Out pack result was not acknowledged')
    logger.info('Hosted Reach Out pack result acknowledged (failed=%s)', error is not None)
    return True


def process_one(client, *, packs_enabled=False):
    payload = client.call('contacts/claim', {'packs': True} if packs_enabled else {})
    task = payload.get('task')
    if task is None:
        return False
    if isinstance(task, dict) and 'lookup_id' in task:
        return process_pack(client, task)
    if (not isinstance(task, dict) or set(task) != {'company_id', 'company', 'run_id', 'claim_token'}
            or type(task['company_id']) is not int or not 1 <= task['company_id'] <= 2147483647
            or not isinstance(task['company'], str) or not 1 <= len(task['company']) <= 200
            or any(not isinstance(task[key], str) or not re.fullmatch(r'[0-9a-f]{32}', task[key])
                   for key in ('run_id', 'claim_token'))):
        raise ValueError('Invalid hosted contact task')
    contacts, error_code = [], None
    try:
        contacts = prospeo_contacts.contacts(task['company'], os.environ['PROSPEO_API_KEY'],
            contact_discovery.hiring_role, contact_discovery.usable_person_address, logger)
    except Exception as error:
        # This task boundary translates failures into explicit persisted failure state.
        error_code = contact_discovery.search_failure_code(error)
        if error_code not in contact_discovery.SEARCH_FAILURE_MESSAGES:
            error_code = 'validation_failed'
        logger.error('Contact task failed (company_id=%s error=%s code=%s)',
                     task['company_id'], type(error).__name__, error_code)
    result = {key: task[key] for key in ('company_id', 'run_id', 'claim_token')}
    result.update(contacts=contacts, error_code=error_code)
    reply = client.call('contacts/result', result)
    if reply.get('saved') is not True:
        raise RuntimeError('Hosted contact result was not acknowledged')
    logger.info('Hosted contact result acknowledged (company_id=%s contacts=%s failed=%s)',
                task['company_id'], len(contacts), error_code is not None)
    return True


def run(stop):
    client = None
    try:
        if not os.environ.get('PROSPEO_API_KEY', '').strip():
            raise ValueError('Configure PROSPEO_API_KEY privately before starting the contact worker')
        with exclusive_cycle(ROOT / 'data/contact_worker.lock'):
            client = HostedClient()
            logger.info('Contact worker online; waiting for admin and Reach Out pack lookups')
            while not stop.is_set():
                if not process_one(client, packs_enabled=True) and stop.wait(POLL_SECONDS):
                    break
        return 0
    except Exception as error:
        logger.error('Contact worker stopped (error=%s); inspect configuration and hosted state before restarting',
                     type(error).__name__)
        return 1
    finally:
        if client is not None:
            client.close()


def main():
    hosting.load_hosted_environment(ROOT / '.env')
    handler = RotatingFileHandler(ROOT / 'data/contact_worker.log', maxBytes=1024 * 1024,
                                  backupCount=2, encoding='utf-8')
    handler.setFormatter(logging.Formatter('%(asctime)s %(levelname)s %(name)s: %(message)s'))
    root_logger = logging.getLogger()
    root_logger.setLevel(logging.INFO)
    root_logger.addHandler(handler)
    stop = threading.Event()
    try:
        return run(stop)
    except KeyboardInterrupt:
        stop.set()
        logger.info('Contact worker stopped by operator')
        return 130
    finally:
        root_logger.removeHandler(handler)
        handler.close()


if __name__ == '__main__':
    raise SystemExit(main())
