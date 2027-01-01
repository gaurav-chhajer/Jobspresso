"""Load a verified PythonAnywhere web release without a live console."""

from contextlib import closing, contextmanager
import hashlib
import importlib.util
import json
import logging
import os
from pathlib import Path, PurePosixPath
import re
import select
import shutil
import sqlite3
import subprocess
import sys
import time
import uuid
import zipfile

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / 'data'
RELEASES = ROOT / '.releases'
REQUEST = DATA / 'deploy-request.json'
STATUS = DATA / 'deployment-status.json'
ACTIVE = DATA / 'active-release.json'
ARCHIVE = DATA / 'deploy-release.zip'
MAX_ARCHIVE_BYTES = 12 * 1024 * 1024
MAX_EXTRACTED_BYTES = 24 * 1024 * 1024
MAX_FILES = 400
LOCATION_REFERENCE = 'backend/location_reference.json.gz'
LOCATION_REFERENCE_PROOF = 'backend/.reuse-location-reference'
logger = logging.getLogger(__name__)


def _json_file(path):
    if not path.is_file() or path.stat().st_size > 2048:
        raise ValueError('Deployment metadata is missing or too large')
    value = json.loads(path.read_text(encoding='utf-8'))
    if not isinstance(value, dict):
        raise ValueError('Deployment metadata must be an object')
    return value


def _metadata(value, request=False):
    expected = {'sha', 'archive_sha256', 'run_id'} if request else {'sha'}
    if set(value) != expected or not isinstance(value['sha'], str) or not re.fullmatch(r'[0-9a-f]{40}', value['sha']):
        raise ValueError('Deployment metadata has an invalid revision')
    if request and (not isinstance(value['archive_sha256'], str) or
                    not re.fullmatch(r'[0-9a-f]{64}', value['archive_sha256']) or
                    not isinstance(value['run_id'], str) or
                    not re.fullmatch(r'[0-9a-f]{32}', value['run_id'])):
        raise ValueError('Deployment request has invalid integrity fields')
    return value


def _atomic_json(path, value):
    temporary = path.with_name(path.name + '.' + uuid.uuid4().hex + '.tmp')
    try:
        with temporary.open('x', encoding='utf-8') as handle:
            json.dump(value, handle, separators=(',', ':'))
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def _publish_static(release):
    """Keep the host's static mapping pointed at the active release."""
    assets = release / 'frontend' / 'static'
    if not assets.is_dir() or not assets.resolve().is_relative_to(release.resolve()):
        raise ValueError('Release static directory is invalid')
    link = ROOT / 'public-static'
    if link.is_symlink() and link.resolve() == assets.resolve():
        return
    if link.exists() and not link.is_symlink():
        raise ValueError('Static mapping target already exists')
    temporary = link.with_name(link.name + '.' + uuid.uuid4().hex + '.tmp')
    temporary.symlink_to(assets, target_is_directory=True)
    try:
        temporary.replace(link)
    finally:
        temporary.unlink(missing_ok=True)


