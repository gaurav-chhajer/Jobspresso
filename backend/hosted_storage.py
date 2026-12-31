"""Hosted database limits, retention and the health summary used by alerts."""

from datetime import timedelta
from pathlib import Path

# The hosting account allows 512 MiB in total; code, packages and journals need the rest.
JOB_LIMIT_BYTES = 350 * 1024 * 1024
HARD_LIMIT_BYTES = 400 * 1024 * 1024
WARNING_PERCENT = 80
CLOSED_JOB_RETENTION = timedelta(days=30)
PURGE_BATCH = 500
# Rebuildable working data; every other table that mentions a job protects it.
DISPOSABLE_TABLES = ('job_description_cooldowns', 'local_similarity', 'relevance_results',
                     'discovery_job_signatures', 'job_text_requests')


class StorageFull(ValueError):
    """Hosted storage reached its limit; the PC keeps the work and tries again."""


def used_bytes(conn):
    """Bytes holding data. Free pages are reusable and do not grow the file."""
    page, count, free = (conn.execute('PRAGMA ' + name).fetchone()[0]
                         for name in ('page_size', 'page_count', 'freelist_count'))
    return page * (count - free)


def require_capacity(conn, limit=JOB_LIMIT_BYTES):
    if used_bytes(conn) >= limit:
        raise StorageFull('Hosted storage limit reached')


def _quoted(name):
    return '"' + name.replace('"', '""') + '"'


def purge_closed(conn, now):
    """Delete old closed jobs that no score, application or other record mentions."""
    protected = []
    tables = [row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")]
    for table in tables:
        if table == 'jobs' or table.startswith('sqlite_') or table in DISPOSABLE_TABLES:
            continue
        columns = {row[1] for row in conn.execute(f'PRAGMA table_info({_quoted(table)})')}
        links = {row[3]: 'id' for row in conn.execute(f'PRAGMA foreign_key_list({_quoted(table)})')
                 if row[2].lower() == 'jobs'}
        links.update({name: target for name, target in (('job_id', 'id'), ('job_url', 'url')) if name in columns})
        for column, target in sorted(links.items()):
            protected.append(f'AND NOT EXISTS (SELECT 1 FROM {_quoted(table)} linked '
                             f'WHERE linked.{_quoted(column)}=j.{target})')
    with conn:
        conn.execute('BEGIN IMMEDIATE')
        ids = [row[0] for row in conn.execute(
            # An administrator's closure must survive, or the next feed would reopen the job.
            'SELECT j.id FROM jobs j WHERE j.is_active=0 AND j.admin_closed=0 AND j.last_seen_at<? '
            + ' '.join(protected) + ' ORDER BY j.id LIMIT ?',
            ((now - CLOSED_JOB_RETENTION).isoformat(), PURGE_BATCH))]
        marks = ','.join('?' for _ in ids)
        if ids:
            for table in set(DISPOSABLE_TABLES).intersection(tables):
                conn.execute(f'DELETE FROM {_quoted(table)} WHERE job_id IN ({marks})', ids)
            conn.execute(f'DELETE FROM jobs WHERE id IN ({marks})', ids)
    return len(ids)


def status(conn, database):
    """Read-only, so it still answers when the disk refuses writes."""
    workers = {row['worker']: dict(state=row['state'], updated_at=row['updated_at'])
               for row in conn.execute("""SELECT worker,state,updated_at FROM worker_health
                   WHERE company_id=0 AND worker IN ('fetch','score','catalog')""")}
    latest, saved = conn.execute("""SELECT max(updated_at),max(last_success_at) FROM worker_health
        WHERE worker='fetch' AND company_id<>0""").fetchone()
    if 'fetch' in workers:
        # A long round reports per company, so its newest company proves it is alive.
        workers['fetch'].update(updated_at=max(latest or '', workers['fetch']['updated_at']), last_success_at=saved)
    used = used_bytes(conn)
    return dict(storage=dict(used_bytes=used, limit_bytes=JOB_LIMIT_BYTES, percent=round(100 * used / JOB_LIMIT_BYTES, 1)),
                workers=workers, email_paused=(Path(database).parent / 'email_schedule.paused').exists())
