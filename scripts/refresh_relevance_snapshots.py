"""Publish Relevance summaries from a process separate from the web workers."""

from contextlib import closing
import argparse
import logging
from pathlib import Path
import re
import sqlite3
import time

from backend.job_relevance import publish_snapshot
from backend.pipeline_skeleton import DB_PATH
from scripts.hosted_release import _atomic_json

logger = logging.getLogger(__name__)
RUN_SECONDS = 180


def main(report_id=None, cpu_seconds=None):
    deadline = time.monotonic() + RUN_SECONDS
    cpu_deadline = time.process_time() + cpu_seconds if cpu_seconds is not None else None
    published = 0
    complete = False
    with closing(sqlite3.connect(Path(DB_PATH).resolve().as_uri() + '?mode=rw', uri=True, timeout=5)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute('PRAGMA foreign_keys=ON')
        try:
            for has_snapshot in (False, True):
                after = 0
                while time.monotonic() < deadline:
                    user = conn.execute('''SELECT u.id,u.resume_text,u.preferences_json FROM users u
                        JOIN accounts a ON a.user_id=u.id
                        LEFT JOIN relevance_snapshots s ON s.user_id=u.id
                        WHERE u.id>? AND u.active=1 AND a.email_verified=1 AND trim(u.resume_text)<>''
                        AND (s.user_id IS NOT NULL)=? ORDER BY u.id LIMIT 1''',
                        (after, has_snapshot)).fetchone()
                    if user is None:
                        break
                    published += publish_snapshot(conn, user, deadline=deadline, cpu_deadline=cpu_deadline,
                                                  scheduled=report_id is not None)
                    after = user['id']
                else:
                    raise TimeoutError('Relevance refresh time budget reached')
            complete = True
        except TimeoutError:
            if report_id is None:
                raise
            logger.warning('Relevance refresh reached its budget and will continue on the next scheduled run')
    logger.info('Published Relevance summaries for %d accounts', published)
    if report_id:
        _atomic_json(Path(DB_PATH).parent / 'relevance-refresh-status.json',
                     dict(run_id=report_id, published=published, complete=complete))


if __name__ == '__main__':
    logging.basicConfig(level=logging.INFO)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--report-id')
    parser.add_argument('--cpu-seconds', type=int, choices=range(1, 181), metavar='SECONDS')
    args = parser.parse_args()
    if args.report_id is not None and not re.fullmatch('[0-9a-f]{32}', args.report_id):
        parser.error('Invalid report ID')
    try:
        main(args.report_id, args.cpu_seconds)
    except (OSError, ValueError, sqlite3.Error) as error:
        logger.error('Relevance refresh stopped (%s)', type(error).__name__)
        raise SystemExit(1) from error