@contextmanager
def _pipeline_lock():
    """Use the same advisory lock as the scheduled worker."""
    with (DATA / 'pipeline.lock').open('a+b') as handle:
        if handle.tell() == 0:
            handle.write(b'0')
            handle.flush()
        handle.seek(0)
        if os.name == 'nt':
            import msvcrt
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            yield
        finally:
            if os.name == 'nt':
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _extract(request, *, active_sha=None):
    target = RELEASES / request['sha']
    if target.is_dir():
        return target
    if not ARCHIVE.is_file() or ARCHIVE.stat().st_size > MAX_ARCHIVE_BYTES:
        raise ValueError('Release archive is missing or too large')
    with ARCHIVE.open('rb') as source:
        checksum = hashlib.file_digest(source, 'sha256').hexdigest()
    if checksum != request['archive_sha256']:
        raise ValueError('Release archive checksum does not match the request')
    RELEASES.mkdir(exist_ok=True)
    temporary = RELEASES / (request['sha'] + '.staging')
    if temporary.exists():
        raise ValueError('A previous staging directory requires inspection')
    temporary.mkdir()
    try:
        with zipfile.ZipFile(ARCHIVE) as archive:
            files = archive.infolist()
            extracted_bytes = sum(item.file_size for item in files)
            if len(files) > MAX_FILES or extracted_bytes > MAX_EXTRACTED_BYTES:
                raise ValueError('Release contains too many or oversized files')
            reuse_location = None
            for item in files:
                name = PurePosixPath(item.filename)
                if (item.is_dir() or name.is_absolute() or '..' in name.parts or '\\' in item.filename or
                        not name.parts or name.parts[0] not in {'backend', 'frontend', 'scripts'} or
                        (item.external_attr >> 16) & 0o170000 not in (0, 0o100000)):
                    raise ValueError('Release archive contains an unsafe path')
                if item.filename == LOCATION_REFERENCE_PROOF:
                    if reuse_location is not None or item.file_size != 64:
                        raise ValueError('Invalid reused location reference checksum')
                    reuse_location = archive.read(item).decode('ascii')
                    if not re.fullmatch(r'[0-9a-f]{64}', reuse_location):
                        raise ValueError('Invalid reused location reference checksum')
                    continue
                destination = temporary.joinpath(*name.parts)
                destination.parent.mkdir(parents=True, exist_ok=True)
                with archive.open(item) as source, destination.open('xb') as output:
                    while chunk := source.read(65536):
                        output.write(chunk)
        if reuse_location is not None:
            _metadata({'sha': active_sha})
            source = RELEASES.resolve() / active_sha / LOCATION_REFERENCE
            destination = temporary / LOCATION_REFERENCE
            if (source.resolve() != source or not source.is_file() or destination.exists()
                    or extracted_bytes + source.stat().st_size > MAX_EXTRACTED_BYTES):
                raise ValueError('Unsafe or missing active location reference')
            with source.open('rb') as handle:
                if hashlib.file_digest(handle, 'sha256').hexdigest() != reuse_location:
                    raise ValueError('Active location reference checksum does not match the release')
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.hardlink_to(source)
        for required in ('backend/app.py', 'backend/migrate.py', 'frontend/templates', 'frontend/static'):
            if not (temporary / required).exists():
                raise ValueError('Release is missing an application component')
        (temporary / 'data').symlink_to(DATA, target_is_directory=True)
        (temporary / '.env').symlink_to(ROOT / '.env')
        temporary.rename(target)
    except BaseException:
        # A partial extraction is left for inspection; it is never activated.
        raise
    return target


def _release_cleanup(active_sha, pending_sha):
    """Preview then remove only obsolete revision directories under the release root.

    Called under the pipeline lock before extraction to leave room for uploads
    and migrations. The current active revision becomes the rollback after activation.
    Shared data and environment symlinks are unlinked, never traversed by rmtree.
    """
    if not RELEASES.is_dir():
        return
    if RELEASES.is_symlink() or RELEASES.resolve().parent != ROOT.resolve():
        raise ValueError('Unsafe release cleanup root')
    if active_sha is None:
        return  # No established active revision: retain everything for inspection.
    active = RELEASES / active_sha
    if active.is_symlink() or not active.is_dir():
        raise ValueError('Active release is missing or unsafe')
    revisions = []
    for entry in RELEASES.iterdir():
        if re.fullmatch(r'[0-9a-f]{40}', entry.name):
            if entry.is_symlink() or not entry.is_dir() or entry.resolve().parent != RELEASES.resolve():
                raise ValueError('Unsafe release cleanup candidate')
            revisions.append(entry)
        if len(revisions) > 1000:
            raise ValueError('Too many release cleanup candidates')
    rollbacks = sorted((entry for entry in revisions if entry.name not in {active_sha, pending_sha}),
                       key=lambda entry: (entry.stat().st_mtime_ns, entry.name), reverse=True)
    candidates = rollbacks
    logger.info('Release cleanup preview: preserve active and pending revisions; remove=%s',
                [entry.name for entry in candidates])
    for entry in candidates:
        shutil.rmtree(entry)
    logger.info('Release cleanup completed: removed=%d', len(candidates))


def _import_application(release):
    sys.path.insert(0, str(release))
    import scripts
    scripts.__path__.insert(0, str(release / 'scripts'))
    from backend.hosting import application_settings, load_hosted_environment
    load_hosted_environment(ROOT / '.env')
    if not application_settings()[1] or not os.environ.get('GROQ_API_KEY', '').strip():
        raise ValueError('Hosted application configuration is incomplete')
    from backend.app import app
    from backend.pipeline_skeleton import validate_email_configuration
    validate_email_configuration()
    return app


def _preflight(release):
    python = ROOT / '.venv/bin/python'
    if not python.is_file():
        raise ValueError('Hosted virtual environment Python is missing')
    result = subprocess.run([str(python), '-B', '-m', 'scripts.hosted_release', '--preflight', str(release)],
                            cwd=ROOT, capture_output=True, text=True, timeout=60)
    if result.returncode != 0:
        raise RuntimeError('Release application failed its isolated startup check')


