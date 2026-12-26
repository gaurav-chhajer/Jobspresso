"""Admin pilot: bounded Prospeo Free lookups of verified hiring contacts."""

import json
import os
import re
import time
from urllib.parse import urlsplit

import requests


API_URL = 'https://api.prospeo.io/'
SOURCE_URL = 'https://prospeo.io/api-docs/enrich-person'
EVIDENCE_PREFIX = 'Prospeo verification: '
MAX_BYTES = 1024 * 1024
MAX_CONTACTS = 5
ENRICH_INTERVAL_SECONDS = 1.05
SEARCH_TITLES = ['recruiter', 'talent', 'human resources', 'HR manager', 'founder',
                 'CEO', 'CTO', 'engineering manager', 'head of engineering',
                 'technical manager', 'people partner']
ERROR_CODES = {
    'INVALID_API_KEY': 'prospeo_authentication',
    'INSUFFICIENT_CREDITS': 'prospeo_credits_exhausted',
    'PLAN_REQUIRED': 'prospeo_plan_required',
    'INVALID_FILTERS': 'prospeo_invalid_request',
    'INVALID_DATAPOINTS': 'prospeo_invalid_request',
    'INVALID_REQUEST': 'prospeo_invalid_request',
    'INTERNAL_ERROR': 'prospeo_unavailable',
    'SERVICE_TEMPORARILY_UNAVAILABLE': 'prospeo_unavailable',
}


class ProspeoError(ValueError):
    """Fixed diagnostic code; never include response content or credentials."""


def request_data(endpoint, key, payload=None):
    method = 'GET' if endpoint == 'account-information' else 'POST'
    with requests.request(method, API_URL + endpoint,
            headers={'X-KEY': key, 'Content-Type': 'application/json'}, json=payload,
            timeout=(5, 25), allow_redirects=False, stream=True) as response:
        status = response.status_code
        if status == 429:
            raise ProspeoError('prospeo_rate_limit')
        if status in (401, 403):
            raise ProspeoError('prospeo_authentication')
        if status not in (200, 400):
            raise ProspeoError('prospeo_unavailable')
        chunks, size = [], 0
        for chunk in response.iter_content(16384):
            size += len(chunk)
            if size > MAX_BYTES:
                raise ProspeoError('prospeo_invalid_response')
            chunks.append(chunk)
    try:
        value = json.loads(b''.join(chunks))
    except (ValueError, UnicodeError) as error:
        raise ProspeoError('prospeo_invalid_response') from error
    if not isinstance(value, dict) or type(value.get('error')) is not bool:
        raise ProspeoError('prospeo_invalid_response')
    if value['error']:
        code = value.get('error_code')
        if not isinstance(code, str):
            raise ProspeoError('prospeo_invalid_response')
        if status == 400 and ((endpoint == 'search-person' and code == 'NO_RESULTS')
                             or (endpoint == 'enrich-person' and code == 'NO_MATCH')):
            return None
        raise ProspeoError(ERROR_CODES.get(code, 'prospeo_invalid_response'))
    if status != 200:
        raise ProspeoError('prospeo_invalid_response')
    return value


def account(key):
    payload = request_data('account-information', key)
    details = payload.get('response')
    if not isinstance(details, dict):
        raise ProspeoError('prospeo_invalid_response')
    if details.get('current_plan') != 'FREE':
        raise ProspeoError('prospeo_free_plan_required')
    remaining = details.get('remaining_credits')
    if type(remaining) is not int or remaining < 0:
        raise ProspeoError('prospeo_invalid_response')
    if remaining < 2:
        raise ProspeoError('prospeo_credits_exhausted')
    return remaining


def bounded_text(value, maximum):
    return isinstance(value, str) and 0 < len(value.strip()) <= maximum and '\x00' not in value


