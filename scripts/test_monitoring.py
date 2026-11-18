"""Health probe checks against a local stand-in for the site; no network or production state."""
import base64
import hashlib
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from datetime import datetime, timedelta, timezone
from contextlib import redirect_stderr, redirect_stdout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import StringIO
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
try:
    import healthcheck
    import logwatch
finally:
    sys.path.pop(0)
NGINX = shutil.which('nginx') or next((p for p in ('/usr/sbin/nginx',) if os.access(p, os.X_OK)), None)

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


NOW = datetime(2026, 11, 18, 20, 0, tzinfo=timezone.utc)


def entry(minutes_ago: float, status: int = 200, path: str = '/api/idea', method: str = 'GET', client: str = '203.0.113.0/24') -> str:
    moment = (NOW - timedelta(minutes=minutes_ago)).astimezone(timezone(timedelta(hours=2)))
    return f'{moment.isoformat()} {client} "{method} {path} HTTP/2.0" {status} 120 0.004 -'


class LogwatchTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.log = Path(directory.name, 'unison.access.log')

    def write(self, lines, rotated=()):
        self.log.write_text(''.join(f'{line}\n' for line in lines))
        if rotated:
            self.log.with_name(self.log.name + '.1').write_text(''.join(f'{line}\n' for line in rotated))

    def watch(self, *extra) -> tuple[int, str]:
        output = StringIO()
        with redirect_stdout(output):
            status = logwatch.main(['--log', str(self.log), '--now', NOW.isoformat(), *extra])
        return status, output.getvalue()

    def test_quiet_traffic_passes_and_old_bursts_are_ignored(self):
        old_burst = [entry(16 + n / 10, 502) for n in range(50)] + [entry(20, 429)] * 400 + [entry(30, 507)]
        self.write(old_burst + [entry(n) for n in range(14, -1, -1)] + [entry(1, 502)] * 9 + [entry(0.5, 429)] * 299)
        status, output = self.watch()
        self.assertEqual(status, 0, output)
        self.assertEqual(output, 'ok: 323 requests in 15 min, 9 server errors, 299 rate-limited\n')

    def test_server_errors_are_reported_by_route_and_network(self):
        lines = [entry(n / 2, 502, f'/api/idea/{n}/branch', 'POST', f'198.51.{n % 2}.0/24') for n in range(8)]
        lines += [entry(3, 504, '/api/preview', 'POST'), entry(2, 500, '/api/stats'), entry(1)]
        self.write(lines)
        status, output = self.watch()
        self.assertEqual(status, 1, output)
        self.assertEqual(output, 'server errors in the last 15 min: 10 from 3 networks; 502 POST /api/idea/{n}/branch x8, '
                                 '504 POST /api/preview x1, 500 GET /api/stats x1 (limit 10)\n')
        self.assertNotIn('198.51', output)

    def test_rate_limits_capacity_and_rotation(self):
        # The burst started before midnight's rotation; both files count.
        self.write([entry(1, 429)] * 150 + [entry(0, 507, '/api/idea', 'POST')], rotated=[entry(12, 429, '/i/7')] * 150)
        status, output = self.watch()
        self.assertEqual(status, 1, output)
        self.assertIn('rate limited in the last 15 min: 300 from 1 network; 429 GET /i/{n} x150, 429 GET /api/idea x150 (limit 300)', output)
        self.assertIn('board capacity reached, new ideas are refused in the last 15 min: 1 from 1 network; 507 POST /api/idea x1', output)
        self.assertEqual(self.watch('--max-rate-limited', '301')[1].count('\n'), 1)

    def test_a_log_in_another_format_is_reported(self):
        combined = '203.0.113.7 - - [18/Nov/2026:21:59:00 +0200] "GET /api/idea?q=private HTTP/2.0" 200 9 "-" "agent"'
        self.write([combined, entry(1)])
        self.assertEqual(self.watch()[0], 0)
        # After a reload, an old worker logs a WebSocket that closes later in the old format.
        self.write([entry(1), combined])
        self.assertEqual(self.watch()[0], 0)
        for lines in ([entry(20), combined], [combined] * 3):
            self.write(lines)
            status, output = self.watch()
            self.assertEqual(status, 1)
            self.assertIn('has no line in the unison_private format in the last 15 min; check the vhost', output)
            self.assertNotIn('private', output.replace('unison_private', ''))
        self.log.unlink()
        self.assertEqual(self.watch(), (0, 'ok: 0 requests in 15 min, 0 server errors, 0 rate-limited\n'))

    def test_route_shapes_are_bounded_and_plain(self):
        self.assertEqual(logwatch.route('GET', '/i/123456'), 'GET /i/{n}')
        self.assertEqual(logwatch.route('<x>', '/a b/"<script>"'), '? /a?b/??script??')
        self.assertEqual(len(logwatch.route('GET', '/x' * 200)), 64)

    def test_only_the_tail_of_a_large_log_is_read(self):
        self.write(['x' * 50] * 10 + [entry(1)])
        lines = logwatch.tail_lines(self.log, limit=len(entry(1)) + 10)
        self.assertEqual(lines, [entry(1)])


