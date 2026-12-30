"""Upload a tested web release through the PythonAnywhere Files API and reload it."""

import argparse
from contextlib import closing
import hashlib
from io import BytesIO
import json
import logging
import os
from pathlib import Path
import re
import shlex
import shutil
import sqlite3
import subprocess
import time
import uuid
import zipfile

import requests

from scripts import deploy_pythonanywhere as legacy
from scripts.hosted_release import LOCATION_REFERENCE, LOCATION_REFERENCE_PROOF

ROOT = Path(__file__).resolve().parents[1]
logger = logging.getLogger(__name__)
MAX_STATUS_BYTES = 2048


def release_archive(sha, *, active_sha=None):
    legacy.revision(sha)
    head = subprocess.run(['git', 'rev-parse', 'HEAD'], cwd=ROOT, capture_output=True,
                          text=True, check=True, timeout=15).stdout.strip()
    if head != sha:
        raise ValueError('Requested release does not match the checked-out commit')
    changes = subprocess.run(['git', 'status', '--porcelain', '--untracked-files=no'], cwd=ROOT,
                             capture_output=True, text=True, check=True, timeout=15).stdout
    if changes:
        raise ValueError('Release requires a clean tracked checkout')
    files = subprocess.run(['git', 'ls-files', '-z', 'backend', 'frontend', 'scripts'],
                           cwd=ROOT, capture_output=True, check=True, timeout=15).stdout.split(b'\0')
    reuse_location = False
    if active_sha is not None:
        legacy.revision(active_sha)
        difference = subprocess.run(['git', 'diff', '--quiet', active_sha, sha, '--', LOCATION_REFERENCE],
                                    cwd=ROOT, capture_output=True, timeout=15)
        if difference.returncode not in (0, 1):
            difference.check_returncode()
        reuse_location = difference.returncode == 0
    output = BytesIO()
    with zipfile.ZipFile(output, 'w', compression=zipfile.ZIP_DEFLATED) as archive:
        for name in files:
            if not name:
                continue
            relative = Path(os.fsdecode(name))
            # The offline ESCO review builder is excluded from production scoring.
            if relative.as_posix() == 'backend/taxonomy/esco-review-catalog.json':
                continue
            path = ROOT / relative
            if not path.is_file() or path.is_symlink():
                raise ValueError('Release contains a missing or linked tracked file')
            if reuse_location and relative.as_posix() == LOCATION_REFERENCE:
                with path.open('rb') as source:
                    archive.writestr(LOCATION_REFERENCE_PROOF, hashlib.file_digest(source, 'sha256').hexdigest())
                continue
            archive.write(path, relative.as_posix())
    return output.getvalue()


def _bounded(response, limit=MAX_STATUS_BYTES):
    result = bytearray()
    for chunk in response.iter_content(1024):
        result.extend(chunk)
        if len(result) > limit:
            raise legacy.RemoteDeploymentError('confirmation', 'oversized_response')
    return bytes(result)