def _migration_module(release):
    path = release / 'scripts/deploy_pythonanywhere.py'
    if not path.is_file() or path.is_symlink():
        raise ValueError('Release migration helper is missing')
    spec = importlib.util.spec_from_file_location('_verified_release_migrations', path)
    if spec is None or spec.loader is None:
        raise ValueError('Release migration helper cannot be loaded')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _backup_digest(path, deadline):
    checksum = hashlib.sha256()
    with path.open('rb') as source:
        while block := source.read(1024 * 1024):
            if time.monotonic() >= deadline:
                raise TimeoutError('Off-host backup deadline expired')
            checksum.update(block)
    return checksum.hexdigest()


def _console_message(expected, deadline, drive_backup=False):
    while time.monotonic() < deadline:
        readable, _, _ = select.select([sys.stdin], [], [], 1)
        if not readable:
            continue
        line = sys.stdin.readline(4097)
        if len(line) > 4096 or not line.endswith('\n'):
            raise ValueError('Invalid deployment acknowledgement')
        value = json.loads(line)
        if not isinstance(value, dict):
            raise ValueError('Invalid deployment acknowledgement')
        drive_id = value.pop('drive_file_id', None) if drive_backup else None
        if value != expected or (drive_backup and (not isinstance(drive_id, str)
                or not re.fullmatch(r'[A-Za-z0-9_-]{10,200}', drive_id))):
            raise ValueError('Deployment acknowledgement does not match this snapshot')
        return drive_id
    raise TimeoutError('Off-host backup acknowledgement expired')


def _drive_migrations(release, request, status, deadline):
    database = DATA / 'jobs.db'
    helper = _migration_module(release)
    if not helper.pending_migrations(database, release / 'backend/migrations'):
        return {}
    path = release / 'backend/migrate.py'
    if path.is_symlink() or not path.is_file():
        raise ValueError('Verified migration source is missing')
    spec = importlib.util.spec_from_file_location('_drive_verified_migrations', path)
    if spec is None or spec.loader is None:
        raise ValueError('Verified migration source cannot be loaded')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    with closing(sqlite3.connect(database.resolve().as_uri() + '?mode=rw', uri=True, timeout=5)) as conn:
        if conn.execute('PRAGMA journal_mode').fetchone()[0].lower() != 'delete':
            raise ValueError('Off-host backup requires DELETE journal mode')
        conn.execute('PRAGMA foreign_keys=ON')
        conn.execute('PRAGMA locking_mode=EXCLUSIVE')
        conn.execute('BEGIN EXCLUSIVE')
        conn.commit()
        # Exclusive mode retains the lock after commit and through migration.
        # Raw Files API downloads therefore contain a consistent database.
        conn.set_progress_handler(lambda: int(time.monotonic() >= deadline), 1000)
        if conn.execute('PRAGMA quick_check').fetchall() != [('ok',)]:
            raise ValueError('Hosted database integrity check failed')
        proof = dict(run_id=request['run_id'], sha=request['sha'], bytes=database.stat().st_size,
                     sha256=_backup_digest(database, deadline))
        if not 0 < proof['bytes'] <= 1024**3:
            raise ValueError('Hosted database exceeds the off-host backup limit')
        _atomic_json(status, dict(stage='backup_ready', **proof))
        drive_id = _console_message(dict(verified=True, **proof), deadline, drive_backup=True)
        if _backup_digest(database, deadline) != proof['sha256']:
            raise ValueError('Database changed before migration')
        module.apply_migrations(conn)
        if conn.execute('PRAGMA quick_check').fetchall() != [('ok',)]:
            raise ValueError('Migrated database integrity check failed')
    if helper.pending_migrations(database, release / 'backend/migrations'):
        raise ValueError('Migration verification failed')
    return dict(drive_file_id=drive_id, backup_sha256=proof['sha256'], backup_bytes=proof['bytes'])


def prepare_drive_release(request, expected_active):
    """Called only by the Actions deployment runner through its private console.

    Database bytes stay on the hosting provider, the ephemeral runner and the
    approved Drive folder. A verified Drive acknowledgement gates all migrations.
    """
    _metadata(request, request=True)
    _metadata({'sha': expected_active})
    status = DATA / ('deployment-offhost-' + request['run_id'] + '.json')
    deadline = time.monotonic() + 900
    stage = 'lock'
    try:
        with _pipeline_lock():
            if _metadata(_json_file(ACTIVE)) != {'sha': expected_active}:
                raise ValueError('Active release changed before preparation')
            stage = 'cleanup'
            if expected_active != request['sha']:
                _release_cleanup(expected_active, request['sha'])
            _atomic_json(status, dict(stage='upload_ready', **request))
            _console_message(dict(stage='archive_uploaded', **request), deadline)
            stage = 'extract'
            release = _extract(request, active_sha=expected_active)
            stage = 'migrations'
            receipt = _drive_migrations(release, request, status, deadline)
            stage = 'startup'
            _preflight(release)
            stage = 'archive_cleanup'
            if ARCHIVE.is_symlink() or _backup_digest(ARCHIVE, deadline) != request['archive_sha256']:
                raise ValueError('Temporary archive does not match the verified release')
            ARCHIVE.unlink()
            _atomic_json(status, dict(stage='ready_to_activate', **request, **receipt))
    except (OSError, ValueError, RuntimeError, TypeError, ImportError, sqlite3.Error,
            subprocess.SubprocessError, zipfile.BadZipFile) as error:
        _atomic_json(status, dict(stage='failed', failed_stage=stage,
                                 error_code=type(error).__name__, **request))
        raise


