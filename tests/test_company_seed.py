"""Company catalog additions preserve existing records and are idempotent."""

import io
import sqlite3
import unittest
import tempfile
from pathlib import Path
from datetime import datetime, timezone
from unittest.mock import patch
from contextlib import closing, redirect_stdout

from backend.pipeline_skeleton import SCHEMA
from backend.migrate import apply_migrations
from backend.career_sources import SOURCES, VERIFIED_WORLDWIDE_SOURCES
from scripts.run_local_fetch import seed_companies
from scripts import seed_companies as importer


class CompanySeedTests(unittest.TestCase):
    def test_apollo_migration_preserves_company_and_history_without_relabeling_retired_board(self):
        with closing(sqlite3.connect(':memory:')) as conn:
            conn.execute('PRAGMA foreign_keys=ON')
            conn.executescript(SCHEMA)
            apply_migrations(conn)
            conn.execute("INSERT INTO companies(id,name,ats_type,board_slug) VALUES(991,'Apollo.io','greenhouse','apolloio')")
            conn.execute("INSERT INTO users(id,name,email,resume_text) VALUES(1,'Example','example@test.invalid','Python')")
            conn.execute("INSERT INTO company_subscriptions(user_id,company_id,subscribed_at) VALUES(1,991,'2026-12-03T00:00:00+00:00')")
            conn.execute("INSERT INTO ats_board_catalog(platform,company_name,url,company_id,source_sha256,imported_at) VALUES('greenhouse','Apollo.io','https://boards.greenhouse.io/apolloio',991,?,?)",('a'*64,'2026-12-03T00:00:00+00:00'))
            sql=(Path(__file__).parents[1]/'backend/migrations/071_apollo_official_ashby.sql').read_text()
            conn.executescript(sql)
            conn.executescript(sql)
            self.assertEqual(conn.execute('SELECT name,ats_type,board_slug FROM companies WHERE id=991').fetchone(),('Apollo.io','ashby','apollo'))
            self.assertEqual(conn.execute('SELECT company_id FROM company_subscriptions').fetchall(),[(991,)])
            self.assertEqual(conn.execute('SELECT company_id FROM ats_board_catalog').fetchall(),[(None,)])
            with redirect_stdout(io.StringIO()):seed_companies(conn)
            self.assertEqual(conn.execute("SELECT id FROM companies WHERE name='Apollo.io'").fetchall(),[(991,)])
            self.assertEqual(conn.execute('PRAGMA foreign_key_check').fetchall(),[])

    def test_reactivated_seeded_company_queues_completed_matching(self):
        from backend import matching_tasks
        with closing(sqlite3.connect(':memory:')) as conn:
            conn.executescript(SCHEMA)
            apply_migrations(conn)
            conn.execute("INSERT INTO users(id,name,email,resume_text) VALUES(1,'Example','example@test.invalid','Python')")
            conn.execute("INSERT INTO accounts(user_id,password_hash,email_verified,created_at) VALUES(1,'test-only',1,'2026-10-01T00:00:00+00:00')")
            with redirect_stdout(io.StringIO()):
                seed_companies(conn)
            matching_tasks.enqueue(conn, 1, 'backlog', datetime(2026, 12, 1, tzinfo=timezone.utc))
            conn.execute("UPDATE matching_tasks SET status='complete' WHERE user_id=1")
            conn.execute("UPDATE companies SET active=0 WHERE career_source='cloudlinux'")
            with redirect_stdout(io.StringIO()):
                seed_companies(conn)
            self.assertEqual(conn.execute('SELECT status FROM matching_tasks WHERE user_id=1').fetchone()[0], 'pending')

    def test_clari_migration_preserves_company_identity(self):
        with closing(sqlite3.connect(':memory:')) as conn:
            conn.executescript(SCHEMA)
            conn.execute("INSERT INTO companies(id,name,ats_type,board_slug) VALUES(13,'Clari','lever','clari')")
            conn.commit()
            apply_migrations(conn)
            self.assertEqual(conn.execute(
                "SELECT id,ats_type,board_slug FROM companies WHERE name='Clari'"
            ).fetchall(), [(13, 'greenhouse', 'salesloft')])

    def test_missing_board_import_adds_thirty_without_replacing_existing_identity(self):
        with closing(sqlite3.connect(':memory:')) as conn:
            conn.executescript(SCHEMA)
            conn.execute("INSERT INTO companies(id,name,ats_type,board_slug) VALUES(99,'Existing Mercor','ashby','mercor')")
            conn.commit()
            from scripts.import_missing_boards import import_boards
            import_boards(conn)
            self.assertEqual(conn.execute("SELECT id,name FROM companies WHERE ats_type='ashby' AND board_slug='mercor'").fetchall(), [(99, 'Existing Mercor')])
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM companies').fetchone()[0], 30)
            import_boards(conn)
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM companies').fetchone()[0], 30)

    def test_major_company_catalog_is_idempotent_and_preserves_cvent_subscriptions(self):
        with closing(sqlite3.connect(':memory:')) as conn:
            conn.execute('PRAGMA foreign_keys=ON')
            conn.executescript(SCHEMA)
            # Simulate an existing installation immediately before migration 007.
            conn.execute('CREATE TABLE schema_migrations(name TEXT PRIMARY KEY, checksum TEXT NOT NULL)')
            import hashlib
            for path in sorted((Path(__file__).parents[1] / 'backend/migrations').glob('*.sql')):
                if path.name.startswith('007_'):
                    break
                sql = path.read_text(encoding='utf-8')
                conn.executescript(sql)
                conn.execute('INSERT INTO schema_migrations VALUES(?,?)',
                             (path.name, hashlib.sha256(sql.encode()).hexdigest()))
            conn.execute("INSERT INTO companies(id,name,ats_type,board_slug,career_source) VALUES(99,'Cvent','greenhouse','career-site-cvent','cvent')")
            conn.execute("INSERT INTO users(id,name,email,resume_text) VALUES(1,'Example','example@test.invalid','Python')")
            conn.execute("INSERT INTO company_subscriptions(user_id,company_id,subscribed_at) VALUES(1,99,'2026-10-15T00:00:00+00:00')")
            conn.commit()
            apply_migrations(conn)
            with redirect_stdout(io.StringIO()):
                seed_companies(conn)
                first = conn.execute('SELECT id,name,active,career_source FROM companies ORDER BY id').fetchall()
                seed_companies(conn)
            self.assertEqual(conn.execute('SELECT id,name,active,career_source FROM companies ORDER BY id').fetchall(), first)
            self.assertEqual(conn.execute("SELECT id FROM companies WHERE career_source='cvent'").fetchall(), [(99,)])
            self.assertEqual(conn.execute('SELECT user_id,company_id FROM company_subscriptions').fetchall(), [(1, 99)])
            sources = dict(conn.execute('SELECT career_source,active FROM companies WHERE career_source IS NOT NULL'))
            for key in ('pwc', 'google', 'amazon', 'apple', 'netflix', 'microsoft', 'meta'):
                self.assertIn(key, sources)
            self.assertEqual(sources['microsoft'], 1)
            self.assertEqual(sources['meta'], 1)
            self.assertEqual(conn.execute('PRAGMA foreign_key_check').fetchall(), [])
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute("INSERT INTO companies(name,ats_type,board_slug,career_source) VALUES('Duplicate','greenhouse','duplicate','pwc')")

    def test_postman_source_change_keeps_id_subscriptions_and_is_idempotent(self):
        with closing(sqlite3.connect(':memory:')) as conn:
            conn.execute('PRAGMA foreign_keys=ON')
            conn.executescript(SCHEMA)
            apply_migrations(conn)
            conn.execute("INSERT INTO companies(id,name,ats_type,board_slug) VALUES(6,'Postman','greenhouse','postman')")
            conn.execute("INSERT INTO users(id,name,email,resume_text) VALUES(1,'Example','example@test.invalid','Python')")
            conn.execute("INSERT INTO company_subscriptions(user_id,company_id,subscribed_at) VALUES(1,6,'2026-10-10T00:00:00+00:00')")
            with redirect_stdout(io.StringIO()):
                seed_companies(conn)
                seed_companies(conn)
            self.assertEqual(conn.execute("SELECT id,career_source FROM companies WHERE name='Postman'").fetchall(),
                             [(6, 'postman')])
            self.assertEqual(conn.execute('SELECT user_id,company_id FROM company_subscriptions').fetchall(), [(1, 6)])
            self.assertEqual(conn.execute("SELECT name FROM companies WHERE career_source IN ('cvent','zs') ORDER BY name").fetchall(),
                             [('Cvent',), ('ZS',)])
            self.assertEqual(conn.execute('PRAGMA foreign_key_check').fetchall(), [])

    def test_new_companies_are_seeded_once_without_replacing_existing_company(self):
        with closing(sqlite3.connect(":memory:")) as conn:
            conn.executescript(SCHEMA)
            apply_migrations(conn)
            conn.execute("INSERT INTO companies(name,ats_type,board_slug) VALUES('Existing name','lever','meesho')")
            original = conn.execute("SELECT id,name FROM companies WHERE board_slug='meesho'").fetchone()
            with redirect_stdout(io.StringIO()):
                seed_companies(conn)
                first_count = conn.execute("SELECT COUNT(*) FROM companies").fetchone()[0]
                seed_companies(conn)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM companies").fetchone()[0], first_count)
            self.assertEqual(conn.execute("SELECT id,name FROM companies WHERE board_slug='meesho'").fetchone(), original)
            self.assertEqual(conn.execute("SELECT name,ats_type,board_slug,active FROM companies WHERE board_slug='arcesiumllc'").fetchall(),
                             [('Arcesium', 'greenhouse', 'arcesiumllc', 1)])
            self.assertEqual(conn.execute("SELECT name,ats_type,board_slug,active FROM companies WHERE board_slug='apollo'").fetchall(),
                             [('Apollo.io', 'ashby', 'apollo', 1)])
            fetched_companies = {
                name: (ats_type, board_slug, active)
                for name, ats_type, board_slug, active in conn.execute(
                    "SELECT name,ats_type,board_slug,active FROM companies WHERE name IN ("
                    "'Mercor','Mirendil','Mavria','Rox','Daylight Security','Coframe','Pliant','Traversal',"
                    "'Northwood Space','Serval','Wabi','Infisical','Hyperbolic','Hex','General Compute',"
                    "'Whop','Legora','Blacksmith','Helicon','Town','Greptile','Modal','Causa Prima',"
                    "'Mecka','Vesta','Preference Model','Siena AI','Melius','Namespace','Armadin')")
            }
            self.assertEqual(len(fetched_companies), 30)
            self.assertTrue(all(active == 1 for _, _, active in fetched_companies.values()))
            self.assertEqual(fetched_companies['Daylight Security'][:2], ('greenhouse', 'daylightsecurity'))
            self.assertEqual(fetched_companies['Wabi'][:2], ('ashby', 'wabi'))
            self.assertEqual(set(row[0] for row in conn.execute('SELECT career_source FROM companies WHERE career_source IS NOT NULL')), set(SOURCES))
            self.assertEqual(conn.execute("SELECT name,active FROM companies WHERE career_source IN ('icici','futuresfirst') ORDER BY name").fetchall(),
                             [('Futures First', 1), ('ICICI Bank', 1)])
            self.assertEqual(conn.execute("SELECT name,active FROM companies WHERE career_source IN ('wipro','jpmorgan') ORDER BY name").fetchall(),
                             [('JPMorgan Chase', 1), ('Wipro', 1)])
            self.assertEqual({key for key, active in conn.execute(
                'SELECT career_source,active FROM companies WHERE career_source IS NOT NULL AND active=1')
                if key in VERIFIED_WORLDWIDE_SOURCES}, set(VERIFIED_WORLDWIDE_SOURCES))

    def test_verified_source_activation_preserves_other_disabled_companies(self):
        with closing(sqlite3.connect(':memory:')) as conn:
            conn.executescript(SCHEMA)
            apply_migrations(conn)
            with redirect_stdout(io.StringIO()):
                seed_companies(conn)
            identities = dict(conn.execute("SELECT career_source,id FROM companies WHERE career_source IN ('circle','microsoft','meta','paradox','futuresfirst','icici')"))
            conn.execute("UPDATE companies SET active=0 WHERE career_source IN ('wipro','jpmorgan','pwc','circle','microsoft','meta','paradox','futuresfirst','icici')")
            with redirect_stdout(io.StringIO()):
                seed_companies(conn)
                seed_companies(conn)
            states = dict(conn.execute('SELECT career_source,active FROM companies WHERE career_source IS NOT NULL'))
            self.assertEqual(states['wipro'], 1)
            self.assertEqual(states['jpmorgan'], 1)
            for key in ('xapo', 'counterpart', 'clearer', 'metabase', 'coinmarketcap',
                        'superside', 'fingerprint', 'vrchat', 'kinsta', 'raya', 'circle', 'microsoft', 'meta', 'paradox', 'futuresfirst', 'icici'):
                self.assertEqual(states[key], 1)
            self.assertEqual(dict(conn.execute("SELECT career_source,id FROM companies WHERE career_source IN ('circle','microsoft','meta','paradox','futuresfirst','icici')")), identities)
            for key in ('pwc', 'clutch'):
                self.assertEqual(states[key], 0)

    def test_offline_import_backs_up_before_migration_without_overwriting_backups(self):
        with tempfile.TemporaryDirectory(dir=Path(__file__).parent, prefix='tmp-company-') as directory:
            database = Path(directory) / 'jobs.db'
            with closing(sqlite3.connect(database)) as conn:
                conn.executescript(SCHEMA)
                conn.execute("INSERT INTO companies(name,ats_type,board_slug) VALUES('Original','lever','original')")
                conn.commit()
            fixed = datetime(2026, 10, 10, tzinfo=timezone.utc)
            with patch.object(importer.pipeline, 'DB_PATH', str(database)), \
                    patch.object(importer, 'datetime') as clock, redirect_stdout(io.StringIO()):
                clock.now.return_value = fixed
                self.assertEqual(importer.main(), 0)
                backup = next((Path(directory) / 'backups').glob('*.db'))
                previous_bytes = backup.read_bytes()
                self.assertEqual(importer.main(), 1)  # Same timestamp cannot overwrite a backup.
                self.assertEqual(backup.read_bytes(), previous_bytes)
            with closing(sqlite3.connect(backup)) as saved, closing(sqlite3.connect(database)) as current:
                self.assertEqual(saved.execute('SELECT name FROM companies').fetchall(), [('Original',)])
                self.assertNotIn('career_source', [row[1] for row in saved.execute('PRAGMA table_info(companies)')])
                self.assertEqual(current.execute("SELECT id,name FROM companies WHERE board_slug='original'").fetchall(), [(1, 'Original')])
                migration_dir = Path(__file__).parents[1] / 'backend' / 'migrations'
                expected = sorted(path.name for path in migration_dir.glob('*.sql'))
                applied = [row[0] for row in current.execute('SELECT name FROM schema_migrations ORDER BY name')]
                self.assertEqual(applied, expected)

    def test_source_extension_preserves_existing_source_and_constraints(self):
        import hashlib
        with closing(sqlite3.connect(':memory:')) as conn:
            conn.executescript(SCHEMA)
            conn.execute('CREATE TABLE schema_migrations(name TEXT PRIMARY KEY, checksum TEXT NOT NULL)')
            for path in sorted((Path(__file__).parents[1] / 'backend' / 'migrations').glob('*.sql')):
                if path.name.startswith('006_'):
                    break
                sql = path.read_text(encoding='utf-8')
                conn.executescript(sql)
                conn.execute('INSERT INTO schema_migrations VALUES(?,?)',
                             (path.name, hashlib.sha256(sql.encode()).hexdigest()))
            conn.execute("INSERT INTO companies(id,name,ats_type,board_slug,career_source) VALUES(7,'Wipro','greenhouse','career-site-wipro','wipro')")
            conn.commit()
            apply_migrations(conn)
            apply_migrations(conn)
            self.assertEqual(conn.execute('SELECT career_source,career_source_legacy FROM companies WHERE id=7').fetchone(),
                             ('wipro', 'wipro'))
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM companies WHERE board_slug IN ('shipbobinc','clickhouse')").fetchone()[0], 2)
            self.assertEqual(conn.execute("SELECT active FROM companies WHERE career_source='kong'").fetchone(), (1,))
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute("INSERT INTO companies(name,ats_type,board_slug,career_source) VALUES('Invalid','greenhouse','invalid','unknown')")
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute("INSERT INTO companies(name,ats_type,board_slug,career_source) VALUES('Duplicate','greenhouse','duplicate','wipro')")

    def test_catalog_key_collision_is_explicit_and_preserves_the_existing_record(self):
        with closing(sqlite3.connect(':memory:')) as conn:
            conn.executescript(SCHEMA)
            apply_migrations(conn)
            conn.execute("INSERT INTO companies(name,ats_type,board_slug) VALUES('Existing','greenhouse','career-site-icici')")
            with self.assertRaisesRegex(ValueError, 'conflicts'):
                seed_companies(conn)
            self.assertEqual(conn.execute("SELECT name,career_source FROM companies WHERE board_slug='career-site-icici'").fetchall(), [('Existing', None)])