def deploy(sha):
    legacy.revision(sha)
    token = os.environ.get('PYTHONANYWHERE_API_TOKEN', '').strip()
    if not token:
        raise ValueError('Configure PYTHONANYWHERE_API_TOKEN in GitHub Actions secrets')
    content = release_archive(sha)
    if len(content) > 12 * 1024 * 1024:
        raise ValueError('Release exceeds the hosted archive limit')
    run_id = uuid.uuid4().hex
    request = json.dumps({'sha': sha, 'archive_sha256': hashlib.sha256(content).hexdigest(),
                          'run_id': run_id}, separators=(',', ':')).encode()
    with requests.Session() as session:
        session.headers.update(Authorization='Token ' + token)

        def call(method, endpoint, stage, **kwargs):
            try:
                timeout = (90, 90) if stage == 'release_upload' else (10, 30)
                response = session.request(method, legacy.API + endpoint, timeout=timeout,
                                           allow_redirects=False, stream=True, **kwargs)
            except requests.RequestException as error:
                logger.warning('Hosted API request failed: stage=%s error=%s cause=%s',
                               stage, type(error).__name__,
                               type(error.__cause__).__name__ if error.__cause__ is not None else 'unavailable')
                raise legacy.RemoteDeploymentError(stage, 'network_error') from error
            return response

        def upload(path, payload, stage):
            with call('POST', 'files/path' + str(path), stage,
                      files={'content': (path.name, payload)}) as response:
                if response.status_code not in (200, 201):
                    raise legacy.RemoteDeploymentError(stage, 'http_rejected', response.status_code)

        def backup(path):
            with call('GET', 'files/path' + str(path), 'entry_backup') as response:
                if response.status_code == 404:
                    return
                if response.status_code != 200:
                    raise legacy.RemoteDeploymentError('entry_backup', 'http_rejected', response.status_code)
                original = _bounded(response, 131072)
            upload(legacy.ROOT / 'data/deployment-backups' / run_id / path.name,
                   original, 'entry_backup')

        with call('GET', 'files/path' + str(legacy.ROOT / 'requirements.txt'), 'dependencies') as response:
            if response.status_code != 200:
                raise legacy.RemoteDeploymentError('dependencies', 'http_rejected', response.status_code)
            if _bounded(response, 65536) != (ROOT / 'requirements.txt').read_bytes():
                raise legacy.RemoteDeploymentError('dependencies', 'manual_dependency_install_required')

        # Preserve the two root entry files before replacing either one.
        backup(legacy.ROOT / 'scripts/hosted_release.py')
        backup(legacy.ROOT / 'wsgi.py')
        # The loader is uploaded before the entry point. No running process is changed until reload.
        upload(legacy.ROOT / 'scripts/hosted_release.py',
               (ROOT / 'scripts/hosted_release.py').read_bytes(), 'loader_upload')
        upload(legacy.ROOT / 'data/deploy-release.zip', content, 'release_upload')
        upload(legacy.ROOT / 'data/deploy-request.json', request, 'request_upload')
        upload(legacy.ROOT / 'wsgi.py', (ROOT / 'wsgi.py').read_bytes(), 'entry_upload')
        reload_acknowledged = True
        try:
            with call('POST', f'webapps/{legacy.DOMAIN}/reload/', 'web_reload') as response:
                if response.status_code != 200:
                    raise legacy.RemoteDeploymentError('web_reload', 'http_rejected', response.status_code)
        except legacy.RemoteDeploymentError as error:
            if error.stage != 'web_reload' or str(error) != 'network_error':
                raise
            # A lost response does not establish whether the reload was accepted.
            # Reconcile through read-only status checks; never resend the mutation.
            reload_acknowledged = False
            logger.warning('Reload acknowledgement unavailable; checking this run and commit for activation without resending reload')
        deadline = time.monotonic() + 240
        while time.monotonic() < deadline:
            with call('GET', 'files/path' + str(legacy.STATUS), 'confirmation') as response:
                if response.status_code == 200:
                    try:
                        status = json.loads(_bounded(response))
                    except (UnicodeError, ValueError) as error:
                        raise legacy.RemoteDeploymentError('confirmation', 'invalid_status') from error
                    if isinstance(status, dict) and status.get('run_id') == run_id:
                        if status.get('sha') != sha or type(status.get('success')) is not bool:
                            raise legacy.RemoteDeploymentError('confirmation', 'invalid_status')
                        if not status['success']:
                            stage = status.get('stage')
                            code = status.get('error_code')
                            if stage not in ('cleanup', 'extract', 'migrations', 'startup') or not isinstance(code, str) or not re.fullmatch(r'[A-Za-z]{2,40}', code):
                                raise legacy.RemoteDeploymentError('confirmation', 'invalid_status')
                            step = status.get('migration_step')
                            name = status.get('sqlite_errorname')
                            sqlite_code = status.get('sqlite_errorcode')
                            if (step is not None and (not isinstance(step, str) or
                                    stage != 'migrations' or step not in legacy.MIGRATION_STEPS)):
                                raise legacy.RemoteDeploymentError('confirmation', 'invalid_status')
                            if (name is not None or sqlite_code is not None) and not (
                                    isinstance(name, str) and name.startswith('SQLITE_') and
                                    type(sqlite_code) is int and 1 <= sqlite_code <= 65535 and
                                    getattr(sqlite3, name, None) == sqlite_code):
                                raise legacy.RemoteDeploymentError('confirmation', 'invalid_status')
                            logger.error('Hosted release failed stage=%s error_code=%s; previous release retained', stage, code)
                            if step is not None or name is not None:
                                logger.error('Hosted diagnostics: migration_step=%s sqlite_errorname=%s sqlite_errorcode=%s',
                                             step or 'unavailable', name or 'unavailable',
                                             sqlite_code if sqlite_code is not None else 'unavailable')
                            return 1
                        logger.info('Verified release %s activated; reload_acknowledged=%s',
                                    sha[:12], reload_acknowledged)
                        return 0
                elif response.status_code != 404:
                    raise legacy.RemoteDeploymentError('confirmation', 'http_rejected', response.status_code)
            time.sleep(5)
    raise legacy.RemoteDeploymentError('confirmation', 'deadline_expired')


