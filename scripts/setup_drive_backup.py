"""Loopback-only Google Picker consent and encrypted GitHub secret bootstrap.

No credentials are printed, written to disk, or included in request logs.
Google's desktop Picker flow grants only drive.file and the selected folder.
"""

import base64
import hashlib
from http.server import BaseHTTPRequestHandler, HTTPServer
from http.cookies import CookieError, SimpleCookie
import json
import logging
import secrets
import time
from urllib.parse import parse_qs, urlencode, urlsplit

import requests

from scripts.drive_backup import API as DRIVE_API, bounded_json

REPOSITORY = 'gaurav-chhajer/Jobspresso'
FOLDER = '1hEjfbohN59bQ0NJcC87VV_CSC0P6hmTK'
CONSOLE = '49305085'
SCOPE = 'https://www.googleapis.com/auth/drive.file'
GITHUB_API = 'https://api.github.com/repos/' + REPOSITORY
logger = logging.getLogger(__name__)


def text(value, maximum=8192):
    if not isinstance(value, str) or not value or len(value) > maximum or '\r' in value or '\n' in value:
        raise ValueError('Invalid credential setup input')
    return value


def encrypt_secret(public_key, value):
    # GitHub requires libsodium sealed boxes; never implement this primitive.
    from nacl.public import PublicKey, SealedBox
    from nacl.exceptions import CryptoError
    key = base64.b64decode(text(public_key), validate=True)
    if len(key) != 32:
        raise ValueError('Invalid GitHub public key')
    try:
        encrypted = SealedBox(PublicKey(key)).encrypt(text(value).encode('utf-8'))
    except CryptoError as error:
        raise ValueError('GitHub secret encryption failed') from error
    return base64.b64encode(encrypted).decode('ascii')


