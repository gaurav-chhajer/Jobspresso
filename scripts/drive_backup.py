"""Bounded Google Drive backup uploads; no database contents or credentials in logs."""

import hashlib
import json
import os
from pathlib import Path
import re
import time
from urllib.parse import urlsplit

import requests

API = 'https://www.googleapis.com/drive/v3/'
CHUNK_BYTES = 8 * 1024 * 1024
MAX_BACKUP_BYTES = 1024**3


def identifier(value):
    if not isinstance(value, str) or not re.fullmatch(r'[A-Za-z0-9_-]{10,200}', value):
        raise ValueError('Invalid Google Drive identifier')
    return value


def bounded_json(response):
    content = bytearray()
    for block in response.iter_content(16384):
        content.extend(block)
        if len(content) > 65536:
            raise ValueError('Google Drive metadata exceeds the response limit')
    value = json.loads(content)
    if not isinstance(value, dict):
        raise ValueError('Invalid Google Drive metadata')
    return value


class DriveBackup:
    """Own a short-lived authenticated session for the approved backup folder."""

    def __init__(self):
        self.folder = identifier(os.environ.get('GOOGLE_DRIVE_BACKUP_FOLDER_ID'))
        self.credentials = {}
        for key, setting in (('client_id', 'GOOGLE_DRIVE_CLIENT_ID'),
                             ('client_secret', 'GOOGLE_DRIVE_CLIENT_SECRET'),
                             ('refresh_token', 'GOOGLE_DRIVE_REFRESH_TOKEN')):
            value = os.environ.get(setting, '').strip()
            if not value or len(value) > 8192:
                raise ValueError('Google Drive OAuth configuration is incomplete')
            self.credentials[key] = value
        self.session = None

    def __enter__(self):
        self.session = requests.Session()
        try:
            with self.session.post('https://oauth2.googleapis.com/token',
                                   data=dict(grant_type='refresh_token', **self.credentials),
                                   timeout=(10, 30), stream=True, allow_redirects=False) as response:
                response.raise_for_status()
                token = bounded_json(response)
            access = token.get('access_token')
            kind = token.get('token_type')
            if (not isinstance(kind, str) or kind.lower() != 'bearer' or not isinstance(access, str)
                    or not access or len(access) > 8192 or '\r' in access or '\n' in access):
                raise ValueError('Invalid Google Drive authentication response')
            self.session.headers['Authorization'] = 'Bearer ' + access
            folder = self.metadata('files/' + self.folder, fields='id,mimeType,trashed,capabilities(canAddChildren)',
                                   supportsAllDrives='true')
            capabilities = folder.get('capabilities')
            if (folder.get('id') != self.folder or folder.get('trashed') is not False
                    or folder.get('mimeType') != 'application/vnd.google-apps.folder'
                    or not isinstance(capabilities, dict) or capabilities.get('canAddChildren') is not True):
                raise ValueError('Backup destination is not a writable Drive folder')
            permissions = self.metadata('files/' + self.folder + '/permissions',
                                        fields='permissions(type),nextPageToken', pageSize=100,
                                        supportsAllDrives='true')
            grants = permissions.get('permissions')
            if (not isinstance(grants, list) or not grants or permissions.get('nextPageToken')
                    or any(not isinstance(grant, dict) or grant.get('type') not in ('user', 'group')
                           for grant in grants)):
                raise ValueError('Backup folder access is public, domain-wide, or cannot be verified')
            return self
        except BaseException:
            self.session.close()
            raise

    def __exit__(self, *args):
        self.session.close()

    def metadata(self, endpoint, **params):
        with self.session.get(API + endpoint, params=params, timeout=(10, 30),
                              stream=True, allow_redirects=False) as response:
            response.raise_for_status()
            return bounded_json(response)

    def upload(self, path, proof, deadline):
        path = Path(path)
        size = path.stat().st_size
        if (any(not isinstance(proof.get(key), str) for key in ('sha256', 'sha', 'run_id'))
                or type(proof.get('bytes')) is not int or size != proof['bytes']
                or not 0 < size <= MAX_BACKUP_BYTES
                or not re.fullmatch(r'[0-9a-f]{64}', proof.get('sha256', ''))
                or not re.fullmatch(r'[0-9a-f]{40}', proof.get('sha', ''))
                or not re.fullmatch(r'[0-9a-f]{32}', proof.get('run_id', ''))):
            raise ValueError('Invalid database backup proof')
        checksum = hashlib.sha256()
        with path.open('rb') as source:
            while block := source.read(CHUNK_BYTES):
                if time.monotonic() >= deadline:
                    raise TimeoutError('Drive backup deadline expired')
                checksum.update(block)
        if checksum.hexdigest() != proof['sha256']:
            raise ValueError('Backup changed before Google Drive upload')
        name = 'jobs-before-deploy-' + proof['sha'][:12] + '-' + proof['run_id'] + '.db'
        with self.session.post('https://www.googleapis.com/upload/drive/v3/files',
                               params=dict(uploadType='resumable', supportsAllDrives='true', fields='id'),
                               json=dict(name=name, parents=[self.folder], mimeType='application/octet-stream'),
                               headers={'X-Upload-Content-Type': 'application/octet-stream',
                                        'X-Upload-Content-Length': str(size)},
                               timeout=(10, 30), stream=True, allow_redirects=False) as response:
            response.raise_for_status()
            location = response.headers.get('Location', '')
        if not isinstance(location, str):
            raise ValueError('Invalid Google Drive upload location')
        url = urlsplit(location)
        if (url.scheme != 'https' or url.netloc != 'www.googleapis.com'
                or url.path != '/upload/drive/v3/files' or url.fragment or not url.query):
            raise ValueError('Untrusted Google Drive upload location')
        uploaded = None
        with path.open('rb') as source:
            offset = 0
            while block := source.read(CHUNK_BYTES):
                if time.monotonic() >= deadline:
                    raise TimeoutError('Drive backup deadline expired')
                end = offset + len(block) - 1
                with self.session.put(location, data=block, timeout=(10, 60), stream=True,
                                      allow_redirects=False,
                                      headers={'Content-Length': str(len(block)),
                                               'Content-Type': 'application/octet-stream',
                                               'Content-Range': f'bytes {offset}-{end}/{size}'}) as response:
                    if end + 1 < size:
                        if response.status_code != 308 or response.headers.get('Range') != f'bytes=0-{end}':
                            raise ValueError('Drive upload chunk was not acknowledged exactly')
                    else:
                        if response.status_code not in (200, 201):
                            response.raise_for_status()
                            raise ValueError('Drive upload did not complete')
                        uploaded = bounded_json(response)
                offset = end + 1
        file_id = identifier(uploaded.get('id') if isinstance(uploaded, dict) else None)
        stored = self.metadata('files/' + file_id,
                               fields='id,size,sha256Checksum,parents,trashed', supportsAllDrives='true')
        if (stored.get('id') != file_id or stored.get('size') != str(size)
                or stored.get('sha256Checksum') != proof['sha256']
                or stored.get('parents') != [self.folder] or stored.get('trashed') is not False):
            raise ValueError('Google Drive backup verification failed; migration withheld')
        return file_id