def _save_ci_backup(response, destination, proof, deadline):
    """Verify a bounded, durable runner copy before sending it to Drive."""
    size = proof.get('bytes')
    checksum = proof.get('sha256')
    if (type(size) is not int or not 0 < size <= 1024**3 or not isinstance(checksum, str)
            or not re.fullmatch('[0-9a-f]{64}', checksum)):
        raise ValueError('Invalid hosted backup proof')
    if shutil.disk_usage(destination.parent).free < size + 64 * 1024**2:
        raise ValueError('Insufficient runner disk space for backup')
    received = 0
    digest = hashlib.sha256()
    with destination.open('xb') as target:
        for block in response.iter_content(1024 * 1024):
            received += len(block)
            if received > size or time.monotonic() >= deadline:
                raise ValueError('Database download exceeded size or time limit')
            digest.update(block)
            target.write(block)
        target.flush()
        os.fsync(target.fileno())
    if received != size or digest.hexdigest() != checksum:
        raise ValueError('Runner database backup does not match the hosted snapshot')
    with closing(sqlite3.connect(destination.resolve().as_uri() + '?mode=ro', uri=True, timeout=5)) as conn:
        conn.set_progress_handler(lambda: int(time.monotonic() >= deadline), 1000)
        if conn.execute('PRAGMA quick_check').fetchall() != [('ok',)]:
            raise ValueError('Runner database backup integrity check failed')
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='schema_migrations'").fetchone():
            raise ValueError('Runner database backup has no migration history')


