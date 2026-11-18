"""Health probe checks against a local stand-in for the site; no network or production state."""
import base64
import hashlib
import json
import re
import sys
import tempfile
import threading
import unittest
from contextlib import redirect_stderr, redirect_stdout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import StringIO
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
try:
    import healthcheck
finally:
    sys.path.pop(0)

REVISION = '6efc9b410c37a88a05bb85dcf310c0513b53be08'
SHELL = (b'<!doctype html><html><head><script type="module" crossorigin src="/assets/index-AbC123.js"></script></head>'
         b'<body><div id="root"></div></body></html>')
HEADERS = {'Content-Security-Policy': "default-src 'self'; frame-ancestors 'none'",
           'Strict-Transport-Security': 'max-age=31536000', 'X-Content-Type-Options': 'nosniff'}


class Site:
    """Configurable stand-in: one server plays both the loopback API and the public site."""

    def __init__(self):
        self.health = {'status': 'ok', 'engine_available': True, 'revision': REVISION[:12]}
        self.release = {'revision': REVISION, 'built_at': '20261118T000000Z'}
        self.page_headers, self.websocket_status, self.failures_left, self.agents = dict(HEADERS), 101, 0, []
        self.secret = 'a private idea that must never be logged'
        site = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def send(self, status, body, content_type, headers=()):
                self.send_response(status)
                self.send_header('Content-Type', content_type)
                self.send_header('Content-Length', str(len(body)))
                for name, value in dict(headers).items():
                    self.send_header(name, value)
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                site.agents.append(self.headers.get('User-Agent'))
                if site.failures_left:
                    site.failures_left -= 1
                    return self.send(502, site.secret.encode(), 'text/plain')
                if self.path == '/ws':
                    return self.upgrade()
                routes = {'/api/health': site.health, '/api/stats': {'total': 14, 'seeds': 2}, '/release.json': site.release}
                if self.path in routes:
                    return self.send(200, json.dumps(routes[self.path]).encode(), 'application/json')
                if self.path == '/':
                    return self.send(200, SHELL, 'text/html', site.page_headers)
                if self.path == '/assets/index-AbC123.js':
                    return self.send(200, b'export {}', 'application/javascript')
                self.send(404, site.secret.encode(), 'text/plain')

            def upgrade(self):
                if site.websocket_status != 101 or self.headers.get('Origin') != site.origin:
                    return self.send(403, site.secret.encode(), 'text/plain')
                accept = base64.b64encode(hashlib.sha1((self.headers['Sec-WebSocket-Key'] + healthcheck.WS_GUID).encode()).digest())
                self.send_response(101)
                self.send_header('Upgrade', 'websocket')
                self.send_header('Connection', 'Upgrade')
                self.send_header('Sec-WebSocket-Accept', accept.decode())
                self.end_headers()
                self.wfile.flush()
                site.close_frame = self.rfile.read(8)
                site.closed.set()
                self.close_connection = True

        self.server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.url = f'http://127.0.0.1:{self.server.server_address[1]}'
        self.origin = self.url
        self.close_frame, self.closed = b'', threading.Event()
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def stop(self):
        self.server.shutdown()
        self.server.server_close()


