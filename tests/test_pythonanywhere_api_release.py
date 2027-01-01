"""Offline checks for console-free hosted release activation."""

import hashlib
from contextlib import closing
from io import BytesIO, StringIO
import json
import os
import runpy
import sqlite3
import subprocess
import sys
from subprocess import CompletedProcess
from pathlib import Path, PurePosixPath
import tempfile
import time
import unittest
from unittest.mock import MagicMock, patch
import zipfile

from scripts import deploy_pythonanywhere_api as api
from scripts import deploy_pythonanywhere as migration
from scripts import hosted_release as release
from scripts import drive_backup

SHA = 'a' * 40
RUN = 'b' * 32


class ReleaseTests(unittest.TestCase):
    def test_this_repository_fits_the_hosted_release_limits(self):
        # The host checks these only during a deployment, after every test has passed.
        listed = subprocess.run(['git', 'ls-files', '-z', 'backend', 'frontend', 'scripts'], cwd=api.ROOT,
                                capture_output=True, check=True, timeout=15).stdout.split(b'\0')
        paths = [api.ROOT / os.fsdecode(name) for name in listed if name]
        self.assertLessEqual(len(paths), release.MAX_FILES)
        self.assertLessEqual(sum(path.stat().st_size for path in paths), release.MAX_EXTRACTED_BYTES)

    def test_wsgi_disables_bytecode_before_loading_hosted_application(self):
        def load_application():
            self.assertTrue(sys.dont_write_bytecode)
            return 'hosted app'

        loader = MagicMock(application=load_application)
        with patch.dict(sys.modules, {'scripts.hosted_release': loader}), \
                patch.object(sys, 'dont_write_bytecode', False):
            namespace = runpy.run_path(str(Path(__file__).resolve().parents[1] / 'wsgi.py'))
        self.assertEqual(namespace['application'], 'hosted app')

    def test_cleanup_preserves_active_pending_and_shared_data(self):
        with tempfile.TemporaryDirectory(dir='tests') as directory:
            root = Path(directory).resolve()
            releases = root / '.releases'
            releases.mkdir()
            for index, letter in enumerate('abcdef'):
                revision = releases / (letter * 40)
                revision.mkdir()
                (revision / 'app.py').write_text('code')
                os.utime(revision, ns=(index + 1, index + 1))
            data = root / 'data'
            data.mkdir()
            (data / 'jobs.db').write_bytes(b'protected')
            (releases / 'unknown.staging').mkdir()
            with patch.object(release, 'ROOT', root), patch.object(release, 'RELEASES', releases):
                release._release_cleanup('a' * 40, 'b' * 40)
            self.assertEqual({entry.name for entry in releases.iterdir()},
                             {letter * 40 for letter in 'ab'} | {'unknown.staging'})
            self.assertEqual((data / 'jobs.db').read_bytes(), b'protected')

    def test_cleanup_without_active_revision_preserves_everything(self):
        with tempfile.TemporaryDirectory(dir='tests') as directory:
            root = Path(directory).resolve()
            releases = root / '.releases'
            releases.mkdir()
            (releases / SHA).mkdir()
            with patch.object(release, 'ROOT', root), patch.object(release, 'RELEASES', releases):
                release._release_cleanup(None, SHA)
                with self.assertRaisesRegex(ValueError, 'Active release'):
                    release._release_cleanup('c' * 40, SHA)
            self.assertTrue((releases / SHA).is_dir())

    def test_cleanup_failure_is_not_silenced(self):
        with tempfile.TemporaryDirectory(dir='tests') as directory:
            root = Path(directory).resolve()
            releases = root / '.releases'
            releases.mkdir()
            for letter in 'abcde':
                (releases / (letter * 40)).mkdir()
            with patch.object(release, 'ROOT', root), patch.object(release, 'RELEASES', releases), \
                    patch.object(release.shutil, 'rmtree', side_effect=OSError('failed')):
                with self.assertRaises(OSError):
                    release._release_cleanup('a' * 40, 'b' * 40)

    def test_backup_accepts_measured_latency_but_still_rejects_deadline_and_corruption(self):
        for elapsed, check, error in ((91, 'ok', None), (121, 'ok', 'time budget'),
                                      (91, 'corrupt', 'integrity check')):
            with self.subTest(elapsed=elapsed, check=check), tempfile.TemporaryDirectory(dir='tests') as directory:
                root = Path(directory)
                source, target = MagicMock(), MagicMock()
                target.execute.return_value.fetchone.return_value = (check,)
                with patch.object(migration.time, 'time', return_value=1000) as clock, \
                        patch.object(migration.sqlite3, 'connect', side_effect=[source, target]):
                    def finish(*args, **kwargs):
                        clock.return_value = 1000 + elapsed
                        kwargs['progress'](sqlite3.SQLITE_DONE, 0, 20000)
                    source.backup.side_effect = finish
                    if error:
                        with self.assertRaisesRegex(RuntimeError, error):
                            migration.backup_database(root / 'jobs.db', 'test', 1300, root / 'backups')
                        self.assertEqual(list((root / 'backups').glob('*.db')), [])
                    else:
                        saved = migration.backup_database(root / 'jobs.db', 'test', 1300, root / 'backups')
                        self.assertTrue(saved.is_file())
                        target.execute.assert_called_once_with('PRAGMA quick_check')
                source.close.assert_called_once()
                target.close.assert_called_once()

    def test_activation_allows_the_full_migration_window(self):
        helper = MagicMock()
        app = object()
        with patch.object(Path, 'exists', return_value=True), \
                patch.object(release, '_json_file', side_effect=[{'sha': 'c' * 40}, self.request()]), \
                patch.object(release, '_pipeline_lock'), \
                patch.object(release, '_extract', return_value=release.RELEASES / SHA), \
                patch.object(release, '_migration_module', return_value=helper), \
                patch.object(release, '_atomic_json'), patch.object(release, '_preflight'), \
                patch.object(release, '_import_application', return_value=app), \
                patch.object(release, '_publish_static') as publish_static, \
                patch.object(release.time, 'time', return_value=1000):
            self.assertIs(release.application(), app)
            publish_static.assert_called_once_with(release.RELEASES / SHA)
        self.assertEqual(helper.migrate_pending.call_args.kwargs['deadline'],
                         1000 + migration.MAX_MIGRATION_SECONDS)

    def request(self, archive_hash='c' * 64):
        return {'sha': SHA, 'archive_sha256': archive_hash, 'run_id': RUN}

    def test_invalid_metadata_and_archive_do_not_activate(self):
        with tempfile.TemporaryDirectory(dir='tests') as directory:
            root = Path(directory)
            data = root / 'data'
            data.mkdir()
            archive = data / 'deploy-release.zip'
            archive.write_bytes(b'not a release')
            with patch.object(release, 'ROOT', root), patch.object(release, 'DATA', data), \
                    patch.object(release, 'RELEASES', root / '.releases'), patch.object(release, 'ARCHIVE', archive):
                with self.assertRaisesRegex(ValueError, 'checksum'):
                    release._extract(self.request())
                self.assertFalse((root / '.releases').exists())
                with self.assertRaisesRegex(ValueError, 'revision'):
                    release._metadata({'sha': '../outside'})

    def test_valid_archive_extracts_only_inside_versioned_release(self):
        with tempfile.TemporaryDirectory(dir='tests') as directory:
            root = Path(directory)
            data = root / 'data'
            data.mkdir()
            archive_path = data / 'deploy-release.zip'
            output = BytesIO()
            with zipfile.ZipFile(output, 'w') as archive:
                for name in ('backend/app.py', 'backend/migrate.py',
                             'frontend/templates/index.html', 'frontend/static/main.css'):
                    archive.writestr(name, 'safe content')
            payload = output.getvalue()
            archive_path.write_bytes(payload)
            with patch.object(release, 'ROOT', root), patch.object(release, 'DATA', data), \
                    patch.object(release, 'RELEASES', root / '.releases'), \
                    patch.object(release, 'ARCHIVE', archive_path), \
                    patch.object(Path, 'symlink_to') as symlink:
                target = release._extract(self.request(hashlib.sha256(payload).hexdigest()))
            self.assertEqual(target, root / '.releases' / SHA)
            self.assertEqual((target / 'backend/app.py').read_text(), 'safe content')
            self.assertEqual(symlink.call_count, 2)

    def test_archive_reuses_only_an_unchanged_location_reference(self):
        with tempfile.TemporaryDirectory(dir='tests') as directory:
            root = Path(directory)
            source = root / release.LOCATION_REFERENCE
            source.parent.mkdir()
            source.write_bytes(b'geographic reference fixture')
            commands = [MagicMock(stdout=SHA + '\n'), MagicMock(stdout=''),
                        MagicMock(stdout=release.LOCATION_REFERENCE.encode() + b'\0')]
            for status in (0, 1):
                with self.subTest(status=status), patch.object(api, 'ROOT', root), \
                        patch.object(api.subprocess, 'run', side_effect=[*commands, CompletedProcess([], status)]):
                    payload = api.release_archive(SHA, active_sha='d' * 40)
                with zipfile.ZipFile(BytesIO(payload)) as archive:
                    if status == 0:
                        self.assertEqual(archive.namelist(), [release.LOCATION_REFERENCE_PROOF])
                        self.assertEqual(archive.read(release.LOCATION_REFERENCE_PROOF).decode(),
                                         hashlib.sha256(source.read_bytes()).hexdigest())
                    else:
                        self.assertEqual(archive.namelist(), [release.LOCATION_REFERENCE])

    def test_reused_reference_requires_matching_active_contents(self):
        for matches in (True, False):
            with self.subTest(matches=matches), tempfile.TemporaryDirectory(dir='tests') as directory:
                root = Path(directory).resolve()
                archive_path = root / 'release.zip'
                releases = root / '.releases'
                active_sha = 'd' * 40
                reference = releases / active_sha / release.LOCATION_REFERENCE
                reference.parent.mkdir(parents=True)
                reference.write_bytes(b'active geography')
                checksum = hashlib.sha256(reference.read_bytes() if matches else b'different geography').hexdigest()
                with zipfile.ZipFile(archive_path, 'w') as archive:
                    for name in ('backend/app.py', 'backend/migrate.py',
                                 'frontend/templates/index.html', 'frontend/static/main.css'):
                        archive.writestr(name, 'safe content')
                    archive.writestr(release.LOCATION_REFERENCE_PROOF, checksum)
                request = self.request(hashlib.sha256(archive_path.read_bytes()).hexdigest())
                with patch.object(release, 'ROOT', root), patch.object(release, 'DATA', root / 'data'), \
                        patch.object(release, 'RELEASES', releases), patch.object(release, 'ARCHIVE', archive_path), \
                        patch.object(Path, 'symlink_to'):
                    if matches:
                        target = release._extract(request, active_sha=active_sha)
                        self.assertTrue((target / release.LOCATION_REFERENCE).samefile(reference))
                    else:
                        with self.assertRaisesRegex(ValueError, 'location reference checksum'):
                            release._extract(request, active_sha=active_sha)
                        self.assertFalse((releases / SHA).exists())

    def test_traversal_entry_is_rejected_before_activation(self):
        with tempfile.TemporaryDirectory(dir='tests') as directory:
            root = Path(directory)
            data = root / 'data'
            data.mkdir()
            archive_path = data / 'deploy-release.zip'
            output = BytesIO()
            with zipfile.ZipFile(output, 'w') as archive:
                archive.writestr('backend/../../outside.py', 'unsafe')
            payload = output.getvalue()
            archive_path.write_bytes(payload)
            with patch.object(release, 'ROOT', root), patch.object(release, 'DATA', data), \
                    patch.object(release, 'RELEASES', root / '.releases'), \
                    patch.object(release, 'ARCHIVE', archive_path):
                with self.assertRaisesRegex(ValueError, 'unsafe path'):
                    release._extract(self.request(hashlib.sha256(payload).hexdigest()))
            self.assertFalse((root / '.releases' / SHA).exists())
            self.assertFalse((root / 'outside.py').exists())

    def test_migration_helper_comes_from_release_not_old_host_checkout(self):
        with tempfile.TemporaryDirectory(dir='tests') as directory:
            root = Path(directory)
            helper = root / 'scripts/deploy_pythonanywhere.py'
            helper.parent.mkdir()
            helper.write_text('def migrate_pending(*, runtime_root):\n    return runtime_root\n', encoding='utf-8')
            with patch.object(api.legacy, 'migrate_pending', side_effect=AssertionError('old host helper used')):
                module = release._migration_module(root)
                self.assertEqual(module.migrate_pending(runtime_root=root), root)

    def test_preflight_uses_configured_virtualenv_python(self):
        with tempfile.TemporaryDirectory(dir='tests') as directory:
            root = Path(directory)
            python = root / '.venv/bin/python'
            python.parent.mkdir(parents=True)
            python.write_bytes(b'local test executable placeholder')
            candidate = root / '.releases' / SHA
            with patch.object(release, 'ROOT', root), patch.object(release.subprocess, 'run') as command:
                command.return_value.returncode = 0
                release._preflight(candidate)
            self.assertEqual(command.call_args.args[0][0], str(python))
            self.assertEqual(command.call_args.kwargs['cwd'], root)

    def test_failed_preparation_keeps_previous_release_and_records_safe_status(self):
        with tempfile.TemporaryDirectory(dir='tests') as directory:
            root = Path(directory)
            data = root / 'data'
            data.mkdir()
            (data / 'active-release.json').write_text(json.dumps({'sha': 'c' * 40}), encoding='utf-8')
            (data / 'deploy-request.json').write_text(json.dumps(self.request()), encoding='utf-8')
            old_app = object()
            with patch.object(release, 'ROOT', root), patch.object(release, 'DATA', data), \
                    patch.object(release, 'RELEASES', root / '.releases'), \
                    patch.object(release, 'ACTIVE', data / 'active-release.json'), \
                    patch.object(release, 'REQUEST', data / 'deploy-request.json'), \
                    patch.object(release, 'STATUS', data / 'deployment-status.json'), \
                    patch.object(release, '_pipeline_lock', side_effect=OSError('private detail')), \
                    patch.object(release, '_import_application', return_value=old_app) as imported:
                with self.assertLogs(release.logger, level='ERROR') as logs:
                    self.assertIs(release.application(), old_app)
            self.assertNotIn('private detail', ' '.join(logs.output))
            self.assertEqual(imported.call_args.args[0], root / '.releases' / ('c' * 40))
            self.assertEqual(json.loads((data / 'active-release.json').read_text())['sha'], 'c' * 40)
            status = json.loads((data / 'deployment-status.json').read_text())
            self.assertEqual(status, {'run_id': RUN, 'sha': SHA, 'success': False,
                                      'stage': 'extract', 'error_code': 'OSError'})


    def test_backup_io_error_records_failure_and_retains_previous_release(self):
        old_sha = 'c' * 40
        old_app = object()
        helper = MagicMock()
        helper.migrate_pending.side_effect = sqlite3.OperationalError('private disk path')
        with patch.object(Path, 'exists', return_value=True), \
                patch.object(release, '_json_file', side_effect=[{'sha': old_sha}, self.request()]), \
                patch.object(release, '_pipeline_lock'), \
                patch.object(release, '_extract', return_value=release.RELEASES / SHA), \
                patch.object(release, '_migration_module', return_value=helper), \
                patch.object(release, '_atomic_json') as write, \
                patch.object(release, '_preflight') as preflight, \
                patch.object(release, '_import_application', return_value=old_app) as imported, \
                self.assertLogs(release.logger, level='ERROR') as logs:
            self.assertIs(release.application(), old_app)
        write.assert_called_once_with(release.STATUS, {
            'run_id': RUN, 'sha': SHA, 'success': False,
            'stage': 'migrations', 'error_code': 'OperationalError'})
        imported.assert_called_once_with(release.RELEASES / old_sha)
        preflight.assert_not_called()
        self.assertNotIn('private disk path', ' '.join(logs.output))

    def test_migration_sqlite_diagnostics_are_safe_and_keep_old_release(self):
        # Real sqlite exceptions establish the runtime's diagnostic attributes.
        conn = sqlite3.connect(':memory:')
        try:
            with self.assertRaises(sqlite3.OperationalError) as raised:
                conn.execute('SELECT * FROM synthetic_private_table')
            error = raised.exception
        finally:
            conn.close()
        self.assertEqual((error.sqlite_errorname, error.sqlite_errorcode), ('SQLITE_ERROR', sqlite3.SQLITE_ERROR))
        error.deployment_migration_step = 'backup'
        helper = MagicMock()
        helper.migrate_pending.side_effect = error
        old_app = object()
        with patch.object(Path, 'exists', return_value=True), \
                patch.object(release, '_json_file', side_effect=[{'sha': 'c' * 40}, self.request()]), \
                patch.object(release, '_pipeline_lock'), \
                patch.object(release, '_extract', return_value=release.RELEASES / SHA), \
                patch.object(release, '_migration_module', return_value=helper), \
                patch.object(release, '_atomic_json') as write, \
                patch.object(release, '_preflight') as preflight, \
                patch.object(release, '_import_application', return_value=old_app), \
                self.assertLogs(release.logger, level='ERROR') as logs:
            self.assertIs(release.application(), old_app)
        status = write.call_args.args[1]
        self.assertEqual(status['migration_step'], 'backup')
        self.assertEqual(status['sqlite_errorname'], 'SQLITE_ERROR')
        self.assertEqual(status['sqlite_errorcode'], sqlite3.SQLITE_ERROR)
        self.assertFalse(status['success'])
        self.assertNotIn('synthetic_private_table', json.dumps(status) + '\n'.join(logs.output))
        preflight.assert_not_called()


