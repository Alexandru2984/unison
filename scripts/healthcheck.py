#!/usr/bin/env python3
"""Production health probe for Idea Evolution, run every five minutes by unison-health.timer.

It checks what a visitor depends on, from the API outwards:

  api        loopback /api/health: healthy, engine present, running the installed release
  stats      loopback /api/stats: the database answers a real query
  public     /api/health through Cloudflare, the tunnel and Nginx: the same revision
  release    /release.json: the served frontend is the installed one, from the API's commit
  page       /: the application shell with its security headers, and its entry script
  websocket  /ws: the live-update connection is accepted

A failed round is retried after a pause, so a deployment's restart or one lost
packet does not page anyone. Output names failing checks only. Response bodies,
which can contain user-written ideas, are never printed, because the operator
alert forwards this unit's journal. Deployment installs this file outside the
API release, so it keeps running, and alerting, when a release is broken.
"""
import argparse
import base64
import hashlib
import http.client
import json
import os
import re
import socket
import ssl
import sys
import time
from pathlib import Path
from urllib.parse import urlsplit

# Cloudflare rejects the default Python client name with 403.
USER_AGENT = 'unison-healthcheck/1'
WS_GUID = '258EAFA5-E914-47DA-95CA-C5AB0DC85B11'
BODY_LIMIT = 4 * 1024 * 1024
HEAD_LIMIT = 16 * 1024
ENTRY = re.compile(r'<script type="module"[^>]*\ssrc="(/assets/[A-Za-z0-9_.-]+\.js)"')
REVISION = re.compile(r'^[0-9a-f]{40}$')


class Failed(Exception):
    """One check's failure, already worded for the operator."""


def describe(error: BaseException) -> str:
    return f'{type(error).__name__}: {error}'[:200]


def shown(value) -> str:
    """A server-supplied value, bounded so it cannot flood the alert."""
    return repr(value)[:40]


def connect(base: str, timeout: float) -> http.client.HTTPConnection:
    parts = urlsplit(base)
    if parts.scheme == 'https':
        return http.client.HTTPSConnection(parts.hostname, parts.port or 443, timeout=timeout,
                                           context=ssl.create_default_context())
    return http.client.HTTPConnection(parts.hostname, parts.port or 80, timeout=timeout)


def get(base: str, path: str, timeout: float):
    connection = connect(base, timeout)
    try:
        connection.request('GET', path, headers={'User-Agent': USER_AGENT, 'Accept': '*/*'})
        response = connection.getresponse()
        return response.status, response.headers, response.read(BODY_LIMIT)
    except (OSError, http.client.HTTPException) as error:
        raise Failed(f'{path}: {describe(error)}') from None
    finally:
        connection.close()


def get_json(base: str, path: str, timeout: float) -> dict:
    status, _, body = get(base, path, timeout)
    if status != 200:
        raise Failed(f'{path} answered HTTP {status}')
    try:
        data = json.loads(body)
    except ValueError:
        data = None
    if not isinstance(data, dict):
        raise Failed(f'{path} did not answer a JSON object')
    return data