class ProbeTests(unittest.TestCase):
    def setUp(self):
        self.site = Site()
        self.addCleanup(self.site.stop)
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.api, self.web = Path(directory.name, 'api'), Path(directory.name, 'web')
        self.api.mkdir()
        self.web.mkdir()
        (self.api / 'runtime.env').write_text(f'APP_REVISION={REVISION}\nUNISON_BIN=/opt/unison-runtime/ucm/ucm-bin\n')
        (self.web / 'release.json').write_text(json.dumps({'revision': REVISION}))

    def probe(self, *extra) -> tuple[int, str]:
        output = StringIO()
        with redirect_stdout(output):
            status = healthcheck.main(['--local', self.site.url, '--public', self.site.url, '--api-release', str(self.api),
                                       '--site-release', str(self.web), '--timeout', '5', '--retry-delay', '0', *extra])
        return status, output.getvalue()

    def test_healthy_site_passes_every_check_with_a_named_client(self):
        status, output = self.probe()
        self.assertEqual(status, 0, output)
        self.assertRegex(output, r'^healthy: revision 6efc9b410c37, 6 checks in ')
        # Cloudflare blocks the default Python user agent; every request names the probe.
        self.assertEqual(set(self.site.agents), {healthcheck.USER_AGENT})
        # The probe ends the WebSocket with a masked close frame carrying status 1000.
        self.assertTrue(self.site.closed.wait(5))
        frame = self.site.close_frame
        self.assertEqual(frame[:2], b'\x88\x82')
        self.assertEqual(bytes(b ^ frame[2 + i % 4] for i, b in enumerate(frame[6:8])), (1000).to_bytes(2, 'big'))

    def assert_fails(self, check: str, pattern: str, *extra):
        status, output = self.probe('--attempts', '2', *extra)
        self.assertEqual(status, 1, output)
        self.assertRegex(output, rf'(?m)^attempt 2: {check}: .*{pattern}')
        self.assertRegex(output, rf'(?m)^unhealthy: .*\b{check}\b.* failed 2 times$')
        # Response bodies can hold user-written ideas and are never echoed.
        self.assertNotIn(self.site.secret, output)
        return output

    def test_each_failure_is_named(self):
        self.site.health = {**self.site.health, 'revision': 'ffffffffffff'}
        self.assert_fails('api', "runs 'ffffffffffff', the installed API is 6efc9b410c37")
        self.site.health = {**self.site.health, 'revision': REVISION[:12], 'engine_available': False}
        self.assert_fails('api', 'engine is not available')
        self.site.health['engine_available'] = True
        self.site.release = {'revision': 'f' * 40}
        self.assert_fails('release', 'serves frontend')
        self.site.release = {'revision': REVISION}
        del self.site.page_headers['Strict-Transport-Security']
        self.assert_fails('page', 'lacks Strict-Transport-Security')
        self.site.page_headers = dict(HEADERS)
        self.site.websocket_status = 403
        self.assert_fails('websocket', 'answered HTTP 403')

    def test_frontend_and_api_from_different_commits_fail(self):
        other = 'a' * 40
        (self.web / 'release.json').write_text(json.dumps({'revision': other}))
        self.site.release = {'revision': other}
        self.assert_fails('release', 'differ')

    def test_unreachable_service_and_broken_install_fail(self):
        self.assert_fails('api', 'ConnectionRefusedError', '--local', 'http://127.0.0.1:9')
        (self.api / 'runtime.env').unlink()
        self.assert_fails('install', 'cannot read the installed release')

    def test_transient_failures_are_retried_before_alerting(self):
        self.site.failures_left = 3
        status, output = self.probe('--attempts', '2')
        self.assertEqual(status, 0, output)
        self.assertIn('attempt 1: api: /api/health answered HTTP 502', output)
        self.assertRegex(output, r'(?m)^healthy: .*\(attempt 2\)$')
        self.assertNotIn(self.site.secret, output)

    def test_only_base_urls_are_accepted(self):
        for value in ('ftp://host', 'https://host/path', 'https://', 'host:80', 'https://host?x=1'):
            with self.subTest(value=value), self.assertRaises(SystemExit), redirect_stderr(StringIO()):
                healthcheck.main(['--public', value])


class UnitTests(unittest.TestCase):
    def read(self, name: str) -> str:
        return (ROOT / 'infra/systemd' / name).read_text()

    def test_probe_is_sandboxed_and_independent_of_the_release(self):
        unit = self.read('unison-health.service')
        for setting in ('DynamicUser=yes', 'ProtectSystem=strict', 'ProtectHome=yes', 'NoNewPrivileges=yes',
                        'CapabilityBoundingSet=\n', 'ExecStart=/usr/bin/python3 -I /usr/local/libexec/unison/healthcheck.py ',
                        'InaccessiblePaths=/var/lib/unison-backend -/etc/unison-backend -/var/backups/unison-backend -/var/lib/unison-backups\n'):
            self.assertIn(setting, unit)
        # It must not read snapshots or credentials, nor skip itself when the release is gone.
        self.assertNotRegex(unit, r'(?m)^(User|Group|SupplementaryGroups|LoadCredential|Condition\w+)=')
        self.assertIn('OnUnitActiveSec=5min', self.read('unison-health.timer'))

    def test_offsite_check_cannot_skip_itself(self):
        unit = self.read('unison-offsite-check.service')
        self.assertIn('offsite.py check --source /var/lib/unison-backups --remote gdrive-vps-crypt:apps/unison.micutu.com', unit)
        for setting in ('DynamicUser=yes', 'SupplementaryGroups=unisonapp', 'CacheDirectory=unison-offsite-check\n',
                        'LoadCredential=rclone.conf:/etc/unison-backend/offsite-rclone.conf'):
            self.assertIn(setting, unit)
        self.assertNotRegex(unit, r'(?m)^(Condition\w+|User|Group|StateDirectory)=')
        self.assertIn('Persistent=true', self.read('unison-offsite-check.timer'))

    def test_deploy_installs_the_probe_timers_and_alert_drop_ins(self):
        deploy = (ROOT / 'deploy.sh').read_text()
        self.assertIn('install -m 0755 "$project_dir/scripts/healthcheck.py" /usr/local/libexec/unison/healthcheck.py', deploy)
        self.assertIn('for unit in unison-backend unison-backup unison-offsite unison-offsite-check unison-health; do', deploy)
        self.assertIn('enable --now unison-backup.timer unison-health.timer', deploy)
        self.assertIn('enable --now unison-offsite-check.timer', deploy)
        self.assertIn('OnFailure=swift-vapor-alert@%n.service', self.read('alert.conf'))
        self.assertIn('OnSuccess=swift-vapor-resolved@%n.service', self.read('resolved.conf'))
        for name in re.findall(r'unison-\{([a-z,-]+)\}\.(service|timer)', deploy):
            for unit in name[0].split(','):
                self.assertTrue((ROOT / 'infra/systemd' / f'unison-{unit}.{name[1]}').is_file(), unit)


if __name__ == '__main__':
    unittest.main()