class SetupSession:
    def __init__(self, origin):
        self.origin = origin
        self.csrf = secrets.token_urlsafe(32)
        self.cookie = secrets.token_urlsafe(32)
        self.state = None
        self.verifier = None
        self.client = None
        self.refresh = None
        self.public_key = None
        self.ready = False
        self.finished = False
        self.stage = 'awaiting_input'
        self.last_http_status = None
        self.google = requests.Session()
        self.github = requests.Session()
        self.github.headers.update(Accept='application/vnd.github+json')

    def close(self):
        self.google.close()
        self.github.close()
        self.github.headers.pop('Authorization', None)
        self.client = self.refresh = self.verifier = self.state = None

    def github_request(self, method, path, expected=(200,), **kwargs):
        with self.github.request(method, GITHUB_API + path, timeout=(10, 30),
                                 stream=True, allow_redirects=False, **kwargs) as response:
            self.last_http_status = response.status_code
            if response.status_code not in expected:
                raise ValueError('GitHub setup request was rejected; check repository permissions')
            return bounded_json(response) if response.status_code == 200 else {}

    def begin(self, credentials, github_token):
        self.stage = 'desktop_client_json'
        self.last_http_status = None
        if self.ready or self.finished:
            raise ValueError('This setup session has already been authorized')
        if not isinstance(credentials, dict) or not isinstance(credentials.get('installed'), dict):
            raise ValueError('Choose a downloaded Desktop OAuth client JSON file')
        client = credentials['installed']
        client_id = text(client.get('client_id'))
        if not client_id.endswith('.apps.googleusercontent.com'):
            raise ValueError('Invalid Google Desktop OAuth client')
        self.client = dict(client_id=client_id, client_secret=text(client.get('client_secret')))
        self.github.headers['Authorization'] = 'Bearer ' + text(github_token)
        self.stage = 'github_public_key'
        self.public_key = self.github_request('GET', '/actions/secrets/public-key')
        text(self.public_key.get('key_id'), 200)
        # Validate the key before any OAuth grant or credential writes.
        key = base64.b64decode(text(self.public_key.get('key')), validate=True)
        if len(key) != 32:
            raise ValueError('Invalid GitHub repository public key')
        self.state = secrets.token_urlsafe(32)
        self.verifier = secrets.token_urlsafe(48)
        self.stage = 'google_consent'
        challenge = base64.urlsafe_b64encode(hashlib.sha256(self.verifier.encode('ascii')).digest()).rstrip(b'=').decode('ascii')
        parameters = dict(client_id=client_id, redirect_uri=self.origin + '/', response_type='code',
                          scope=SCOPE, access_type='offline', prompt='consent', state=self.state,
                          code_challenge=challenge, code_challenge_method='S256',
                          trigger_onepick='true', allow_folder_selection='true',
                          mimetypes='application/vnd.google-apps.folder', file_ids=FOLDER)
        return 'https://accounts.google.com/o/oauth2/v2/auth?' + urlencode(parameters)

    def authorize(self, query):
        self.stage = 'oauth_callback'
        self.last_http_status = None
        if self.ready or self.finished or self.client is None or self.state is None:
            raise ValueError('No OAuth request is awaiting authorization')
        if any(len(values) != 1 for values in query.values()):
            raise ValueError('Duplicate OAuth callback parameters')
        state = query.get('state', [''])[0]
        if not isinstance(state, str) or not state.isascii() or not secrets.compare_digest(state, self.state):
            raise ValueError('OAuth state verification failed')
        if (query.get('picked_file_ids') != [FOLDER] or query.get('scope') != [SCOPE]
                or 'error' in query):
            raise ValueError('Authorize only the approved backup folder with drive.file')
        code = text(query.get('code', [''])[0])
        self.stage = 'google_token'
        with self.google.post('https://oauth2.googleapis.com/token',
                              data=dict(grant_type='authorization_code', code=code, code_verifier=self.verifier,
                                        redirect_uri=self.origin + '/', **self.client),
                              timeout=(10, 30), stream=True, allow_redirects=False) as response:
            self.last_http_status = response.status_code
            response.raise_for_status()
            token = bounded_json(response)
        if token.get('token_type') not in ('Bearer', 'bearer'):
            raise ValueError('Invalid Google OAuth token type')
        access = text(token.get('access_token'))
        refresh = text(token.get('refresh_token'))
        if 'scope' in token and token['scope'] != SCOPE:
            raise ValueError('Google returned a broader authorization scope')
        headers = {'Authorization': 'Bearer ' + access}
        self.stage = 'drive_folder'
        self.last_http_status = None
        with self.google.get(DRIVE_API + 'files/' + FOLDER,
                             params=dict(fields='id,mimeType,trashed,capabilities(canAddChildren)', supportsAllDrives='true'),
                             headers=headers, timeout=(10, 30), stream=True, allow_redirects=False) as response:
            self.last_http_status = response.status_code
            response.raise_for_status()
            folder = bounded_json(response)
        if (folder.get('id') != FOLDER or folder.get('trashed') is not False
                or folder.get('mimeType') != 'application/vnd.google-apps.folder'
                or not isinstance(folder.get('capabilities'), dict)
                or folder['capabilities'].get('canAddChildren') is not True):
            raise ValueError('Google Picker did not grant write access to the approved folder')
        self.stage = 'drive_permissions'
        self.last_http_status = None
        with self.google.get(DRIVE_API + 'files/' + FOLDER + '/permissions',
                             params=dict(fields='permissions(type),nextPageToken', pageSize=100, supportsAllDrives='true'),
                             headers=headers, timeout=(10, 30), stream=True, allow_redirects=False) as response:
            self.last_http_status = response.status_code
            response.raise_for_status()
            permissions = bounded_json(response)
        grants = permissions.get('permissions')
        if (not isinstance(grants, list) or not grants or permissions.get('nextPageToken')
                or any(not isinstance(grant, dict) or grant.get('type') not in ('user', 'group') for grant in grants)):
            raise ValueError('Make the backup folder restricted before storing database backups')
        self.refresh = refresh
        self.verifier = self.state = None
        self.ready = True
        self.stage = 'awaiting_save'

    def save(self):
        if not self.ready or self.finished:
            raise ValueError('Authorize the folder before saving GitHub credentials')
        values = dict(GOOGLE_DRIVE_CLIENT_ID=self.client['client_id'],
                      GOOGLE_DRIVE_CLIENT_SECRET=self.client['client_secret'], GOOGLE_DRIVE_REFRESH_TOKEN=self.refresh)
        # Check the existing variable before changing any secrets. Never overwrite
        # a different console selected by the user.
        self.stage = 'github_console_check'
        self.last_http_status = None
        with self.github.get(GITHUB_API + '/actions/variables/PYTHONANYWHERE_CONSOLE_ID',
                             timeout=(10, 30), stream=True, allow_redirects=False) as response:
            exists = response.status_code == 200
            self.last_http_status = response.status_code
            if exists:
                if bounded_json(response).get('value') != CONSOLE:
                    raise ValueError('An existing console variable differs; review it before replacing')
            elif response.status_code != 404:
                raise ValueError('Cannot verify the repository console variable')
        self.stage = 'github_secrets'
        for name, value in values.items():
            self.github_request('PUT', '/actions/secrets/' + name, expected=(201, 204),
                                json=dict(encrypted_value=encrypt_secret(self.public_key['key'], value),
                                          key_id=self.public_key['key_id']))
        if not exists:
            self.stage = 'github_console_create'
            self.github_request('POST', '/actions/variables', expected=(201,),
                                json=dict(name='PYTHONANYWHERE_CONSOLE_ID', value=CONSOLE))
        self.refresh = self.client = None
        self.finished = True
        self.stage = 'complete'


