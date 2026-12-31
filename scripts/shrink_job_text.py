"""Write a smaller copy of a downloaded jobs database without posting text.

The source is opened read-only and is never changed. Accounts, resumes, scores and
applications are copied exactly; only jobs.raw_json and its derived hashes change.
"""

import argparse
from contextlib import closing
import hashlib
import json
import logging
from pathlib import Path
import sqlite3

from backend import job_text, similarity

logger = logging.getLogger(__name__)
BATCH = 500


def _tables(conn):
    return [row[0] for row in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name")]


def _digest(conn, table, columns='*'):
    """Order-independent proof that a table's rows are identical."""
    total, count = 0, 0
    for row in conn.execute(f'SELECT {columns} FROM "{table}"'):
        total = (total + int.from_bytes(hashlib.sha256(repr(tuple(row)).encode()).digest(), 'big')) % 2**256
        count += 1
    return count, total


def _checked(conn, label):
    if conn.execute('PRAGMA integrity_check').fetchone()[0] != 'ok':
        raise ValueError(label + ' database failed its integrity check')
    if conn.execute('PRAGMA foreign_key_check').fetchone() is not None:
        raise ValueError(label + ' database has broken links between records')


def shrink(source, target):
    source, target = Path(source).resolve(), Path(target).resolve()
    if target.exists():
        raise ValueError('The target already exists; choose a new path')
    with closing(sqlite3.connect(source.as_uri() + '?mode=ro', uri=True)) as original:
        original.row_factory = sqlite3.Row
        _checked(original, 'Source')
        with closing(sqlite3.connect(target)) as copy:
            original.backup(copy)
        with closing(sqlite3.connect(target)) as copy:
            copy.row_factory = sqlite3.Row
            changed = _slim(copy)
            copy.execute('VACUUM')
            _checked(copy, 'Shrunken')
            tables = _tables(original)
            if tables != _tables(copy):
                raise ValueError('The table list changed')
            for table in tables:
                # relevance_catalog_revision counts job edits; every other table must match.
                if table in ('jobs', 'local_similarity', 'relevance_catalog_revision'):
                    continue
                if _digest(original, table) != _digest(copy, table):
                    raise ValueError('Unrelated records changed: ' + table)
            columns = ','.join(f'"{row[1]}"' for row in original.execute('PRAGMA table_info(jobs)') if row[1] != 'raw_json')
            if _digest(original, 'jobs', columns) != _digest(copy, 'jobs', columns):
                raise ValueError('Job details other than text changed')
            leftover = sum(bool(job_text.parts(job_text.load(row[0]))) for row in copy.execute('SELECT raw_json FROM jobs'))
            if leftover:
                raise ValueError('Some posting text remains')
    return dict(jobs_changed=changed, before=source.stat().st_size, after=target.stat().st_size)


def _slim(conn):
    changed, after = 0, 0
    with conn:
        # Triggers would mark every score stale although no posting really changed.
        triggers = conn.execute("SELECT name,sql FROM sqlite_master WHERE type='trigger' AND tbl_name='jobs'").fetchall()
        conn.execute('BEGIN IMMEDIATE')
        for trigger in triggers:
            conn.execute(f'DROP TRIGGER "{trigger["name"]}"')
        while True:
            rows = conn.execute('SELECT * FROM jobs WHERE id>? ORDER BY id LIMIT ?', (after, BATCH)).fetchall()
            if not rows:
                break
            after = rows[-1]['id']
            for row in rows:
                raw = job_text.load(row['raw_json'])
                slim = json.dumps(job_text.slim_raw(raw, row['location']))
                if slim == row['raw_json']:
                    continue
                old = similarity.job_hash(dict(row))
                conn.execute('UPDATE jobs SET raw_json=? WHERE id=?', (slim, row['id']))
                conn.execute('UPDATE local_similarity SET job_hash=? WHERE job_id=? AND job_hash=?',
                             (similarity.job_hash(dict(row, raw_json=slim)), row['id'], old))
                changed += 1
        for trigger in triggers:
            conn.execute(trigger['sql'])
    return changed


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('source', type=Path)
    parser.add_argument('target', type=Path)
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format='%(levelname)s: %(message)s')
    try:
        result = shrink(args.source, args.target)
    except (OSError, ValueError, sqlite3.Error) as error:
        logger.error('Shrink stopped (%s): %s', type(error).__name__, error)
        return 1
    logger.info('Shrunken copy verified: jobs_changed=%(jobs_changed)s before=%(before)s after=%(after)s bytes', result)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
