"""Company-scoped contact work using the existing authenticated worker boundary."""

from datetime import datetime, timedelta, timezone
import re
import uuid

from backend import prospeo_contacts, reach_out_pc


LEASE = timedelta(minutes=15)


def enqueue(conn, company_id, run_id):
    conn.execute('''INSERT INTO contact_discovery_tasks(company_id,run_id) VALUES(?,?)
        ON CONFLICT(company_id) DO UPDATE SET run_id=excluded.run_id,claim_token=NULL,lease_until=NULL''',
        (company_id, run_id))


def register_routes(routes, connection):
    from backend.cloud_worker import body, positive_id
    from backend.contact_discovery import SEARCH_FAILURE_MESSAGES, hiring_role, usable_person_address

    @routes.post('/contacts/claim')
    def claim_contacts():
        value = body()
        packs = set(value) == {'packs'} and value['packs'] is True
        if value and not packs:
            raise ValueError('Invalid contact claim options')
        now = datetime.now(timezone.utc)
        conn = connection()
        with conn:
            conn.execute('BEGIN IMMEDIATE')
            if packs:
                task = reach_out_pc.claim(conn)
                if task is not None:
                    return {'task': task}
            row = conn.execute('''SELECT t.company_id,t.run_id,c.name FROM contact_discovery_tasks t
                JOIN company_contact_searches s ON s.company_id=t.company_id AND s.run_id=t.run_id
                JOIN companies c ON c.id=t.company_id WHERE s.status='running'
                AND (t.claim_token IS NULL OR t.lease_until<=?) ORDER BY s.started_at,t.company_id LIMIT 1''',
                (now.isoformat(),)).fetchone()
            if row is None:
                return {'task': None}
            token = uuid.uuid4().hex
            conn.execute('UPDATE contact_discovery_tasks SET claim_token=?,lease_until=? WHERE company_id=?',
                         (token, (now + LEASE).isoformat(), row['company_id']))
        return {'task': dict(company_id=row['company_id'], company=row['name'],
                             run_id=row['run_id'], claim_token=token)}

    @routes.post('/contacts/result')
    def save_contacts():
        value = body()
        if set(value) != {'company_id', 'run_id', 'claim_token', 'contacts', 'error_code'}:
            raise ValueError('Invalid contact result fields')
        company_id = positive_id(value['company_id'])
        for name in ('run_id', 'claim_token'):
            if not isinstance(value[name], str) or not re.fullmatch(r'[0-9a-f]{32}', value[name]):
                raise ValueError('Invalid contact ownership')
        contacts = value['contacts']
        code = value['error_code']
        if (not isinstance(contacts, list) or len(contacts) > 5
                or code is not None and (not isinstance(code, str) or code not in SEARCH_FAILURE_MESSAGES)
                or code is not None and contacts):
            raise ValueError('Invalid contact result')
        checked, seen = [], set()
        for contact in contacts:
            if not isinstance(contact, dict) or set(contact) != {'name', 'role', 'email', 'source_url', 'evidence'}:
                raise ValueError('Invalid contact entry')
            for field, limit in (('name', 150), ('role', 200), ('email', 254), ('source_url', 2000), ('evidence', 1600)):
                item = contact[field]
                if not isinstance(item, str) or not item.strip() or len(item) > limit or '\x00' in item:
                    raise ValueError('Invalid contact text')
            if (not hiring_role(contact['role']) or not usable_person_address(contact['email'])
                    or contact['source_url'] != prospeo_contacts.SOURCE_URL
                    or not contact['evidence'].startswith(prospeo_contacts.EVIDENCE_PREFIX + 'VERIFIED;')
                    or contact['email'].casefold() in seen):
                raise ValueError('Unconfirmed worker contact')
            seen.add(contact['email'].casefold())
            checked.append(contact)
        conn, now = connection(), datetime.now(timezone.utc)
        with conn:
            conn.execute('BEGIN IMMEDIATE')
            owned = conn.execute('''SELECT s.status,t.lease_until FROM contact_discovery_tasks t
                JOIN company_contact_searches s ON s.company_id=t.company_id AND s.run_id=t.run_id
                WHERE t.company_id=? AND t.run_id=? AND t.claim_token=?''',
                (company_id, value['run_id'], value['claim_token'])).fetchone()
            if owned is None:
                return {'error': 'Contact task ownership changed'}, 409
            if owned['status'] != 'running':
                return {'saved': True, 'duplicate': True}
            if datetime.fromisoformat(owned['lease_until']) <= now:
                return {'error': 'Contact task lease expired'}, 409
            stamp = now.isoformat()
            conn.executemany('''INSERT INTO company_contacts
                (company_id,name,role,email,source_url,evidence,found_at) VALUES(?,?,?,?,?,?,?)
                ON CONFLICT(company_id,email) DO UPDATE SET name=excluded.name,role=excluded.role,
                source_url=excluded.source_url,evidence=excluded.evidence,found_at=excluded.found_at''',
                [(company_id, item['name'], item['role'], item['email'].lower(), item['source_url'], item['evidence'], stamp)
                 for item in checked])
            conn.execute('''UPDATE company_contact_searches SET status=?,finished_at=?,error_code=?,pages_read=0
                WHERE company_id=? AND run_id=?''',
                ('failed' if code else 'complete', stamp, code, company_id, value['run_id']))
        return {'saved': True, 'duplicate': False}

    reach_out_pc.register_worker(routes, connection)
