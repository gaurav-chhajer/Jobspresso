"""Bounded Hunter Free-plan candidate discovery; public evidence is checked separately."""

import json
import math
import re
from urllib.parse import urlsplit

import requests


class HunterError(ValueError):
    """Safe diagnostic code without provider responses or credentials."""


def request_data(endpoint, key, params=None):
    with requests.get('https://api.hunter.io/v2/' + endpoint,
                      headers={'X-API-KEY': key}, params=params,
                      timeout=(5, 25), allow_redirects=False, stream=True) as response:
        if response.status_code != 200:
            raise HunterError('hunter_http_' + str(response.status_code))
        chunks, size = [], 0
        for chunk in response.iter_content(16384):
            size += len(chunk)
            if size > 1024 * 1024:
                raise HunterError('hunter_invalid_response')
            chunks.append(chunk)
    try:
        value = json.loads(b''.join(chunks))
    except (ValueError, UnicodeError) as error:
        raise HunterError('hunter_invalid_response') from error
    if not isinstance(value, dict) or 'data' not in value or value.get('errors'):
        raise HunterError('hunter_invalid_response')
    return value['data']


def candidates(company, key, hiring_role, usable_address):
    """Return found, valid named hiring candidates and their public source URLs."""
    account = request_data('account', key)
    if not isinstance(account, dict):
        raise HunterError('hunter_invalid_response')
    if str(account.get('plan_name', '')).casefold() != 'free':
        raise HunterError('hunter_free_plan_required')
    quotas = account.get('requests')
    if not isinstance(quotas, dict):
        raise HunterError('hunter_invalid_response')
    budget = quotas.get('credits', quotas.get('searches'))
    remaining = budget.get('remaining') if isinstance(budget, dict) else None
    if type(remaining) not in (int, float) or not math.isfinite(remaining):
        raise HunterError('hunter_invalid_response')
    if remaining < 1:
        raise HunterError('hunter_quota_exhausted')
    domains = request_data('domain-finder', key,
                          {'company': company, 'perfect_match': 'true', 'limit': 10})
    if not isinstance(domains, list):
        raise HunterError('hunter_invalid_response')
    if not domains:
        return {}
    if (len(domains) != 1 or not isinstance(domains[0], dict)
            or str(domains[0].get('company_name', '')).casefold() != company.casefold()):
        raise HunterError('hunter_company_ambiguous')
    domain = domains[0].get('domain')
    if not isinstance(domain, str) or not re.fullmatch(r'[a-zA-Z0-9-]+(?:\.[a-zA-Z0-9-]+)+', domain):
        raise HunterError('hunter_invalid_response')
    data = request_data('domain-search', key, {
        'domain': domain, 'limit': 10, 'type': 'personal', 'provenance': 'found',
        'required_field': 'full_name,position', 'verification_status': 'valid',
        'department': 'hr,executive,it,management,product,design'})
    if not isinstance(data, dict) or not isinstance(data.get('emails'), list):
        raise HunterError('hunter_invalid_response')
    if not data['emails']:
        return {}
    if (data.get('domain') != domain or data.get('disposable') is not False
            or data.get('webmail') is not False or data.get('accept_all') is not False):
        return {}
    checked = {}
    for item in data['emails'][:10]:
        if not isinstance(item, dict):
            raise HunterError('hunter_invalid_response')
        first, last, role, email = (item.get(field) for field in
                                    ('first_name', 'last_name', 'position', 'value'))
        if (not all(isinstance(value, str) and value.strip() for value in (first, last, role, email))
                or len(first + ' ' + last) > 150 or len(role) > 200
                or not hiring_role(role) or not usable_address(email)
                or email.rsplit('@', 1)[-1].casefold() != domain.casefold()
                or item.get('type') != 'personal' or item.get('provenance') != 'found'
                or not isinstance(item.get('verification'), dict)
                or item['verification'].get('status') != 'valid'):
            continue
        sources = item.get('sources')
        if not isinstance(sources, list):
            raise HunterError('hunter_invalid_response')
        urls = []
        for source in sources[:20]:
            if not isinstance(source, dict):
                raise HunterError('hunter_invalid_response')
            uri = source.get('uri')
            if isinstance(uri, str) and len(uri) <= 2000 and source.get('still_on_page') is True:
                parsed = urlsplit(uri)
                if parsed.scheme in ('http', 'https') and parsed.hostname and not parsed.username and not parsed.password:
                    # Older Hunter source records use HTTP. Read only the TLS version;
                    # the page reader still validates and pins the public destination.
                    urls.append(parsed._replace(scheme='https').geturl())
        if urls:
            checked[email.casefold()] = dict(name=(first + ' ' + last).strip(), role=role, urls=urls)
    return checked