def identity(record, company, hiring_role):
    """Require a named person and a current hiring role at the exact employer."""
    if not isinstance(record, dict):
        return None
    person, employer = record.get('person'), record.get('company')
    if not isinstance(person, dict) or not isinstance(employer, dict):
        return None
    person_id, company_id = person.get('person_id'), employer.get('company_id')
    if not all(isinstance(value, str) and re.fullmatch(r'[A-Za-z0-9_-]{1,100}', value)
               for value in (person_id, company_id)):
        return None
    if not bounded_text(employer.get('name'), 200) or employer['name'].casefold() != company.casefold():
        return None
    name, role = person.get('full_name'), person.get('current_job_title')
    if (not bounded_text(name, 150) or len(name.split()) < 2 or any(c in name for c in '*?@')
            or not bounded_text(role, 200) or not hiring_role(role)):
        return None
    history = person.get('job_history')
    if not isinstance(history, list) or len(history) > 200:
        return None
    current_key = person.get('current_job_key')
    matched = any(isinstance(job, dict) and job.get('current') is True
                  and job.get('company_id') == company_id
                  and isinstance(job.get('title'), str) and job['title'].casefold() == role.casefold()
                  and (current_key is None or job.get('job_key') == current_key)
                  for job in history)
    if not matched:
        return None
    return person, employer


def contacts(company, key, hiring_role, usable_address, logger, *, person_name=None, key_state=None,
             max_contacts=MAX_CONTACTS, exclude_names=(), check_active=None, stop=None):
    if type(max_contacts) is not int or not 1 <= max_contacts <= MAX_CONTACTS:
        raise ValueError('Invalid contact verification budget')
    if (not isinstance(exclude_names, (tuple, list)) or len(exclude_names) > MAX_CONTACTS
            or any(not bounded_text(name, 150) for name in exclude_names)):
        raise ValueError('Invalid excluded contact names')
    excluded = {name.casefold() for name in exclude_names}
    active_key = key_state.get('active_key', key) if key_state is not None else key
    secondary = os.environ.get('PROSPEO_API_KEY_2', '').strip()
    secondary_available = bool(secondary and secondary != active_key)
    remaining = 0

    def switch_after_rate_limit(error):
        nonlocal active_key, secondary_available, remaining
        if str(error) != 'prospeo_rate_limit' or not secondary_available:
            raise error
        secondary_available = False
        active_key = secondary
        if key_state is not None:
            key_state['active_key'] = active_key
        logger.warning('Prospeo rate limit reached; switching this lookup to configured key slot 2')
        # Every key must independently satisfy the Free-plan and credit checks.
        if check_active is not None:
            check_active()
        remaining = account(active_key)

    if check_active is not None:
        check_active()
    try:
        remaining = account(active_key)
    except ProspeoError as error:
        switch_after_rate_limit(error)

    def lookup_request(endpoint, payload):
        if check_active is not None:
            check_active()
        try:
            return request_data(endpoint, active_key, payload)
        except ProspeoError as error:
            switch_after_rate_limit(error)
            # Retry only the rejected request, preserving earlier accepted people.
            if check_active is not None:
                check_active()
            return request_data(endpoint, active_key, payload)

    if person_name is not None:
        if (not bounded_text(person_name, 150) or len(person_name.split()) < 2
                or any(character in person_name for character in '*?@')):
            raise ValueError('Invalid person verification name')
        enriched = lookup_request('enrich-person', {'only_verified_email': True,
            'enrich_mobile': False, 'data': {'full_name': person_name, 'company_name': company}})
        contact = confirmed_contact(enriched, company, hiring_role, usable_address)
        if contact and contact['name'].casefold() == person_name.strip().casefold():
            return [contact]
        return []

    result = lookup_request('search-person', {'page': 1, 'filters': {
        'company': {'names': {'include': [company]}},
        'person_job_title': {'include': SEARCH_TITLES, 'match_mode': 'CONTAINS'},
        'person_contact_details': {'email': ['VERIFIED']}}})
    if result is None:
        return []
    records = result.get('results')
    if not isinstance(records, list) or len(records) > 25:
        raise ProspeoError('prospeo_invalid_response')
    candidates = [value for record in records if (value := identity(record, company, hiring_role))]
    employers = {employer['company_id'] for _, employer in candidates}
    if len(employers) > 1:
        raise ProspeoError('prospeo_company_ambiguous')
    # Prefer recruiting contacts; preserve provider order within each group.
    candidates.sort(key=lambda value: not bool(re.search(r'recruit|talent|human resources|\bHR\b',
                                                        value[0]['current_job_title'], re.I)))
    checked, seen, revealed = [], set(), set()
    attempts = 0
    for person, employer in candidates:
        if attempts >= min(max_contacts, remaining - 1):
            break
        person_id = person['person_id']
        if person_id in revealed or person['full_name'].casefold() in excluded:
            continue
        revealed.add(person_id)
        if attempts:
            if stop is not None:
                if stop.wait(ENRICH_INTERVAL_SECONDS):
                    raise InterruptedError('Contact research shutdown requested')
            else:
                time.sleep(ENRICH_INTERVAL_SECONDS)
        attempts += 1
        enriched = lookup_request('enrich-person', {'only_verified_email': True,
            'enrich_mobile': False, 'data': {'person_id': person_id}})
        if enriched is None:
            continue
        pair = identity(enriched, company, hiring_role)
        if not pair:
            continue
        current, current_employer = pair
        if (current['person_id'] != person_id or current_employer['company_id'] != employer['company_id']
                or current['full_name'].casefold() != person['full_name'].casefold()):
            continue
        contact = confirmed_contact(enriched, company, hiring_role, usable_address)
        if contact is None or contact['email'] in seen:
            continue
        seen.add(contact['email'])
        checked.append(contact)
    logger.info('Prospeo contact lookup completed (candidates=%s reveals=%s accepted=%s)',
                len(candidates), attempts, len(checked))
    return checked