class Probe:
    def __init__(self, args):
        self.local, self.public, self.timeout = args.local, args.public, args.timeout
        parts = urlsplit(self.public)
        self.origin = f'{parts.scheme}://{parts.netloc}'
        try:
            environment = dict(line.split('=', 1) for line in (args.api_release / 'runtime.env').read_text().splitlines()
                               if '=' in line)
            self.api_revision = environment['APP_REVISION'].strip()
            self.site_revision = json.loads((args.site_release / 'release.json').read_text())['revision']
        except (OSError, ValueError, KeyError, TypeError) as error:
            raise Failed(f'cannot read the installed release: {describe(error)}') from None
        if not (isinstance(self.site_revision, str) and REVISION.match(self.api_revision) and REVISION.match(self.site_revision)):
            raise Failed('the installed release does not name a full Git revision')

    def api(self):
        health = get_json(self.local, '/api/health', self.timeout)
        if health.get('status') != 'ok':
            raise Failed(f'/api/health reports {shown(health.get("status"))}')
        if health.get('engine_available') is not True:
            raise Failed('the mutation engine is not available')
        if health.get('revision') != self.api_revision[:12]:
            raise Failed(f'the service runs {shown(health.get("revision"))}, the installed API is {self.api_revision[:12]}')

    def stats(self):
        if not isinstance(get_json(self.local, '/api/stats', self.timeout).get('total'), int):
            raise Failed('/api/stats has no idea count')

    def public_api(self):
        health = get_json(self.public, '/api/health', self.timeout)
        if health.get('status') != 'ok' or health.get('revision') != self.api_revision[:12]:
            raise Failed(f'public /api/health reports {shown(health.get("status"))} on {shown(health.get("revision"))}, '
                         f'the installed API is {self.api_revision[:12]}')

    def release(self):
        served = get_json(self.public, '/release.json', self.timeout).get('revision')
        if served != self.site_revision:
            raise Failed(f'the site serves frontend {shown(served)}, the installed one is {self.site_revision[:12]}')
        if self.site_revision != self.api_revision:
            raise Failed(f'the installed frontend {self.site_revision[:12]} and API {self.api_revision[:12]} differ')

    def page(self):
        status, headers, body = get(self.public, '/', self.timeout)
        if status != 200 or not headers.get('Content-Type', '').startswith('text/html'):
            raise Failed(f'/ answered HTTP {status} with {shown(headers.get("Content-Type"))}')
        policy = headers.get('Content-Security-Policy', '')
        missing = [name for name, present in (
            ('Content-Security-Policy', "default-src 'self'" in policy and "frame-ancestors 'none'" in policy),
            ('Strict-Transport-Security', 'max-age=' in headers.get('Strict-Transport-Security', '')),
            ('X-Content-Type-Options', headers.get('X-Content-Type-Options', '').lower() == 'nosniff'),
        ) if not present]
        if missing:
            raise Failed('/ lacks ' + ', '.join(missing))
        text = body.decode('utf-8', 'replace')
        entry = ENTRY.search(text)
        if '<div id="root"' not in text or not entry:
            raise Failed('/ is not the application shell')
        status, headers, _ = get(self.public, entry.group(1), self.timeout)
        if status != 200 or 'javascript' not in headers.get('Content-Type', ''):
            raise Failed(f'the entry script answered HTTP {status} with {shown(headers.get("Content-Type"))}')

    def websocket(self):
        parts = urlsplit(self.public)
        secure = parts.scheme == 'https'
        key = base64.b64encode(os.urandom(16)).decode()
        request = (f'GET /ws HTTP/1.1\r\nHost: {parts.netloc}\r\nUser-Agent: {USER_AGENT}\r\nUpgrade: websocket\r\n'
                   f'Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n'
                   f'Origin: {self.origin}\r\n\r\n')
        try:
            with socket.create_connection((parts.hostname, parts.port or (443 if secure else 80)), timeout=self.timeout) as raw:
                stream = ssl.create_default_context().wrap_socket(raw, server_hostname=parts.hostname) if secure else raw
                with stream:
                    stream.sendall(request.encode('ascii'))
                    head = b''
                    while b'\r\n\r\n' not in head:
                        if len(head) > HEAD_LIMIT:
                            raise Failed('/ws sent an oversized handshake')
                        chunk = stream.recv(4096)
                        if not chunk:
                            raise Failed('/ws closed the connection during the handshake')
                        head += chunk
                    lines = head.split(b'\r\n\r\n', 1)[0].decode('latin-1').split('\r\n')
                    fields = lines[0].split(' ', 2)
                    code = fields[1] if len(fields) > 1 and re.fullmatch(r'\d{3}', fields[1]) else '?'
                    if code != '101':
                        raise Failed(f'/ws upgrade answered HTTP {code}')
                    headers = {name.strip().lower(): value.strip() for name, _, value in (line.partition(':') for line in lines[1:])}
                    accept = base64.b64encode(hashlib.sha1((key + WS_GUID).encode()).digest()).decode()
                    if headers.get('sec-websocket-accept') != accept or headers.get('upgrade', '').lower() != 'websocket':
                        raise Failed('/ws did not complete the WebSocket handshake')
                    # A masked close frame (status 1000), so the server sees an orderly goodbye.
                    mask, payload = os.urandom(4), (1000).to_bytes(2, 'big')
                    stream.sendall(bytes([0x88, 0x80 | len(payload)]) + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(payload)))
        except OSError as error:
            raise Failed(f'/ws: {describe(error)}') from None


CHECKS = (('api', Probe.api), ('stats', Probe.stats), ('public', Probe.public_api), ('release', Probe.release),
          ('page', Probe.page), ('websocket', Probe.websocket))


def run_round(args) -> tuple[dict[str, str], Probe | None]:
    # Read the installed release every round: a deployment may switch it between rounds.
    try:
        probe = Probe(args)
    except Failed as error:
        return {'install': str(error)}, None
    failures = {}
    for name, check in CHECKS:
        try:
            check(probe)
        except Failed as error:
            failures[name] = str(error)
    return failures, probe


def base_url(value: str) -> str:
    parts = urlsplit(value)
    if parts.scheme not in ('http', 'https') or not parts.hostname or parts.path not in ('', '/') or parts.query:
        raise argparse.ArgumentTypeError('use scheme://host[:port] without a path')
    return f'{parts.scheme}://{parts.netloc}'


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--local', type=base_url, default='http://127.0.0.1:8097', help='the API on loopback')
    parser.add_argument('--public', type=base_url, default='https://unison.micutu.com', help='the public site')
    parser.add_argument('--api-release', type=Path, default=Path('/opt/unison-backend/current'))
    parser.add_argument('--site-release', type=Path, default=Path('/var/www/unison.micutu.com/current'))
    parser.add_argument('--timeout', type=float, default=10, help='seconds per request')
    parser.add_argument('--attempts', type=int, default=3)
    parser.add_argument('--retry-delay', type=float, default=30, help='seconds between failed rounds')
    args = parser.parse_args(argv)
    if args.attempts < 1 or args.timeout <= 0 or args.retry_delay < 0:
        parser.error('use at least one attempt, a positive timeout and a non-negative delay')
    started = time.monotonic()
    for attempt in range(1, args.attempts + 1):
        if attempt > 1:
            time.sleep(args.retry_delay)
        failures, probe = run_round(args)
        if not failures:
            print(f'healthy: revision {probe.api_revision[:12]}, {len(CHECKS)} checks in {time.monotonic() - started:.1f}s'
                  + (f' (attempt {attempt})' if attempt > 1 else ''), flush=True)
            return 0
        for name, message in failures.items():
            print(f'attempt {attempt}: {name}: {message}', flush=True)
    print(f'unhealthy: {", ".join(failures)} failed {args.attempts} times', flush=True)
    return 1


if __name__ == '__main__':
    sys.exit(main())