class ApiTests(unittest.TestCase):
    def response(self, status=200, content=b''):
        response = MagicMock()
        response.__enter__.return_value = response
        response.status_code = status
        response.iter_content.return_value = [content]
        return response

    def test_upload_order_and_verified_activation(self):
        body = b'archive'
        status = json.dumps({'run_id': RUN, 'sha': SHA, 'success': True, 'stage': None}).encode()
        requirements = (api.ROOT / 'requirements.txt').read_bytes()
        responses = [self.response(content=requirements), self.response(404),
                     self.response(content=b'previous entry'), self.response(201),
                     self.response(201), self.response(201), self.response(201),
                     self.response(200), self.response(200), self.response(content=status)]
        session = MagicMock()
        session.__enter__.return_value = session
        session.request.side_effect = responses
        with patch.dict(os.environ, {'PYTHONANYWHERE_API_TOKEN': 'synthetic-token'}), \
                patch.object(api, 'release_archive', return_value=body), \
                patch.object(api.requests, 'Session', return_value=session), \
                patch.object(api.uuid, 'uuid4') as uuid:
            uuid.return_value.hex = RUN
            self.assertEqual(api.deploy(SHA), 0)
        calls = session.request.call_args_list
        self.assertEqual([call.args[0] for call in calls],
                         ['GET', 'GET', 'GET', 'POST', 'POST', 'POST', 'POST', 'POST', 'POST', 'GET'])
        self.assertIn('deployment-backups', calls[3].args[1])
        self.assertIn('hosted_release.py', calls[4].args[1])
        self.assertIn('deploy-release.zip', calls[5].args[1])
        self.assertEqual(calls[5].kwargs['timeout'], (90, 90))
        self.assertTrue(all(call.kwargs['timeout'] == (10, 30)
                            for index, call in enumerate(calls) if index != 5))
        self.assertIn('deploy-request.json', calls[6].args[1])
        self.assertIn('wsgi.py', calls[7].args[1])
        self.assertIn('/reload/', calls[8].args[1])
        metadata = json.loads(calls[6].kwargs['files']['content'][1])
        self.assertEqual(metadata['archive_sha256'], hashlib.sha256(body).hexdigest())

    def reload_session(self, reload_response, statuses):
        session = MagicMock()
        session.__enter__.return_value = session
        requirements = (api.ROOT / 'requirements.txt').read_bytes()
        session.request.side_effect = [
            self.response(content=requirements), self.response(404),
            self.response(content=b'previous entry'), self.response(201),
            self.response(201), self.response(201), self.response(201), self.response(200),
            reload_response, *statuses]
        return session

    def deploy_mock_session(self, session, clock):
        with patch.dict(os.environ, {'PYTHONANYWHERE_API_TOKEN': 'synthetic-token'}), \
                patch.object(api, 'release_archive', return_value=b'archive'), \
                patch.object(api.requests, 'Session', return_value=session), \
                patch.object(api.uuid, 'uuid4') as uuid, \
                patch.object(api.time, 'monotonic', side_effect=clock), \
                patch.object(api.time, 'sleep'):
            uuid.return_value.hex = RUN
            try:
                return api.deploy(SHA)
            finally:
                reloads = [call for call in session.request.call_args_list if '/reload/' in call.args[1]]
                self.assertEqual(len(reloads), 1)
                self.assertEqual(reloads[0].args[0], 'POST')
                self.assertEqual(reloads[0].kwargs['timeout'], (10, 30))
                self.assertTrue(all(call.args[0] == 'GET' for call in session.request.call_args_list[9:]))

    def test_uncertain_reload_confirms_matching_activation_without_resending(self):
        status = self.response(content=json.dumps({'run_id': RUN, 'sha': SHA, 'success': True}).encode())
        for error_type in (api.requests.ReadTimeout, api.requests.ConnectionError):
            with self.subTest(error=error_type.__name__):
                error = error_type('private-token-url')
                error.__cause__ = OSError('private-path')
                session = self.reload_session(error, [status])
                with self.assertLogs(api.logger, level='INFO') as logs:
                    self.assertEqual(self.deploy_mock_session(session, [0, 0]), 0)
                output = '\n'.join(logs.output)
                self.assertIn('error=' + error_type.__name__, output)
                self.assertIn('cause=OSError', output)
                self.assertIn('reload_acknowledged=False', output)
                self.assertNotIn('private-token-url', output)
                self.assertNotIn('private-path', output)
                self.assertNotIn('synthetic-token', output)
                self.assertEqual(session.request.call_count, 10)

    def test_uncertain_reload_ignores_old_status_until_current_run_is_confirmed(self):
        old = self.response(content=json.dumps({'run_id': 'c' * 32, 'sha': SHA, 'success': True}).encode())
        current = self.response(content=json.dumps({'run_id': RUN, 'sha': SHA, 'success': True}).encode())
        session = self.reload_session(api.requests.ReadTimeout(), [old, current])
        self.assertEqual(self.deploy_mock_session(session, [0, 0, 181]), 0)
        self.assertEqual(session.request.call_count, 11)

    def test_uncertain_reload_missing_or_old_status_expires_without_success(self):
        for response in (self.response(404), self.response(content=json.dumps(
                {'run_id': 'c' * 32, 'sha': SHA, 'success': True}).encode())):
            with self.subTest(status=response.status_code):
                session = self.reload_session(api.requests.ReadTimeout(), [response])
                with self.assertRaisesRegex(api.legacy.RemoteDeploymentError, 'deadline_expired') as raised:
                    self.deploy_mock_session(session, [0, 0, 241])
                self.assertEqual(raised.exception.stage, 'confirmation')
                self.assertEqual(session.request.call_count, 10)

    def test_uncertain_reload_cannot_accept_wrong_sha_or_invalid_status(self):
        for status in ({'run_id': RUN, 'sha': 'd' * 40, 'success': True},
                       {'run_id': RUN, 'sha': SHA, 'success': 'true'}):
            with self.subTest(status=status):
                session = self.reload_session(api.requests.ReadTimeout(), [
                    self.response(content=json.dumps(status).encode())])
                with self.assertRaisesRegex(api.legacy.RemoteDeploymentError, 'invalid_status'):
                    self.deploy_mock_session(session, [0, 0])

    def test_uncertain_reload_reports_confirmed_activation_failure(self):
        status = {'run_id': RUN, 'sha': SHA, 'success': False,
                  'stage': 'startup', 'error_code': 'RuntimeError'}
        session = self.reload_session(api.requests.ReadTimeout(), [
            self.response(content=json.dumps(status).encode())])
        self.assertEqual(self.deploy_mock_session(session, [0, 0]), 1)

    def test_ci_prints_validated_sqlite_diagnostics_and_rejects_private_values(self):
        base = dict(run_id=RUN, sha=SHA, success=False, stage='migrations',
                    error_code='OperationalError', migration_step='backup',
                    sqlite_errorname='SQLITE_READONLY', sqlite_errorcode=sqlite3.SQLITE_READONLY)
        session = self.reload_session(self.response(200), [
            self.response(content=json.dumps(base).encode())])
        with self.assertLogs(api.logger, level='ERROR') as logs:
            self.assertEqual(self.deploy_mock_session(session, [0, 0]), 1)
        output = '\n'.join(logs.output)
        self.assertIn('migration_step=backup', output)
        self.assertIn('sqlite_errorname=SQLITE_READONLY', output)
        self.assertIn('sqlite_errorcode=8', output)
        for mutation in (dict(migration_step='private-path'), dict(migration_step=[]),
                         dict(sqlite_errorname='SQLITE_private_credential'),
                         dict(sqlite_errorcode=True), dict(sqlite_errorcode=999999),
                         dict(sqlite_errorcode=sqlite3.SQLITE_BUSY)):
            with self.subTest(fields=mutation):
                status = dict(base, **mutation)
                session = self.reload_session(self.response(200), [
                    self.response(content=json.dumps(status).encode())])
                with self.assertRaisesRegex(api.legacy.RemoteDeploymentError, 'invalid_status'):
                    self.deploy_mock_session(session, [0, 0])

    def test_reload_http_rejection_stops_without_status_polling(self):
        session = self.reload_session(self.response(502), [])
        with self.assertRaisesRegex(api.legacy.RemoteDeploymentError, 'http_rejected') as raised:
            self.deploy_mock_session(session, [])
        self.assertEqual(raised.exception.http_status, 502)
        self.assertEqual(session.request.call_count, 9)

    def test_confirmation_network_failure_propagates_without_retry(self):
        session = self.reload_session(api.requests.ReadTimeout(), [api.requests.ConnectionError('private')])
        with self.assertRaisesRegex(api.legacy.RemoteDeploymentError, 'network_error') as raised:
            self.deploy_mock_session(session, [0, 0])
        self.assertEqual(raised.exception.stage, 'confirmation')
        self.assertEqual(session.request.call_count, 10)

    def test_dependency_mismatch_stops_before_upload(self):
        session = MagicMock()
        session.__enter__.return_value = session
        session.request.return_value = self.response(content=b'different requirements')
        with patch.dict(os.environ, {'PYTHONANYWHERE_API_TOKEN': 'synthetic-token'}), \
                patch.object(api, 'release_archive', return_value=b'archive'), \
                patch.object(api.requests, 'Session', return_value=session):
            with self.assertRaisesRegex(api.legacy.RemoteDeploymentError, 'manual_dependency_install_required'):
                api.deploy(SHA)
        self.assertEqual(session.request.call_count, 1)

    def test_migration_command_runs_from_release_directory(self):
        runtime_root = Path('tests/release-simulation')
        with patch.object(migration, 'pending_migrations', side_effect=[[Path('013.sql')], []]), \
                patch.object(migration, 'backup_database'), \
                patch.object(migration.subprocess, 'run') as command:
            applied = migration.migrate_pending(database=Path('tests/jobs.db'),
                                                migration_dir=runtime_root / 'backend/migrations',
                                                deadline=migration.time.time() + 30,
                                                runtime_root=runtime_root,
                                                python_executable=Path('tests/venv/python'))
        self.assertEqual(applied, ['013.sql'])
        self.assertEqual(command.call_args.kwargs['cwd'], runtime_root)
        self.assertEqual(command.call_args.args[0][0], str(Path('tests/venv/python')))