def confirmed_contact(record, company, hiring_role, usable_address):
    """Apply the same employer, current-role and email checks to either enrichment path."""
    pair = identity(record, company, hiring_role)
    if not pair:
        return None
    current, current_employer = pair
    email = current.get('email')
    if (not isinstance(email, dict) or email.get('status') != 'VERIFIED'
                or email.get('revealed') is not True
                or email.get('verification_method') not in ('SMTP', 'BOUNCEBAN')
                or not usable_address(email.get('email'))):
        return None
    address = email['email'].lower()
    email_tech = current_employer.get('email_tech')
    domain = email_tech.get('domain') if isinstance(email_tech, dict) else None
    domain = domain or current_employer.get('domain')
    address_domain = address.rsplit('@', 1)[-1]
        # Approved NielsenIQ-only alias: https://niq.com/ redirects to its official
        # nielseniq.com site. Identity, employment and verification checks above apply.
    nielseniq_alias = (company.casefold() == 'nielseniq' and isinstance(domain, str)
                          and domain.casefold() == 'nielseniq.com' and address_domain == 'niq.com')
    if (not bounded_text(domain, 253) or (address_domain != domain.casefold() and not nielseniq_alias)
                or domain.casefold() in ('gmail.com', 'outlook.com', 'yahoo.com', 'hotmail.com',
                                         'proton.me', 'protonmail.com')):
        return None
    evidence = (EVIDENCE_PREFIX + 'VERIFIED; method: ' + email['verification_method']
                    + '. Current employer reported by Prospeo: ' + current_employer['name']
                    + '. Current role: ' + current['current_job_title']
                    + '. Person ID: ' + current['person_id'] + '. Company ID: ' + current_employer['company_id']
                    + '. Provider record, not an independently fetched public email quotation.')
    if nielseniq_alias:
        evidence += ' Approved NielsenIQ alternate email domain: niq.com; official source: https://niq.com/.'
    return dict(name=current['full_name'].strip(), role=current['current_job_title'].strip(),
                email=address, source_url=SOURCE_URL, evidence=evidence)
