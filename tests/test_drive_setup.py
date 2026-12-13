"""No-network tests for narrow Picker consent and encrypted secret bootstrap."""

import base64
import json
from urllib.parse import parse_qs, urlsplit
import unittest
from unittest.mock import MagicMock, patch

from nacl.public import PrivateKey, SealedBox

from scripts import setup_drive_backup as setup


def response(status=200, value=None):
    result = MagicMock()
    result.__enter__.return_value = result
    result.status_code = status
    result.iter_content.return_value = [json.dumps(value or {}).encode()]
    return result


class DriveSetupTests(unittest.TestCase):
    def session(self):
        with patch.object(setup.requests, 'Session'):
            session = setup.SetupSession('http://127.0.0.1:12345')
        session.github = MagicMock()
        session.google = MagicMock()
        session.github.headers = {}
        self.addCleanup(session.close)
        key = PrivateKey.generate()
        public_key = base64.b64encode(bytes(key.public_key)).decode('ascii')
        session.github.request.return_value = response(value=dict(key=public_key, key_id='fake-key-id'))
        return session, key

    def begin(self, session):
        return session.begin(dict(installed=dict(client_id='client.apps.googleusercontent.com',
                                                client_secret='fake-client-secret')), 'fake-github-token')

    def callback(self, session, **changes):
        query = dict(state=[session.state], picked_file_ids=[setup.FOLDER], scope=[setup.SCOPE], code=['fake-code'])
        query.update(changes)
        return query

    def authorize(self, session):
        self.begin(session)
        session.google.post.return_value = response(value=dict(access_token='fake-access',
                                                               refresh_token='fake-refresh', token_type='Bearer',
                                                               scope=setup.SCOPE))
        session.google.get.side_effect = [response(value=dict(id=setup.FOLDER, trashed=False,
            mimeType='application/vnd.google-apps.folder', capabilities=dict(canAddChildren=True))),
            response(value=dict(permissions=[dict(type='user')]))]
        session.authorize(self.callback(session))

    def test_picker_uses_only_drive_file_with_pkce_and_the_approved_folder(self):
        session, _ = self.session()
        query = parse_qs(urlsplit(self.begin(session)).query)
        self.assertEqual(query['scope'], [setup.SCOPE])
        self.assertEqual(query['file_ids'], [setup.FOLDER])
        self.assertEqual(query['trigger_onepick'], ['true'])
        self.assertEqual(query['allow_folder_selection'], ['true'])
        self.assertEqual(query['code_challenge_method'], ['S256'])
        self.assertEqual(query['redirect_uri'], ['http://127.0.0.1:12345/'])
        self.assertEqual(query['state'], [session.state])

    def test_wrong_state_folder_or_scope_never_exchanges_authorization_code(self):
        for changes in (dict(state=['wrong']), dict(state=['non-ascii-\u00e9']), dict(picked_file_ids=['another-folder']),
                        dict(scope=['https://www.googleapis.com/auth/drive']), dict(code=['one', 'two'])):
            with self.subTest(changes=changes):
                session, _ = self.session()
                self.begin(session)
                with self.assertRaises(ValueError):
                    session.authorize(self.callback(session, **changes))
                session.google.post.assert_not_called()

    def test_browser_rebinding_cross_origin_and_missing_session_are_rejected(self):
        good = dict(Host='127.0.0.1:12345', Origin='http://127.0.0.1:12345',
                    Cookie='other=not-a-credential; setup=expected', **{'Content-Type': 'application/json'})
        setup.validate_browser(good, 'http://127.0.0.1:12345', 'expected', 'csrf')
        for change in (dict(Host='attacker.example'), dict(Origin='https://attacker.example'),
                       dict(Cookie='setup=wrong'), {'Content-Type': 'text/plain'}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                setup.validate_browser(dict(good, **change), 'http://127.0.0.1:12345', 'expected', 'csrf')

    def test_encryption_uses_github_compatible_sealed_boxes(self):
        private = PrivateKey.generate()
        public = base64.b64encode(bytes(private.public_key)).decode('ascii')
        encrypted = setup.encrypt_secret(public, 'fake-secret-value')
        self.assertEqual(SealedBox(private).decrypt(base64.b64decode(encrypted)), b'fake-secret-value')
        self.assertNotIn('fake-secret-value', encrypted)
        with self.assertRaises(ValueError):
            setup.encrypt_secret(base64.b64encode(b'short').decode(), 'fake-secret-value')

    def test_authorized_tokens_are_sent_only_as_encrypted_github_values(self):
        session, private = self.session()
        self.authorize(session)
        session.github.get.return_value = response(404)
        session.github.request.side_effect = [response(201), response(204), response(201), response(201)]
        session.github.request.reset_mock()
        session.save()
        self.assertTrue(session.finished)
        self.assertIsNone(session.refresh)
        self.assertIsNone(session.client)
        writes = [call for call in session.github.request.call_args_list if call.args[0] == 'PUT']
        self.assertEqual(len(writes), 3)
        decoded = [SealedBox(private).decrypt(base64.b64decode(call.kwargs['json']['encrypted_value'])).decode()
                   for call in writes]
        self.assertCountEqual(decoded, ['client.apps.googleusercontent.com', 'fake-client-secret', 'fake-refresh'])
        self.assertEqual(len([call for call in session.github.request.call_args_list if call.args[0] == 'POST']), 1)

    def test_existing_different_console_variable_prevents_any_secret_overwrite(self):
        session, _ = self.session()
        self.authorize(session)
        session.github.get.return_value = response(value=dict(value='different-console'))
        session.github.request.reset_mock()
        with self.assertRaises(ValueError):
            session.save()
        session.github.request.assert_not_called()

    def test_public_folder_does_not_mark_credentials_ready(self):
        session, _ = self.session()
        self.begin(session)
        session.google.post.return_value = response(value=dict(access_token='fake', refresh_token='fake', token_type='Bearer'))
        session.google.get.side_effect = [response(value=dict(id=setup.FOLDER, trashed=False,
            mimeType='application/vnd.google-apps.folder', capabilities=dict(canAddChildren=True))),
            response(value=dict(permissions=[dict(type='anyone')]))]
        with self.assertRaises(ValueError):
            session.authorize(self.callback(session))
        self.assertFalse(session.ready)
        self.assertIsNone(session.refresh)

    def test_saving_before_consent_and_replaying_callback_are_rejected(self):
        session, _ = self.session()
        with self.assertRaises(ValueError):
            session.save()
        self.authorize(session)
        with self.assertRaises(ValueError):
            session.authorize(self.callback(session))

    def test_session_cleanup_removes_in_memory_github_authorization(self):
        session, _ = self.session()
        self.begin(session)
        session.close()
        self.assertNotIn('Authorization', session.github.headers)

    def test_bad_github_permissions_report_only_stage_and_http_status(self):
        session, _ = self.session()
        session.github.request.return_value = response(403)
        with self.assertRaises(ValueError) as raised:
            self.begin(session)
        self.assertEqual(session.stage, 'github_public_key')
        self.assertEqual(session.last_http_status, 403)
        self.assertNotIn('fake-github-token', str(raised.exception))

    def test_web_client_json_is_distinguished_from_desktop_client_json(self):
        session, _ = self.session()
        with self.assertRaises(ValueError):
            session.begin(dict(web=dict(client_id='client.apps.googleusercontent.com',
                                        client_secret='fake-secret')), 'fake-token')
        self.assertEqual(session.stage, 'desktop_client_json')
        self.assertIsNone(session.last_http_status)

    def test_idle_connection_logging_never_uses_an_unparsed_command_or_oauth_url(self):
        handler = setup.SetupHandler.__new__(setup.SetupHandler)
        with self.assertLogs(setup.logger, level='DEBUG') as logs:
            handler.log_message('%s', 'must-not-log-oauth-code')
        self.assertIn('unparsed', logs.output[0])
        self.assertNotIn('must-not-log-oauth-code', logs.output[0])


if __name__ == '__main__':
    unittest.main()