class OffhostBackupTests(unittest.TestCase):
    def fixture(self, root):
        data = root / 'data'
        data.mkdir()
        database = data / 'jobs.db'
        with closing(sqlite3.connect(database)) as conn:
            conn.execute('CREATE TABLE schema_migrations(name TEXT, checksum TEXT)')
        candidate = root / '.releases' / SHA
        (candidate / 'backend').mkdir(parents=True)
        (candidate / 'backend/migrate.py').write_text(
            "def apply_migrations(conn):\n"
            "    with conn:\n"
            "        conn.execute('BEGIN IMMEDIATE')\n"
            "        conn.execute('CREATE TABLE added(id INTEGER)')\n", encoding='utf-8')
        request = dict(sha=SHA, run_id=RUN, archive_sha256='c' * 64)
        return data, database, candidate, request

    def test_console_requires_exact_snapshot_and_drive_file_receipt(self):
        expected = dict(run_id=RUN, verified=True, sha=SHA, bytes=8192, sha256='c' * 64)
        for mutation in (dict(sha='d' * 40), dict(verified=False), dict(drive_file_id='bad'), dict(bytes=1)):
            with self.subTest(mutation=mutation):
                stream = StringIO(json.dumps({**expected, 'drive_file_id': 'drive_file_123', **mutation}) + '\n')
                with patch.object(release.sys, 'stdin', stream), \
                        patch.object(release.select, 'select', return_value=([stream], [], [])):
                    with self.assertRaises(ValueError):
                        release._console_message(expected, time.monotonic() + 10, drive_backup=True)
        stream = StringIO(json.dumps(dict(expected, drive_file_id='drive_file_123')) + '\n')
        with patch.object(release.sys, 'stdin', stream), \
                patch.object(release.select, 'select', return_value=([stream], [], [])):
            self.assertEqual(release._console_message(expected, time.monotonic() + 10, True), 'drive_file_123')

    def test_missing_console_receipt_expires(self):
        with self.assertRaises(TimeoutError):
            release._console_message({}, time.monotonic() - 1)

    def test_migration_holds_real_sqlite_lock_until_drive_acknowledgement(self):
        with tempfile.TemporaryDirectory(dir='tests') as folder:
            root = Path(folder).resolve()
            data, database, candidate, request = self.fixture(root)
            helper = MagicMock()
            helper.pending_migrations.side_effect = [[Path('001.sql')], []]
            def acknowledge(expected, deadline, drive_backup=False):
                self.assertTrue(drive_backup)
                self.assertEqual(expected['sha256'], hashlib.sha256(database.read_bytes()).hexdigest())
                competitor = sqlite3.connect(database, timeout=0)
                try:
                    with self.assertRaises(sqlite3.OperationalError):
                        competitor.execute('BEGIN IMMEDIATE')
                finally:
                    competitor.close()
                return 'drive_file_123'
            with patch.object(release, 'DATA', data), patch.object(release, '_migration_module', return_value=helper), \
                    patch.object(release, '_console_message', side_effect=acknowledge):
                receipt = release._drive_migrations(candidate, request, data / 'status.json', time.monotonic() + 10)
            self.assertEqual(receipt['drive_file_id'], 'drive_file_123')
            with closing(sqlite3.connect(database, timeout=0)) as conn:
                self.assertIsNotNone(conn.execute("SELECT name FROM sqlite_master WHERE name='added'").fetchone())
                conn.execute('BEGIN IMMEDIATE')

    def test_failed_drive_acknowledgement_never_runs_migration_and_closes_lock(self):
        with tempfile.TemporaryDirectory(dir='tests') as folder:
            data, database, candidate, request = self.fixture(Path(folder).resolve())
            helper = MagicMock()
            helper.pending_migrations.return_value = [Path('001.sql')]
            with patch.object(release, 'DATA', data), patch.object(release, '_migration_module', return_value=helper), \
                    patch.object(release, '_console_message', side_effect=ValueError('wrong receipt')):
                with self.assertRaises(ValueError):
                    release._drive_migrations(candidate, request, data / 'status.json', time.monotonic() + 10)
            with closing(sqlite3.connect(database, timeout=0)) as conn:
                self.assertIsNone(conn.execute("SELECT name FROM sqlite_master WHERE name='added'").fetchone())
                conn.execute('BEGIN IMMEDIATE')

    def test_no_pending_migration_never_requests_database_backup(self):
        helper = MagicMock()
        helper.pending_migrations.return_value = []
        with patch.object(release, '_migration_module', return_value=helper), \
                patch.object(release.sqlite3, 'connect') as connect:
            self.assertEqual(release._drive_migrations(Path('candidate'), {}, Path('status'), 1), {})
        connect.assert_not_called()

    def test_runner_rejects_short_corrupt_and_changed_snapshots(self):
        for kind in ('short', 'large', 'checksum', 'corrupt'):
            with self.subTest(kind=kind), tempfile.TemporaryDirectory(dir='tests') as folder:
                root = Path(folder)
                source = root / 'source.db'
                with closing(sqlite3.connect(source)) as conn:
                    conn.execute('CREATE TABLE schema_migrations(name TEXT)')
                content = source.read_bytes()
                proof = dict(bytes=len(content), sha256=hashlib.sha256(content).hexdigest())
                if kind == 'short':
                    content = content[:-1]
                elif kind == 'large':
                    content += b'x'
                elif kind == 'checksum':
                    proof['sha256'] = '0' * 64
                else:
                    content = b'x' * len(content)
                    proof['sha256'] = hashlib.sha256(content).hexdigest()
                result = MagicMock()
                result.iter_content.return_value = [content]
                with self.assertRaises((ValueError, sqlite3.Error)):
                    api._save_ci_backup(result, root / 'backup.db', proof, time.monotonic() + 10)