def deploy_drive(sha):
    """Actions-only deployment, with migration backups verified in private Drive."""
    from scripts.drive_backup import DriveBackup

    legacy.revision(sha)
    if (os.environ.get('GITHUB_ACTIONS') != 'true' or os.environ.get('GITHUB_SHA') != sha
            or os.environ.get('GITHUB_REF') != 'refs/heads/main'):
        raise ValueError('Deployment must run for the tested main commit in GitHub Actions')
    token = os.environ.get('PYTHONANYWHERE_API_TOKEN', '').strip()
    console = os.environ.get('PYTHONANYWHERE_CONSOLE_ID', '').strip()
    if not token or not re.fullmatch('[1-9][0-9]{0,11}', console):
        raise ValueError('Configure the hosting credential and existing deployment console')
    run_id = uuid.uuid4().hex
    directory = ROOT / 'data/ci-deployment-backups' / run_id
    directory.mkdir(parents=True, exist_ok=False)
    receipt = None
    with DriveBackup() as drive, requests.Session() as session:
        session.headers['Authorization'] = 'Token ' + token

        def call(method, endpoint, stage, **kwargs):
            try:
                return session.request(method, legacy.API + endpoint,
                                       timeout=(90, 90) if stage == 'archive_upload' else (10, 60),
                                       stream=True, allow_redirects=False, **kwargs)
            except requests.RequestException as error:
                raise legacy.RemoteDeploymentError(stage, 'network_error') from error

        def get(path, limit=MAX_STATUS_BYTES):
            with call('GET', 'files/path' + str(path), 'metadata') as response:
                if response.status_code == 404:
                    return None
                if response.status_code != 200:
                    raise legacy.RemoteDeploymentError('metadata', 'http_rejected', response.status_code)
                return _bounded(response, limit)

        def post(endpoint, stage, **kwargs):
            with call('POST', endpoint, stage, **kwargs) as response:
                if response.status_code not in (200, 201):
                    raise legacy.RemoteDeploymentError(stage, 'http_rejected', response.status_code)

        def upload(path, payload, stage='metadata_upload'):
            post('files/path' + str(path), stage, files={'content': (path.name, payload)})

        def send(value):
            post(f'consoles/{console}/send_input/', 'console_verification',
                 data={'input': json.dumps(value, separators=(',', ':')) + '\n'})

        if get(legacy.ROOT / 'requirements.txt', 65536) != (ROOT / 'requirements.txt').read_bytes():
            raise legacy.RemoteDeploymentError('dependencies', 'manual_dependency_install_required')
        active = json.loads(get(legacy.ROOT / 'data/active-release.json') or b'null')
        if not isinstance(active, dict) or set(active) != {'sha'}:
            raise ValueError('An established active release is required')
        legacy.revision(active['sha'])
        content = release_archive(sha, active_sha=active['sha'])
        if len(content) > 12 * 1024**2:
            raise ValueError('Release exceeds the hosted archive limit')
        request = dict(sha=sha, archive_sha256=hashlib.sha256(content).hexdigest(), run_id=run_id)
        for name in ('scripts/hosted_release.py', 'wsgi.py'):
            old = get(legacy.ROOT / name, 131072)
            if old is None:
                raise ValueError('An established hosted entry file is missing')
            upload(legacy.ROOT / 'data/deployment-backups' / run_id / Path(name).name, old)
            upload(legacy.ROOT / name, (ROOT / name).read_bytes())
        paused = started = prepared = False
        try:
            # Maintenance stops web workers from taking the pipeline lock while
            # the console owns a consistent snapshot and the Drive handshake.
            paused = True
            post(f'webapps/{legacy.DOMAIN}/disable/', 'maintenance_pause')
            command = shlex.join([str(legacy.ROOT / '.venv/bin/python'), '-B', '-m',
                                  'scripts.hosted_release', '--prepare-drive', sha,
                                  request['archive_sha256'], run_id, active['sha']])
            started = True
            post(f'consoles/{console}/send_input/', 'prepare_release',
                 data={'input': 'cd ' + shlex.quote(str(legacy.ROOT)) + ' && ' + command + '\n'})
            deadline = time.monotonic() + 850
            uploaded = False
            status_path = legacy.ROOT / ('data/deployment-offhost-' + run_id + '.json')
            while time.monotonic() < deadline:
                raw = get(status_path)
                status = json.loads(raw) if raw else {}
                if not isinstance(status, dict):
                    raise ValueError('Preparation status must be an object')
                if status:
                    if status.get('run_id') != run_id or status.get('sha') != sha:
                        raise ValueError('Preparation status belongs to another deployment')
                    stage = status.get('stage')
                    if stage not in ('failed', 'upload_ready', 'backup_ready', 'ready_to_activate'):
                        raise ValueError('Invalid deployment preparation stage')
                    if stage == 'failed':
                        raise legacy.RemoteDeploymentError('preparation', 'hosted_preparation_failed')
                    if stage == 'upload_ready' and not uploaded:
                        upload(legacy.ROOT / 'data/deploy-release.zip', content, 'archive_upload')
                        send(dict(stage='archive_uploaded', **request))
                        uploaded = True
                    elif stage == 'backup_ready' and receipt is None:
                        backup = directory / 'jobs.db'
                        with call('GET', 'files/path' + str(legacy.ROOT / 'data/jobs.db'),
                                  'database_download', headers={'Accept-Encoding': 'identity'}) as response:
                            if response.status_code != 200:
                                raise legacy.RemoteDeploymentError('database_download', 'http_rejected',
                                                                   response.status_code)
                            _save_ci_backup(response, backup, status, deadline)
                        drive_id = drive.upload(backup, status, deadline)
                        receipt = dict(verified=True, drive_file_id=drive_id,
                                       **{key: status[key] for key in ('run_id', 'sha', 'bytes', 'sha256')})
                        with (directory / 'manifest.json').open('x', encoding='utf-8') as handle:
                            json.dump(receipt, handle, indent=2)
                            handle.flush()
                            os.fsync(handle.fileno())
                        send(receipt)
                        logger.info('Database snapshot and Google Drive backup verified; migration authorized')
                    elif stage == 'ready_to_activate':
                        if not uploaded or (receipt is None and status.get('drive_file_id')):
                            raise ValueError('Prepared release does not match verified Drive backup')
                        if receipt is not None and (
                                status.get('drive_file_id') != receipt['drive_file_id']
                                or status.get('backup_sha256') != receipt['sha256']
                                or status.get('backup_bytes') != receipt['bytes']):
                            raise ValueError('Prepared release does not match verified Drive backup')
                        prepared = True
                        break
                time.sleep(2)
            if not prepared:
                raise legacy.RemoteDeploymentError('preparation', 'deadline_expired')
            upload(legacy.ROOT / 'data/deploy-request.json', json.dumps(request).encode())
            paused = False  # Each enable mutation is sent at most once.
            post(f'webapps/{legacy.DOMAIN}/enable/', 'maintenance_restore')
            try:
                post(f'webapps/{legacy.DOMAIN}/reload/', 'web_reload')
            except legacy.RemoteDeploymentError as error:
                if error.stage != 'web_reload' or error.reason != 'network_error':
                    raise
                logger.warning('Reload acknowledgement unavailable; reconciling without resending')
            deadline = time.monotonic() + 240
            while time.monotonic() < deadline:
                raw = get(legacy.STATUS)
                status = json.loads(raw) if raw else {}
                if not isinstance(status, dict):
                    raise ValueError('Activation status must be an object')
                if status.get('run_id') == run_id:
                    if status.get('sha') != sha or status.get('success') is not True:
                        raise legacy.RemoteDeploymentError('confirmation', 'activation_failed')
                    if json.loads(get(legacy.ROOT / 'data/active-release.json') or b'null') != {'sha': sha}:
                        raise legacy.RemoteDeploymentError('confirmation', 'revision_mismatch')
                    logger.info('GitHub Actions verified active release %s; Drive backup required=%s',
                                sha, receipt is not None)
                    return 0
                time.sleep(2)
            raise legacy.RemoteDeploymentError('confirmation', 'deadline_expired')
        finally:
            if started and not prepared:
                try:
                    post(f'consoles/{console}/send_input/', 'preparation_cancel', data={'input': '\x03'})
                except legacy.RemoteDeploymentError as error:
                    logger.error('Preparation cancellation unconfirmed: stage=%s reason=%s; hosted deadline remains enforced',
                                 error.stage, error.reason)
            if paused:
                try:
                    post(f'webapps/{legacy.DOMAIN}/enable/', 'maintenance_restore')
                except legacy.RemoteDeploymentError as error:
                    logger.error('Web app restoration unconfirmed: stage=%s reason=%s; inspect hosting dashboard',
                                 error.stage, error.reason)


