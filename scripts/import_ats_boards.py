"""Preview or add the complete supplied ATS CSV to the administrative inventory."""

import argparse
from contextlib import closing
import csv
from datetime import datetime, timezone
import logging
from pathlib import Path
import sqlite3

from backend import ats_board_catalog

ROOT = Path(__file__).resolve().parents[1]
logger = logging.getLogger(__name__)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('csv', nargs='?', type=Path, default=ROOT / 'ats_companies.csv')
    parser.add_argument('--database', type=Path, default=ROOT / 'data/jobs.db')
    parser.add_argument('--apply', action='store_true', help='Insert inventory rows; never activate feeds')
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format='%(levelname)s: %(message)s')
    try:
        rows, checksum = ats_board_catalog.read_csv(args.csv)
        expected = {(row['platform'], row['url']) for row in rows}
        mode = 'rw' if args.apply else 'ro'
        with closing(sqlite3.connect(args.database.resolve().as_uri() + '?mode=' + mode,
                                     uri=True, timeout=30)) as conn:
            conn.execute('PRAGMA foreign_keys=ON')
            if args.apply:
                result = ats_board_catalog.import_csv(conn, args.csv, datetime.now(timezone.utc))
                logger.info('ATS inventory import: rows=%s unique=%s inserted=%s accounted_for=%s missing=%s sha256=%s',
                            result['rows'], result['unique_boards'], result['inserted'], result['accounted_for'],
                            result['missing'], result['source_sha256'])
            else:
                ready = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='ats_board_catalog'").fetchone()
                present = sum(tuple(row) in expected for row in conn.execute('SELECT platform,url FROM ats_board_catalog')) if ready else 0
                logger.info('ATS inventory preview: rows=%s unique=%s already_present=%s missing=%s schema_ready=%s sha256=%s',
                            len(rows), len(expected), present, len(expected) - present, bool(ready), checksum)
        return 0
    except (OSError, UnicodeError, ValueError, sqlite3.Error, csv.Error) as error:
        logger.error('ATS inventory import stopped (%s); no feeds were activated', type(error).__name__)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