@unittest.skipUnless(NGINX, 'nginx is not installed')
class NginxFormatTests(unittest.TestCase):
    def test_private_format_keeps_no_query_agent_referrer_or_full_address(self):
        work = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, work)
        with socket.socket() as probe:
            probe.bind(('127.0.0.1', 0))
            port = probe.getsockname()[1]
        (work / 'nginx.conf').write_text(f"""pid {work}/nginx.pid;
error_log {work}/error.log;
daemon off;
events {{}}
http {{
  include {ROOT}/infra/nginx/unison-limits.conf;
  server {{
    listen 127.0.0.1:{port};
    set_real_ip_from 127.0.0.1;
    real_ip_header X-Test-Client;
    access_log {work}/access.log unison_private;
    location / {{ return 204; }}
  }}
}}
""")
        server = subprocess.Popen([NGINX, '-p', str(work), '-c', str(work / 'nginx.conf')], stderr=subprocess.DEVNULL)
        self.addCleanup(server.wait, 10)
        self.addCleanup(server.terminate)
        clients = {'203.0.113.77': '203.0.113.0/24', '2001:db8:1234:5678:9abc:def0:1:2': '2001:db8:1234:5678::/64',
                   '2001:db8::1': '2001:db8::/32', '2001:db8:1234::5': '2001:db8::/32', '::1': '-'}
        for _ in range(50):
            try:
                urllib.request.urlopen(f'http://127.0.0.1:{port}/ready', timeout=1)
                break
            except OSError:
                time.sleep(0.1)
        for address in clients:
            request = urllib.request.Request(f'http://127.0.0.1:{port}/api/idea?q=my+private+search&limit=200',
                                             headers={'X-Test-Client': address, 'User-Agent': 'AgentSecret',
                                                      'Referer': 'https://referrer.example/secret'})
            urllib.request.urlopen(request, timeout=5)
        for _ in range(50):
            lines = (work / 'access.log').read_text().splitlines() if (work / 'access.log').exists() else []
            if len(lines) == len(clients) + 1:
                break
            time.sleep(0.1)
        logged = lines[1:]
        self.assertEqual([line.split(' ')[1] for line in logged], list(clients.values()))
        for line in logged:
            self.assertRegex(line, r' "GET /api/idea HTTP/1.1" 204 0 \S+ -$')
            for leaked in ('private', 'Secret', 'secret', 'referrer', '203.0.113.77', ':5678:9abc'):
                self.assertNotIn(leaked, line)
            self.assertIsNotNone(logwatch.parse(line), line)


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

    def test_log_watch_sees_only_its_access_log_and_no_network(self):
        unit = self.read('unison-logwatch.service')
        for setting in ('DynamicUser=yes', 'SupplementaryGroups=adm\n', 'TemporaryFileSystem=/var/log:ro\n', 'PrivateNetwork=yes',
                        'BindReadOnlyPaths=/var/log/nginx/unison.micutu.com.access.log -/var/log/nginx/unison.micutu.com.access.log.1\n',
                        'RestrictAddressFamilies=AF_UNIX\n', 'IPAddressDeny=any', 'ProtectSystem=strict',
                        'ExecStart=/usr/bin/python3 -I /usr/local/libexec/unison/logwatch.py '):
            self.assertIn(setting, unit)
        self.assertNotRegex(unit, r'(?m)^(User|Group|LoadCredential|Condition\w+)=')
        self.assertIn('OnUnitActiveSec=5min', self.read('unison-logwatch.timer'))
        vhost = (ROOT / 'nginx.conf').read_text()
        self.assertEqual(vhost.count('access_log /var/log/nginx/unison.micutu.com.access.log unison_private;'), 2)
        self.assertNotRegex(vhost, r'access_log (?!/var/log/nginx/unison.micutu.com.access.log unison_private;)')
        self.assertIn('limit_req_log_level info;', vhost)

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
        self.assertIn('install -m 0755 "$project_dir/scripts/healthcheck.py" "$project_dir/scripts/logwatch.py" /usr/local/libexec/unison/', deploy)
        self.assertIn('periodic_units=(unison-backup unison-offsite unison-offsite-check unison-health unison-logwatch '
                      'unison-restore-drill unison-restore-drill-api)', deploy)
        self.assertIn('for unit in unison-backend "${periodic_units[@]}"; do\n    drop_in "$unit" alert.conf', deploy)
        self.assertIn('for unit in "${periodic_units[@]}"; do\n    drop_in "$unit" resolved.conf', deploy)
        self.assertIn('enable --now unison-backup.timer unison-health.timer unison-logwatch.timer', deploy)
        self.assertIn('enable --now unison-offsite-check.timer unison-restore-drill.timer', deploy)
        self.assertIn('OnFailure=swift-vapor-alert@%n.service', self.read('alert.conf'))
        self.assertIn('OnSuccess=swift-vapor-resolved@%n.service', self.read('resolved.conf'))
        for name in re.findall(r'unison-\{([a-z,-]+)\}\.(service|timer)', deploy):
            for unit in name[0].split(','):
                self.assertTrue((ROOT / 'infra/systemd' / f'unison-{unit}.{name[1]}').is_file(), unit)


if __name__ == '__main__':
    unittest.main()
