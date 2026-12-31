"""Size-limited local cache of posting text, addressed by the hosted text digest.

Losing this file is harmless: open postings are read again from their source.
Caching stays off until a worker entry point calls configure(); without it the
worker sends full postings and the hosted app strips the text itself.
"""

from contextlib import closing, contextmanager
import json
import logging
from pathlib import Path
import sqlite3
import time
import zlib

from backend import career_sources, job_text

logger = logging.getLogger(__name__)
FILENAME = 'job_text_cache.db'
MAX_BYTES = 500 * 1024 * 1024
TRIM_TO_BYTES = 450 * 1024 * 1024
TOUCH_SECONDS = 24 * 60 * 60
MAX_TEXT_BYTES = 8 * 1024 * 1024
_path = None


class JobTextCacheError(ValueError):
    """The local text cache could not be used; the affected posting is deferred."""


def configure(data_directory):
    global _path
    _path = Path(data_directory) / FILENAME if data_directory is not None else None


def enabled():
    return _path is not None


@contextmanager
def _failures():
    try:
        yield
    except (sqlite3.Error, OSError, zlib.error) as error:
        raise JobTextCacheError('Local posting text cache is unavailable') from error


def _connect():
    _path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(_path, timeout=30)
    try:
        conn.execute('''CREATE TABLE IF NOT EXISTS texts (
            digest TEXT PRIMARY KEY, body BLOB NOT NULL, bytes INTEGER NOT NULL, used_at REAL NOT NULL)''')
        conn.execute('CREATE INDEX IF NOT EXISTS texts_used ON texts(used_at)')
    except sqlite3.Error:
        conn.close()
        raise
    return conn


def put(values):
    """Save text parts and discard the least recently used entries over the limit."""
    entries = {job_text.digest(value): value for value in values if value}
    if not enabled() or not entries:
        return
    now = time.time()
    with _failures(), closing(_connect()) as conn, conn:
        known = {}
        identities = list(entries)
        for offset in range(0, len(identities), 500):
            batch = identities[offset:offset + 500]
            known.update(conn.execute('SELECT digest,used_at FROM texts WHERE digest IN (' +
                                      ','.join('?' for _ in batch) + ')', batch).fetchall())
        # Refreshing every row on every feed would rewrite the file for no benefit.
        conn.executemany('UPDATE texts SET used_at=? WHERE digest=?',
                         [(now, key) for key, used in known.items() if now - used > TOUCH_SECONDS])
        for key, value in entries.items():
            if key not in known:
                body = zlib.compress(json.dumps(value).encode())
                conn.execute('INSERT INTO texts VALUES(?,?,?,?)', (key, body, len(body), now))
        total = conn.execute('SELECT coalesce(sum(bytes),0) FROM texts').fetchone()[0]
        if total > MAX_BYTES:
            removed = 0
            for key, size in conn.execute('SELECT digest,bytes FROM texts ORDER BY used_at,digest').fetchall():
                if total <= TRIM_TO_BYTES:
                    break
                conn.execute('DELETE FROM texts WHERE digest=?', (key,))
                total -= size
                removed += 1
            logger.info('Posting text cache trimmed: removed=%s bytes=%s', removed, total)


def get(digest):
    if not enabled():
        return None
    with _failures(), closing(_connect()) as conn:
        row = conn.execute('SELECT body FROM texts WHERE digest=?', (digest,)).fetchone()
    if row is None:
        return None
    reader = zlib.decompressobj()
    with _failures():
        body = reader.decompress(row[0], MAX_TEXT_BYTES)
    if reader.unconsumed_tail or not reader.eof:
        raise ValueError('Cached posting text exceeds its limit')
    value = json.loads(body)
    if job_text.digest(value) != digest:
        raise ValueError('Cached posting text does not match its digest')
    return value


def store_and_slim(jobs):
    """Keep text on this PC and return only what the hosted app needs."""
    if not enabled():
        return jobs
    put(job_text.parts(job['raw_json']) for job in jobs)
    return [job_text.slim_job(job) for job in jobs]


def hydrate(job):
    """Restore cached text to a hosted row for local use."""
    raw = job_text.load(job['raw_json'])
    if 'text_digest' not in raw or job_text.parts(raw):
        return job
    value = get(raw['text_digest'])
    return job if value is None else job_text.with_parts(job, value)


def require_text(job):
    raw = job_text.load(job['raw_json'])
    if 'text_digest' in raw and not job_text.parts(raw):
        # Listing sources refill the cache on their next refresh.
        raise career_sources.CareerDescriptionIncomplete('Posting text is awaiting a source refresh')


def remember(prepared, hosted):
    """Cache newly read detail text and attach it to the acknowledged hosted row."""
    value = job_text.parts(job_text.load(prepared['raw_json']))
    put([value])
    return hosted if job_text.parts(job_text.load(hosted['raw_json'])) else job_text.with_parts(hosted, value)