class DriveDeploymentTests(unittest.TestCase):
    def run_deployment(self, root, *, backup=True, drive_failure=False):
        (root / 'scripts').mkdir()
        (root / 'scripts/hosted_release.py').write_bytes(b'tested loader')
        (root / 'wsgi.py').write_bytes(b'tested entry')
        (root / 'requirements.txt').write_bytes(b'existing dependencies')
        source = root / 'source.db'
        with closing(sqlite3.connect(source)) as conn:
            conn.execute('CREATE TABLE schema_migrations(name TEXT)')
        content = source.read_bytes()
        proof = dict(sha=SHA, run_id=RUN, bytes=len(content), sha256=hashlib.sha256(content).hexdigest())
        stages = [dict(stage='upload_ready', sha=SHA, run_id=RUN)]
        if backup:
            stages.append(dict(stage='backup_ready', **proof))
        ready = dict(stage='ready_to_activate', sha=SHA, run_id=RUN)
        if backup:
            ready.update(drive_file_id='drive_file_123', backup_sha256=proof['sha256'], backup_bytes=proof['bytes'])
        stages.append(ready)
        activated = False
        session = MagicMock()
        session.__enter__.return_value = session
        session.headers = {}
        def call(method, url, **kwargs):
            nonlocal activated
            if method == 'POST':
                if url.endswith('/reload/'):
                    activated = True
                return ApiTests().response(200)
            if url.endswith('/requirements.txt'):
                value = b'existing dependencies'
            elif url.endswith('/active-release.json'):
                value = json.dumps({'sha': SHA if activated else 'c' * 40}).encode()
            elif '/deployment-offhost-' in url:
                value = json.dumps(stages.pop(0)).encode()
            elif url.endswith('/jobs.db'):
                value = content
            elif url.endswith('/deployment-status.json'):
                value = json.dumps(dict(sha=SHA, run_id=RUN, success=True)).encode()
            else:
                value = b'old tested entry'
            return ApiTests().response(content=value)
        session.request.side_effect = call
        drive = MagicMock()
        drive.__enter__.return_value = drive
        drive.upload.return_value = 'drive_file_123'
        if drive_failure:
            drive.upload.side_effect = ValueError('Drive verification rejected')
        settings = dict(GITHUB_ACTIONS='true', GITHUB_SHA=SHA, GITHUB_REF='refs/heads/main',
                        PYTHONANYWHERE_API_TOKEN='fake-hosting-token', PYTHONANYWHERE_CONSOLE_ID='123')
        with patch.dict(os.environ, settings), patch.object(api, 'ROOT', root), \
                patch.object(api.legacy, 'ROOT', PurePosixPath('/home/test/StudentConnect')), \
                patch.object(api.legacy, 'STATUS', PurePosixPath('/home/test/StudentConnect/data/deployment-status.json')), \
                patch.object(api, 'release_archive', return_value=b'tested archive'), \
                patch.object(api.requests, 'Session', return_value=session), \
                patch.object(api.uuid, 'uuid4') as uuid, patch.object(api.time, 'sleep'), \
                patch.object(drive_backup, 'DriveBackup', return_value=drive):
            uuid.return_value.hex = RUN
            if drive_failure:
                with self.assertRaisesRegex(ValueError, 'Drive verification rejected'):
                    api.deploy_drive(SHA)
            else:
                self.assertEqual(api.deploy_drive(SHA), 0)
        return session, drive

    def test_verified_drive_copy_gates_migration_ack_and_activation(self):
        with tempfile.TemporaryDirectory(dir='tests') as folder:
            session, drive = self.run_deployment(Path(folder).resolve())
        drive.upload.assert_called_once()
        calls = session.request.call_args_list
        acks = [json.loads(call.kwargs['data']['input']) for call in calls
                if call.args[0] == 'POST' and '/send_input/' in call.args[1]
                and call.kwargs['data']['input'].startswith('{')]
        self.assertEqual(len(acks), 2)
        self.assertEqual(acks[1]['drive_file_id'], 'drive_file_123')
        self.assertTrue(acks[1]['verified'])
        self.assertEqual(len([call for call in calls if call.args[1].endswith('/reload/')]), 1)

    def test_backup_failure_restores_app_without_publishing_activation_request(self):
        with tempfile.TemporaryDirectory(dir='tests') as folder:
            session, _ = self.run_deployment(Path(folder).resolve(), drive_failure=True)
        calls = session.request.call_args_list
        self.assertFalse(any(call.args[1].endswith('/deploy-request.json') for call in calls))
        self.assertTrue(any(call.kwargs.get('data', {}).get('input') == '\x03' for call in calls))
        self.assertEqual(len([call for call in calls if call.args[1].endswith('/enable/')]), 1)

    def test_code_only_deployment_does_not_download_or_upload_database(self):
        with tempfile.TemporaryDirectory(dir='tests') as folder:
            session, drive = self.run_deployment(Path(folder).resolve(), backup=False)
        drive.upload.assert_not_called()
        self.assertFalse(any(call.args[1].endswith('/jobs.db') for call in session.request.call_args_list))

    def test_local_fork_or_wrong_commit_cannot_start_deployment(self):
        base = dict(GITHUB_ACTIONS='true', GITHUB_SHA=SHA, GITHUB_REF='refs/heads/main')
        for mutation in (dict(GITHUB_ACTIONS='false'), dict(GITHUB_SHA='d' * 40),
                         dict(GITHUB_REF='refs/pull/1/merge')):
            with patch.dict(os.environ, dict(base, **mutation)), \
                    patch.object(api, 'release_archive') as archive, self.assertRaises(ValueError):
                api.deploy_drive(SHA)
            archive.assert_not_called()

    def test_cancellation_restores_app_even_if_console_interrupt_fails(self):
        settings = dict(GITHUB_ACTIONS='true', GITHUB_SHA=SHA, GITHUB_REF='refs/heads/main',
                        PYTHONANYWHERE_API_TOKEN='fake-token', PYTHONANYWHERE_CONSOLE_ID='123')
        session = MagicMock()
        session.__enter__.return_value = session
        session.post.side_effect = [api.requests.ConnectionError('private-context'), ApiTests().response(200)]
        with patch.dict(os.environ, settings), patch.object(api.requests, 'Session', return_value=session), \
                self.assertLogs(api.logger, level='ERROR') as logs:
            with self.assertRaises(api.legacy.RemoteDeploymentError):
                api.cancel_drive_deployment(SHA)
        self.assertEqual(session.post.call_count, 2)
        self.assertTrue(session.post.call_args.args[0].endswith('/enable/'))
        self.assertNotIn('private-context', '\n'.join(logs.output))


if __name__ == '__main__':
    unittest.main()