def has_cookie(header, expected):
    if not isinstance(header, str) or len(header) > 8192:
        return False
    values = SimpleCookie()
    try:
        values.load(header)
    except CookieError as error:
        raise ValueError('Invalid setup cookie') from error
    value = values.get('setup')
    return value is not None and value.value.isascii() and secrets.compare_digest(value.value, expected)


def validate_browser(headers, origin, cookie, csrf):
    if headers.get('Host') != urlsplit(origin).netloc:
        raise ValueError('Untrusted setup Host header')
    if headers.get('Origin') != origin or headers.get('Content-Type') != 'application/json':
        raise ValueError('Untrusted setup Origin or content type')
    if not has_cookie(headers.get('Cookie'), cookie) or not isinstance(csrf, str) or not csrf.isascii():
        raise ValueError('Setup session verification failed')


class SetupHandler(BaseHTTPRequestHandler):
    def setup(self):
        super().setup()
        self.connection.settimeout(10)

    def log_message(self, format, *args):
        # OAuth codes and state arrive in URLs; never log request paths or bodies.
        command = getattr(self, 'command', None)
        logger.debug('Loopback credential setup HTTP method=%s', command if command in {'GET', 'POST'} else 'unparsed')

    def respond(self, status, content, mime='application/json', cookie=False):
        payload = content.encode('utf-8')
        self.send_response(status)
        self.send_header('Content-Type', mime + '; charset=utf-8')
        self.send_header('Content-Length', str(len(payload)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('Referrer-Policy', 'no-referrer')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('Content-Security-Policy', "default-src 'self'; script-src 'nonce-" + self.server.session.csrf + "'; style-src 'unsafe-inline'; frame-ancestors 'none'; form-action 'self'")
        if cookie:
            self.send_header('Set-Cookie', 'setup=' + self.server.session.cookie + '; HttpOnly; SameSite=Lax; Path=/')
        self.end_headers()
        self.wfile.write(payload)

    def do_GET(self):
        session = self.server.session
        if self.headers.get('Host') != urlsplit(session.origin).netloc or len(self.path) > 8192:
            self.respond(400, '{"error":"Untrusted setup request"}')
            return
        parsed = urlsplit(self.path)
        if parsed.path != '/':
            self.respond(404, '{"error":"Not found"}')
            return
        try:
            if parsed.query:
                if not has_cookie(self.headers.get('Cookie'), session.cookie):
                    raise ValueError('OAuth callback is missing its browser session')
                session.authorize(parse_qs(parsed.query, keep_blank_values=True, max_num_fields=20))
            body = confirmation_page(session.csrf) if session.ready else setup_page(session.csrf)
            self.respond(200, body, 'text/html', cookie=True)
        except (ValueError, requests.RequestException, OSError) as error:
            logger.error('Google Picker setup failed: stage=%s http_status=%s error=%s; secret values omitted',
                         session.stage, session.last_http_status, type(error).__name__)
            self.respond(400, '{"error":"Authorization was not verified. Check the selected folder, scope and OAuth client, then restart setup."}')

    def do_POST(self):
        session = self.server.session
        session.stage = 'request_validation'
        session.last_http_status = None
        try:
            if self.path not in ('/begin', '/save') or self.headers.get('Transfer-Encoding'):
                raise ValueError('Invalid setup request')
            length = self.headers.get('Content-Length', '')
            if not length.isascii() or not length.isdecimal() or not 0 < int(length) <= 65536:
                raise ValueError('Setup request exceeds the body limit')
            body = json.loads(self.rfile.read(int(length)))
            if not isinstance(body, dict):
                raise ValueError('Setup request must be an object')
            validate_browser(self.headers, session.origin, session.cookie, body.get('csrf'))
            if not secrets.compare_digest(body['csrf'], session.csrf):
                raise ValueError('Setup CSRF verification failed')
            if self.path == '/begin':
                url = session.begin(body.get('credentials'), body.get('github_token'))
                self.respond(200, json.dumps(dict(authorize_url=url)))
            else:
                session.save()
                self.respond(200, '{"saved":true}')
        except (ValueError, requests.RequestException, OSError) as error:
            logger.error('Credential setup request failed: stage=%s http_status=%s error=%s; secret values omitted',
                         session.stage, session.last_http_status, type(error).__name__)
            self.respond(400, json.dumps(dict(error='Setup could not complete. Check GitHub Secrets/Variables permissions and the Desktop OAuth client.',
                                             stage=session.stage, http_status=session.last_http_status)))


def setup_page(csrf):
    return '''<!doctype html><meta charset="utf-8"><title>Jobspresso backup setup</title>
<h1>Authorize the private backup folder</h1>
<p>This local helper requests only drive.file access to your selected backup folder.
Credentials go directly to encrypted GitHub Actions Secrets, never to chat or a local file.</p>
<form id="setup" autocomplete="off"><p><label>Desktop OAuth client JSON <input id="client" type="file" accept="application/json" required></label></p>
<p><label>GitHub token <input id="github" type="password" autocomplete="off" required></label></p>
<p>Use a fine-grained token for gaurav-chhajer/Jobspresso with repository Secrets and Variables read/write permissions.</p>
<button>Continue to Google consent and Picker</button></form><p id="status" role="status"></p>
<script nonce="''' + csrf + '''">
document.getElementById('setup').onsubmit=async event=>{event.preventDefault();const status=document.getElementById('status');
try{const credentials=JSON.parse(await document.getElementById('client').files[0].text());
const response=await fetch('/begin',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({csrf:"''' + csrf + '''",credentials,github_token:document.getElementById('github').value})});
const result=await response.json();if(!response.ok){status.textContent=result.error+' Step: '+result.stage+(result.http_status?' (HTTP '+result.http_status+')':'');return;}
document.getElementById('github').value='';document.getElementById('client').value='';location.assign(result.authorize_url);
}catch(error){status.textContent='Setup could not start. Check your Desktop client JSON and GitHub token permissions.';}};
</script>'''


def confirmation_page(csrf):
    return '''<!doctype html><meta charset="utf-8"><title>Confirm backup credentials</title>
<h1>Backup folder authorization verified</h1><p>Save or replace GOOGLE_DRIVE_CLIENT_ID,
GOOGLE_DRIVE_CLIENT_SECRET and GOOGLE_DRIVE_REFRESH_TOKEN in gaurav-chhajer/Jobspresso.
The helper also configures the existing deployment console variable when absent. No source is committed or deployed.</p>
<button id="save">Save/update the three GitHub Secrets</button><p id="status" role="status"></p>
<script nonce="''' + csrf + '''">
document.getElementById('save').onclick=async()=>{const button=document.getElementById('save');button.disabled=true;
try{const response=await fetch('/save',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({csrf:"''' + csrf + '''"})});
const result=await response.json();if(!response.ok)throw new Error(result.error||'Saving failed');
document.getElementById('status').textContent='Credentials saved securely to GitHub Actions Secrets. You may close this tab.';
}catch(error){document.getElementById('status').textContent='Saving did not complete. Some named secrets may have been saved; review GitHub before restarting.';}};
</script>'''


def main(port=0):
    logging.basicConfig(level=logging.INFO, format='%(levelname)s: %(message)s')
    with HTTPServer(('127.0.0.1', port), SetupHandler) as server:
        origin = 'http://127.0.0.1:' + str(server.server_port)
        session = SetupSession(origin)
        server.session = session
        server.timeout = 1
        deadline = time.monotonic() + 1200
        try:
            logger.info('Open %s in your browser. Setup expires in 20 minutes; do not send credentials through chat.', origin)
            while not session.finished and time.monotonic() < deadline:
                server.handle_request()
            if not session.finished:
                logger.error('Credential setup expired without completion')
                return 1
            logger.info('Google Drive credentials saved to GitHub Actions Secrets')
            return 0
        finally:
            session.close()


if __name__ == '__main__':
    raise SystemExit(main())