def _report_status(value):
    """Deployment feedback only: a full disk must not take the running site down."""
    try:
        _atomic_json(STATUS, value)
    except OSError as error:
        logger.error('Deployment status could not be saved (%s); the site continues', type(error).__name__)


def application():
    active = _metadata(_json_file(ACTIVE)) if ACTIVE.exists() else None
    request = _metadata(_json_file(REQUEST), request=True) if REQUEST.exists() else None
    if request and active and request['sha'] == active['sha']:
        app = _import_application(RELEASES / active['sha'])
        _report_status({'run_id': request['run_id'], 'sha': request['sha'],
                        'success': True, 'stage': None})
        return app
    if request and (active is None or request['sha'] != active['sha']):
        stage = 'extract'
        importing = False
        try:
            with _pipeline_lock():
                stage = 'cleanup'
                _release_cleanup(active['sha'] if active else None, request['sha'])
                stage = 'extract'
                release = _extract(request)
                stage = 'migrations'
                _migration_module(release).migrate_pending(
                    database=DATA / 'jobs.db', migration_dir=release / 'backend/migrations',
                    backup_dir=DATA / 'backups', deadline=time.time() + 180,
                    deployment_sha=request['sha'], runtime_root=release,
                    python_executable=ROOT / '.venv/bin/python')
                stage = 'startup'
                _preflight(release)
                importing = True
                app = _import_application(release)
                _publish_static(release)
                _atomic_json(ACTIVE, {'sha': request['sha']})
                _report_status({'run_id': request['run_id'], 'sha': request['sha'],
                                'success': True, 'stage': None})
                return app
        except (OSError, ValueError, RuntimeError, TypeError, ImportError, sqlite3.Error,
                subprocess.SubprocessError, zipfile.BadZipFile) as error:
            logger.error('Release activation failed stage=%s error=%s', stage, type(error).__name__)
            diagnostics = {}
            step = getattr(error, 'deployment_migration_step', None)
            if stage == 'migrations' and step in ('inspect', 'backup', 'apply', 'verify'):
                diagnostics['migration_step'] = step
            if isinstance(error, sqlite3.Error):
                name = getattr(error, 'sqlite_errorname', None)
                code = getattr(error, 'sqlite_errorcode', None)
                if (isinstance(name, str) and name.startswith('SQLITE_') and
                        type(code) is int and 1 <= code <= 65535 and getattr(sqlite3, name, None) == code):
                    diagnostics.update(sqlite_errorname=name, sqlite_errorcode=code)
            if diagnostics:
                logger.error('Release diagnostics: migration_step=%s sqlite_errorname=%s sqlite_errorcode=%s',
                             diagnostics.get('migration_step', 'unavailable'),
                             diagnostics.get('sqlite_errorname', 'unavailable'),
                             diagnostics.get('sqlite_errorcode', 'unavailable'))
            _report_status({'run_id': request['run_id'], 'sha': request['sha'],
                            'success': False, 'stage': stage, 'error_code': type(error).__name__,
                            **diagnostics})
            if importing:
                raise
    return _import_application(RELEASES / active['sha'] if active else ROOT)


if __name__ == '__main__':
    if len(sys.argv) == 6 and sys.argv[1] == '--prepare-drive':
        logging.basicConfig(level=logging.INFO)
        try:
            prepare_drive_release(dict(sha=sys.argv[2], archive_sha256=sys.argv[3], run_id=sys.argv[4]),
                                  sys.argv[5])
        except Exception as error:
            logger.error('Actions release preparation failed (%s)', type(error).__name__)
            raise SystemExit(1) from error
        raise SystemExit(0)
    if len(sys.argv) != 3 or sys.argv[1] != '--preflight':
        raise SystemExit(2)
    release = Path(sys.argv[2])
    if not release.is_dir() or release.parent != RELEASES:
        raise SystemExit(2)
    _import_application(release)
