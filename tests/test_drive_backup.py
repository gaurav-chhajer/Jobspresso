"""Offline checks for private, bounded, checksum-verified Drive backups."""

import hashlib
import json
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import MagicMock, patch

from scripts import drive_backup as drive

FOLDER = 'approved_folder_123'
FILE_ID = 'backup_file_123'
SETTINGS = dict(GOOGLE_DRIVE_BACKUP_FOLDER_ID=FOLDER, GOOGLE_DRIVE_CLIENT_ID='fake-client',
                GOOGLE_DRIVE_CLIENT_SECRET='fake-secret', GOOGLE_DRIVE_REFRESH_TOKEN='fake-refresh')
LOCATION = 'https://www.googleapis.com/upload/drive/v3/files?uploadType=resumable&upload_id=fake'


def response(status=200, value=None, headers=None):
    result = MagicMock()
    result.__enter__.return_value = result
    result.status_code = status
    result.headers = headers or {}
    result.iter_content.return_value = [json.dumps(value or {}).encode()]
    if status >= 400:
        result.raise_for_status.side_effect = drive.requests.HTTPError('private-response')
    return result


class DriveBackupTests(unittest.TestCase):
    def folder(self):
        return dict(id=FOLDER, mimeType='application/vnd.google-apps.folder', trashed=False,
                    capabilities=dict(canAddChildren=True))

    def client(self):
        with patch.dict(os.environ, SETTINGS):
            return drive.DriveBackup()

    def fixture(self, root):
        content = b'verified private backup data'
        path = root / 'backup.db'
        path.write_bytes(content)
        proof = dict(bytes=len(content), sha256=hashlib.sha256(content).hexdigest(),
                     sha='a' * 40, run_id='b' * 32)
        stored = dict(id=FILE_ID, size=str(len(content)), sha256Checksum=proof['sha256'],
                      parents=[FOLDER], trashed=False)
        return path, proof, stored

    def test_authentication_and_private_folder_validation_close_session(self):
        session = MagicMock()
        session.headers = {}
        session.post.return_value = response(value=dict(access_token='fake-access', token_type='Bearer'))
        session.get.side_effect = [response(value=self.folder()), response(value=dict(permissions=[dict(type='user')]))]
        with patch.object(drive.requests, 'Session', return_value=session), self.client() as client:
            self.assertIs(client.session, session)
            self.assertEqual(session.headers['Authorization'], 'Bearer fake-access')
        session.close.assert_called_once()
        self.assertFalse(session.post.call_args.kwargs['allow_redirects'])

    def test_public_domain_unknown_or_truncated_folder_permissions_are_rejected(self):
        for permissions in (dict(permissions=[dict(type='anyone')]),
                            dict(permissions=[dict(type='domain')]),
                            dict(permissions=[]), dict(permissions=None),
                            dict(permissions=[dict(type='user')], nextPageToken='next')):
            with self.subTest(permissions=permissions):
                session = MagicMock()
                session.post.return_value = response(value=dict(access_token='fake-access', token_type='Bearer'))
                session.get.side_effect = [response(value=self.folder()), response(value=permissions)]
                with patch.object(drive.requests, 'Session', return_value=session):
                    with self.assertRaises(ValueError):
                        with self.client():
                            self.fail('Unverified folder was accepted')
                session.close.assert_called_once()

    def test_invalid_configuration_and_authentication_fail_before_upload(self):
        for mutation in (dict(GOOGLE_DRIVE_REFRESH_TOKEN=''), dict(GOOGLE_DRIVE_BACKUP_FOLDER_ID='../folder')):
            with patch.dict(os.environ, dict(SETTINGS, **mutation)), self.assertRaises(ValueError):
                drive.DriveBackup()
        for token in (dict(access_token='', token_type='Bearer'),
                      dict(access_token='fake', token_type=None),
                      dict(access_token='fake\nheader', token_type='Bearer')):
            session = MagicMock()
            session.post.return_value = response(value=token)
            with patch.object(drive.requests, 'Session', return_value=session), self.assertRaises(ValueError):
                with self.client():
                    self.fail('Invalid token was accepted')
            session.get.assert_not_called()
            session.close.assert_called_once()

    def test_upload_is_verified_against_size_sha256_and_approved_parent(self):
        with tempfile.TemporaryDirectory(dir='tests') as folder:
            path, proof, stored = self.fixture(Path(folder))
            client = self.client()
            client.session = MagicMock()
            client.session.post.return_value = response(headers={'Location': LOCATION})
            client.session.put.return_value = response(value=dict(id=FILE_ID))
            client.session.get.return_value = response(value=stored)
            self.assertEqual(client.upload(path, proof, time.monotonic() + 10), FILE_ID)
            self.assertEqual(client.session.post.call_args.kwargs['json']['parents'], [FOLDER])
            self.assertFalse(client.session.put.call_args.kwargs['allow_redirects'])

    def test_untrusted_session_url_is_rejected_without_sending_backup(self):
        for location in ('http://www.googleapis.com/upload/drive/v3/files?id=x',
                         'https://attacker.example/upload/drive/v3/files?id=x',
                         'https://www.googleapis.com@attacker.example/upload/drive/v3/files?id=x', ''):
            with self.subTest(location=location), tempfile.TemporaryDirectory(dir='tests') as folder:
                path, proof, _ = self.fixture(Path(folder))
                client = self.client()
                client.session = MagicMock()
                client.session.post.return_value = response(headers={'Location': location})
                with self.assertRaises(ValueError):
                    client.upload(path, proof, time.monotonic() + 10)
                client.session.put.assert_not_called()

    def test_mismatched_drive_copy_never_authorizes_migration(self):
        for mutation in (dict(size='0'), dict(sha256Checksum='0' * 64),
                         dict(parents=['different_folder']), dict(trashed=True), dict(id='wrong_file_id')):
            with self.subTest(mutation=mutation), tempfile.TemporaryDirectory(dir='tests') as folder:
                path, proof, stored = self.fixture(Path(folder))
                client = self.client()
                client.session = MagicMock()
                client.session.post.return_value = response(headers={'Location': LOCATION})
                client.session.put.return_value = response(value=dict(id=FILE_ID))
                client.session.get.return_value = response(value=dict(stored, **mutation))
                with self.assertRaisesRegex(ValueError, 'verification failed'):
                    client.upload(path, proof, time.monotonic() + 10)

    def test_changed_backup_and_timeout_fail_before_network_upload(self):
        with tempfile.TemporaryDirectory(dir='tests') as folder:
            path, proof, _ = self.fixture(Path(folder))
            client = self.client()
            client.session = MagicMock()
            with self.assertRaises(TimeoutError):
                client.upload(path, proof, time.monotonic() - 1)
            with self.assertRaises(ValueError):
                client.upload(path, dict(proof, sha256='0' * 64), time.monotonic() + 10)
            client.session.post.assert_not_called()

    def test_chunk_acknowledgement_is_exact_and_no_failed_request_is_retried(self):
        with tempfile.TemporaryDirectory(dir='tests') as folder:
            path, proof, _ = self.fixture(Path(folder))
            client = self.client()
            client.session = MagicMock()
            client.session.post.return_value = response(headers={'Location': LOCATION})
            client.session.put.return_value = response(308, headers={'Range': 'bytes=0-2'})
            with patch.object(drive, 'CHUNK_BYTES', 8), self.assertRaises(ValueError):
                client.upload(path, proof, time.monotonic() + 10)
            self.assertEqual(client.session.put.call_count, 1)

    def test_metadata_size_limit_rejects_unbounded_responses(self):
        result = response()
        result.iter_content.return_value = [b'x' * 65537]
        with self.assertRaises(ValueError):
            drive.bounded_json(result)


if __name__ == '__main__':
    unittest.main()
