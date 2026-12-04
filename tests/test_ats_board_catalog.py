"""CSV registration is exhaustive, additive, bounded and independent of fetching."""

import csv
from datetime import datetime, timezone
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from backend import ats_board_catalog as catalog
from backend.migrate import apply_migrations
from backend.pipeline_skeleton import SCHEMA
from scripts import import_ats_boards


class ATSBoardCatalogTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(dir=Path(__file__).parent, prefix='tmp-ats-catalog-')
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / 'boards.csv'
        self.database = Path(self.directory.name) / 'catalog.db'
        self.conn = sqlite3.connect(self.database)
        self.addCleanup(self.conn.close)
        self.conn.execute('PRAGMA foreign_keys=ON')
        self.conn.executescript(SCHEMA)
        apply_migrations(self.conn)
        self.now = datetime(2026, 12, 3, tzinfo=timezone.utc)
        self.rows = [
            ['ashby', 'Example A', 'https://jobs.ashbyhq.com/example-a', 'True', '4'],
            ['bamboohr', 'Example B', 'https://example-b.bamboohr.com/careers', 'True', '0'],
            ['greenhouse', 'Example C', 'https://boards.greenhouse.io/example-c', '', ''],
            ['lever', 'Example D', 'https://jobs.lever.co/example-d', 'False', '0'],
            ['recruitee', 'Example E', 'https://example-e.recruitee.com', 'True', '2'],
            ['smartrecruiters', 'Example F', 'https://jobs.smartrecruiters.com/ExampleF', 'True', '3'],
            ['workable', 'Example G', 'https://apply.workable.com/example-g', 'True', '1'],
            ['workday', 'Example H', 'https://example-h.wd5.myworkdayjobs.com/External', 'True', '5']]
        self.write(self.rows)

    def write(self, rows, fields=('platform', 'company', 'url', 'live', 'job_count')):
        with self.path.open('w', encoding='utf-8-sig', newline='') as stream:
            writer = csv.writer(stream)
            writer.writerow(fields)
            writer.writerows(rows)

    def test_all_platforms_register_without_creating_or_activating_company_feeds(self):
        self.conn.execute("INSERT INTO companies(id,name,ats_type,board_slug,active) VALUES(77,'Original','greenhouse','example-c',0)")
        self.conn.commit()
        before = self.conn.execute('SELECT * FROM companies').fetchall()
        result = catalog.import_csv(self.conn, self.path, self.now)
        self.assertEqual((result['rows'], result['inserted'], result['accounted_for'], result['missing']), (8, 8, 8, 0))
        self.assertEqual(self.conn.execute('SELECT * FROM companies').fetchall(), before)
        self.assertEqual(self.conn.execute("SELECT company_id,reported_live,reported_job_count FROM ats_board_catalog WHERE platform='greenhouse'").fetchone(), (77, None, None))
        self.assertEqual(self.conn.execute('PRAGMA foreign_key_check').fetchall(), [])
        second = catalog.import_csv(self.conn, self.path, self.now)
        self.assertEqual((second['inserted'], second['accounted_for']), (0, 8))

    def test_duplicate_input_rows_are_accounted_for_without_duplicate_boards(self):
        self.write([self.rows[0], self.rows[0]])
        result = catalog.import_csv(self.conn, self.path, self.now)
        self.assertEqual((result['rows'], result['unique_boards'], result['inserted']), (2, 1, 1))

    def test_native_and_registered_source_matches_preserve_existing_ids(self):
        self.conn.execute("INSERT INTO companies(id,name,ats_type,board_slug,career_source) VALUES(2,'Sourcegraph','greenhouse','career-site-sourcegraph','sourcegraph')")
        self.conn.execute("INSERT INTO companies(id,name,ats_type,board_slug,career_source) VALUES(3,'PwC','greenhouse','career-site-pwc','pwc')")
        self.conn.commit()
        self.write([['greenhouse', 'Sourcegraph', 'https://boards.greenhouse.io/sourcegraph91', 'True', '1'],
                    ['workday', 'PwC', 'https://pwc.wd3.myworkdayjobs.com/Global_Experienced_Careers', 'True', '1']])
        catalog.import_csv(self.conn, self.path, self.now)
        self.assertEqual(self.conn.execute('SELECT company_id FROM ats_board_catalog ORDER BY id').fetchall(), [(2,), (3,)])

    def test_eu_regions_are_distinct_and_workday_root_sites_are_not_guessed(self):
        self.conn.execute("INSERT INTO companies(name,ats_type,board_slug) VALUES('US','lever','example-d')")
        self.conn.commit()
        self.write([['lever', 'EU', 'https://jobs.eu.lever.co/example-d', 'True', '1'],
                    ['greenhouse', 'EU GH', 'https://job-boards.eu.greenhouse.io/example', '', ''],
                    ['workday', 'Tenant', 'https://example.impl-wd12.myworkdayjobs.com', '', '']])
        catalog.import_csv(self.conn, self.path, self.now)
        self.assertEqual(self.conn.execute('SELECT company_id FROM ats_board_catalog').fetchall(), [(None,), (None,), (None,)])

    def test_invalid_rows_reject_the_whole_import_before_writing(self):
        for index, value in ((0, 'unknown'), (1, ''), (2, 'https://evil.test/example-a'),
                             (2, 'https://jobs.ashbyhq.com.evil.test/a'), (2, 'http://jobs.ashbyhq.com/a'),
                             (2, 'https://user:password@jobs.ashbyhq.com/a'), (2, 'https://jobs.ashbyhq.com/a?token=x'),
                             (2, 'https://jobs.ashbyhq.com/../a'), (2, 'https://jobs.ashbyhq.com/a%Q0'),
                             (3, 'yes'), (4, '-1'), (4, '1000001')):
            row = list(self.rows[0]); row[index] = value
            self.write([self.rows[1], row])
            with self.subTest(index=index, value=value), self.assertRaises(ValueError):
                catalog.import_csv(self.conn, self.path, self.now)
            self.assertEqual(self.conn.execute('SELECT COUNT(*) FROM ats_board_catalog').fetchone()[0], 0)

    def test_schema_empty_limits_and_timezone_are_validated(self):
        self.write([], fields=('wrong',))
        with self.assertRaises(ValueError): catalog.read_csv(self.path)
        self.write([])
        with self.assertRaises(ValueError): catalog.read_csv(self.path)
        self.write(self.rows)
        with patch.object(catalog, 'MAX_CSV_ROWS', 1), self.assertRaises(ValueError): catalog.read_csv(self.path)
        with patch.object(catalog, 'MAX_CSV_BYTES', 1), self.assertRaises(ValueError): catalog.read_csv(self.path)
        with self.assertRaises(ValueError): catalog.import_csv(self.conn, self.path, datetime(2026, 12, 3))

    def test_database_failure_rolls_back_all_new_inventory_rows(self):
        self.conn.execute("CREATE TRIGGER reject_test_board BEFORE INSERT ON ats_board_catalog WHEN NEW.platform='lever' BEGIN SELECT RAISE(ABORT,'test rejection'); END")
        self.conn.commit()
        with self.assertRaises(sqlite3.IntegrityError): catalog.import_csv(self.conn, self.path, self.now)
        self.assertEqual(self.conn.execute('SELECT COUNT(*) FROM ats_board_catalog').fetchone()[0], 0)

    def test_cli_preview_has_no_writes_and_apply_is_idempotent(self):
        args = [str(self.path), '--database', str(self.database)]
        with self.assertLogs(import_ats_boards.logger, level='INFO'):
            self.assertEqual(import_ats_boards.main(args), 0)
        self.assertEqual(self.conn.execute('SELECT COUNT(*) FROM ats_board_catalog').fetchone()[0], 0)
        for _ in range(2):
            with self.assertLogs(import_ats_boards.logger, level='INFO'):
                self.assertEqual(import_ats_boards.main(args + ['--apply']), 0)
        self.assertEqual(self.conn.execute('SELECT COUNT(*) FROM ats_board_catalog').fetchone()[0], 8)
