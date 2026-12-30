"""Bounded, credential-free worker observations for administrators."""

from datetime import datetime, timedelta, timezone
from backend.ats_board_catalog import ROSTER_SOURCES


def save(conn, value):
    if (not isinstance(value, dict) or set(value) != {'worker', 'company_id', 'state', 'job_count', 'error_code'}
            or value['worker'] not in ('fetch', 'score', 'catalog')
            or type(value['company_id']) is not int or not 0 <= value['company_id'] <= 2147483647
            or value['worker']=='catalog' and value['company_id']!=0
            or value['state'] not in ('running', 'idle', 'failed', 'success')
            or type(value['job_count']) is not int or not 0 <= value['job_count'] <= 1000000
            or value['error_code'] not in ('', 'source_error', 'transfer_error', 'worker_error', 'coverage_incomplete')
            or value['error_code'] == 'coverage_incomplete' and
                (value['worker'] != 'fetch' or value['state'] != 'failed' or value['company_id'] == 0)):
        raise ValueError('Invalid worker observation')
    stamp = datetime.now(timezone.utc).isoformat()
    with conn:
        conn.execute('''INSERT INTO worker_health(worker,company_id,state,updated_at,last_success_at,job_count,error_code)
            VALUES(?,?,?,?,?,?,?) ON CONFLICT(worker,company_id) DO UPDATE SET
            state=excluded.state,updated_at=excluded.updated_at,
            last_success_at=COALESCE(excluded.last_success_at,worker_health.last_success_at),
            job_count=excluded.job_count,error_code=excluded.error_code''',
            (value['worker'], value['company_id'], value['state'], stamp,
             stamp if value['state'] == 'success' else None, value['job_count'], value['error_code']))


def observations(conn, now):
    result = {}
    managed={}
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='ats_board_ingestion'").fetchone():
        managed={row['id']:dict(row) for row in conn.execute('''SELECT c.id,c.board_slug,i.state,i.fetched_at,
            i.last_success_at,i.saved_count,i.error_code FROM companies c LEFT JOIN ats_board_ingestion i
            ON i.board_id=c.catalog_board_id WHERE c.catalog_board_id IS NOT NULL''')}
    for row in conn.execute('SELECT * FROM worker_health'):
        item = dict(row)
        item['display_state'] = ('Stale' if (not item['company_id'] or item['state'] == 'running')
                                 and now - datetime.fromisoformat(item['updated_at']) > timedelta(minutes=15)
                                 else item['state'].title())
        if item['error_code'] == 'coverage_incomplete':
            item['display_state'] = 'Coverage incomplete'
        # Two missed thirty-minute refreshes must not remain a current success.
        if (item['worker'] == 'fetch' and item['company_id'] and item['state'] == 'success'
                and now - datetime.fromisoformat(item['updated_at']) > timedelta(hours=1)):
            item['display_state'] = 'Stale'
        result[(item['worker'], item['company_id'])] = item
    # Catalog sources have separate deadlines; their receipt timestamp must not make a
    # stopped legacy worker appear alive. Use the actual source observation.
    for identity,source in managed.items():
        if source['state'] is None:
            continue
        verified=source['state']=='verified'
        display='Success' if verified else source['state'].replace('_',' ').title()
        stale_after = 1 if source['board_slug'].rstrip('/') in ROSTER_SOURCES else 48
        if verified and now-datetime.fromisoformat(source['fetched_at'])>timedelta(hours=stale_after):
            display='Stale'
        result[('fetch',identity)]=dict(worker='fetch',company_id=identity,
            state='success' if verified else 'failed',updated_at=source['fetched_at'],
            last_success_at=source['last_success_at'],job_count=source['saved_count'],
            error_code='' if verified else 'source_error',catalog_error_code=source['error_code'],display_state=display)
    fetch = result.get(('fetch', 0))
    if fetch and fetch['state'] == 'running':
        activity = max((item['updated_at'] for (worker, company), item in result.items()
                        if worker == 'fetch' and company != 0 and company not in managed), default=fetch['updated_at'])
        if activity > fetch['updated_at']:
            fetch['updated_at'] = activity
            fetch['display_state'] = ('Stale' if now - datetime.fromisoformat(activity) > timedelta(minutes=15)
                                      else 'Running')
    return result