def cancel_drive_deployment(sha):
    """Cancellation-only Actions step for the dedicated deployment console."""
    legacy.revision(sha)
    if (os.environ.get('GITHUB_ACTIONS') != 'true' or os.environ.get('GITHUB_SHA') != sha
            or os.environ.get('GITHUB_REF') != 'refs/heads/main'):
        raise ValueError('Maintenance recovery must run in the owning Actions job')
    token = os.environ.get('PYTHONANYWHERE_API_TOKEN', '').strip()
    console = os.environ.get('PYTHONANYWHERE_CONSOLE_ID', '').strip()
    if not token or not re.fullmatch('[1-9][0-9]{0,11}', console):
        raise ValueError('Maintenance recovery configuration is incomplete')
    failures = 0
    with requests.Session() as session:
        session.headers['Authorization'] = 'Token ' + token
        for endpoint, data in ((f'consoles/{console}/send_input/', {'input': '\x03'}),
                               (f'webapps/{legacy.DOMAIN}/enable/', None)):
            try:
                with session.post(legacy.API + endpoint, data=data, timeout=(10, 30),
                                  allow_redirects=False) as response:
                    response.raise_for_status()
                    if response.status_code != 200:
                        raise requests.HTTPError('Maintenance recovery was rejected', response=response)
            except requests.RequestException as error:
                failures += 1
                logger.error('Cancelled deployment cleanup unconfirmed (%s); inspect hosting dashboard',
                             type(error).__name__)
    if failures:
        raise legacy.RemoteDeploymentError('cancellation_cleanup', 'recovery_unconfirmed')
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--sha', required=True)
    parser.add_argument('--drive-backup', action='store_true')
    parser.add_argument('--cancel-drive-deployment', action='store_true')
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format='%(levelname)s: %(message)s')
    try:
        if os.environ.get('GITHUB_ACTIONS') != 'true':
            raise ValueError('Deployments must run in GitHub Actions')
        if args.cancel_drive_deployment:
            return cancel_drive_deployment(args.sha)
        return deploy_drive(args.sha) if args.drive_backup else deploy(args.sha)
    except legacy.RemoteDeploymentError as error:
        logger.error('Deployment stopped stage=%s reason=%s http_status=%s; no automatic retry',
                     error.stage, error.reason, error.http_status if error.http_status is not None else 'unavailable')
        return 1
    except (OSError, ValueError, subprocess.SubprocessError, requests.RequestException) as error:
        logger.error('Deployment stopped (%s); no automatic retry', type(error).__name__)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
