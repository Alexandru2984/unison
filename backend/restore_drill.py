#!/usr/bin/env python3
"""Weekly restore drill: the newest off-host copy must come back as a working site.

`fetch` runs with network access and the rclone credential. It downloads the
newest complete archive, checks it against its manifest, restores it, runs the
integrity check and leaves the database in the drill's private cache.

`boot` runs next, without any network. It starts this API release on a copy of
that database on loopback, configured as in production, and requires:
  - health ok on the installed revision;
  - statistics, the idea list and the newest share page that match the restored rows;
  - a new seed and an engine-made branch stored in the copy (never anywhere else).

It then stops the API and deletes every restored file. The output holds counts
and names only, because the operator alert forwards this unit's journal.
"""
import argparse
import json
import os
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

RELEASE = Path(__file__).resolve().parent
sys.path.insert(0, str(RELEASE))  # python3 -I leaves the script's directory out of sys.path
import offsite  # noqa: E402

RESTORED, SUMMARY = 'restored.db', 'restored.json'
START_TIMEOUT = 60
LIST_LIMIT = 500
# urllib would otherwise honour proxy variables; the drill only talks to its own loopback API.
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def write_private(path: Path, data: bytes) -> None:
    partial = path.with_name(f'.{path.name}.partial')
    partial.unlink(missing_ok=True)
    with offsite.create_private(partial) as handle:
        handle.write(data)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(partial, path)


def discard(work: Path) -> None:
    for name in (RESTORED, SUMMARY, f'.{SUMMARY}.partial'):
        (work / name).unlink(missing_ok=True)
    offsite.clear_scratch(work)


def fetch(args) -> dict:
    now = datetime.now(timezone.utc)
    discard(args.work)
    with tempfile.TemporaryDirectory(prefix='offsite-', dir=args.work) as directory:
        scratch = Path(directory)
        rclone = offsite.Rclone(args.rclone, args.config, scratch)
        present = rclone.archives(args.remote)
        complete = sorted(name for name in present if offsite.ARCHIVE.match(name) and f'{name}.sha256' in present)
        if not complete:
            raise SystemExit(f'No complete archive in {args.remote}; check unison-offsite.service')
        name = complete[-1]
        restored, digests = offsite.verify_remote(rclone, args.remote, name, scratch)
        os.replace(restored, args.work / RESTORED)
    stamp = offsite.ARCHIVE.match(name).group(1)
    summary = {'archive': name, 'sha256': digests[name.removesuffix('.gz')], 'fetched_at': now.isoformat(timespec='seconds'),
               'archive_age_hours': round((now - offsite.parse_stamp(stamp)).total_seconds() / 3600, 1)}
    write_private(args.work / SUMMARY, json.dumps(summary).encode())
    return {'status': 'fetched', **summary}


def expectations(path: Path) -> dict:
    """What the API must report, read from the restored file before the API migrates its copy."""
    uri = path.resolve(strict=True).as_uri() + '?mode=ro&immutable=1'
    try:
        with closing(sqlite3.connect(uri, uri=True)) as database:
            columns = {row[1] for row in database.execute('PRAGMA table_info(ideas)')}
            visible = 'hidden = 0' if 'hidden' in columns else '1'
            ids = [row[0] for row in database.execute(f'SELECT id FROM ideas WHERE {visible} ORDER BY id')]
            seeds = database.execute(f'SELECT COUNT(*) FROM ideas WHERE {visible} AND parent_id IS NULL').fetchone()[0]
            total = database.execute('SELECT COUNT(*) FROM ideas').fetchone()[0]
    except sqlite3.DatabaseError as error:
        raise SystemExit(f'The restored database cannot be read: {error}') from None
    return {'ideas': total, 'visible': ids, 'seeds': seeds}


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(('127.0.0.1', 0))
        return probe.getsockname()[1]


class Api:
    """The release's API as a child process, on loopback, with production settings."""

    def __init__(self, release: Path, database: Path, home: Path):
        try:
            settings = dict(line.split('=', 1) for line in (release / 'runtime.env').read_text().splitlines() if '=' in line)
            self.revision, unison_bin = settings['APP_REVISION'].strip(), settings['UNISON_BIN'].strip()
        except (OSError, KeyError) as error:
            raise SystemExit(f'Cannot read the release settings in {release}: {error}') from None
        port = free_port()
        self.origin = f'http://127.0.0.1:{port}'
        environment = {'PATH': '/usr/bin:/bin', 'HOME': str(home), 'LANG': 'C.UTF-8', 'PYTHONDONTWRITEBYTECODE': '1',
                       'PYTHON_DOTENV_DISABLED': '1', 'DB_PATH': str(database), 'PUBLIC_ORIGIN': self.origin,
                       'ALLOWED_HOSTS': '127.0.0.1', 'ENABLE_API_DOCS': 'false', 'APP_REVISION': self.revision,
                       'UNISON_BIN': unison_bin, 'UNISON_PROGRAM': str(release / 'evolution.uc'),
                       'MAX_IDEAS': '10000', 'MAX_RESULTS': '500', 'MUTATION_TIMEOUT_SECONDS': '5'}
        # The API's own messages go to this unit's journal, as the service's go to its own.
        self.process = subprocess.Popen(
            [str(release / 'venv/bin/uvicorn'), 'main:app', '--app-dir', str(release), '--host', '127.0.0.1',
             '--port', str(port), '--workers', '1', '--ws', 'websockets', '--no-access-log'],
            cwd=home, env=environment, stdin=subprocess.DEVNULL, start_new_session=True)

    def call(self, method: str, path: str, body=None):
        headers = {'Accept': 'application/json'}
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            headers.update({'Content-Type': 'application/json', 'Origin': self.origin})
        request = urllib.request.Request(self.origin + path, data=data, method=method, headers=headers)
        try:
            with OPENER.open(request, timeout=30) as response:
                return response.status, response.headers, response.read(8 * 1024 * 1024)
        except urllib.error.HTTPError as error:
            with error:
                return error.code, error.headers, b''

    def json(self, path: str):
        status, _, body = self.call('GET', path)
        require(status == 200, f'GET {path} answered HTTP {status}')
        return decode(body, f'GET {path}')

    def wait(self) -> None:
        deadline = time.monotonic() + START_TIMEOUT
        while time.monotonic() < deadline:
            if self.process.poll() is not None:
                raise SystemExit(f'The API exited with status {self.process.returncode} while starting; see its messages above')
            try:
                if self.call('GET', '/api/health')[0] == 200:
                    return
            except OSError:
                pass
            time.sleep(0.25)
        raise SystemExit(f'The API did not answer within {START_TIMEOUT} s')

    def stop(self) -> None:
        if self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(15)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait()


def require(condition: bool, message: str) -> None:
    if not condition:
        raise SystemExit(f'Restored site check failed: {message}')


def decode(body: bytes, what: str):
    try:
        return json.loads(body)
    except ValueError:
        raise SystemExit(f'Restored site check failed: {what} did not answer JSON') from None


def exercise(api: Api, expected: dict, engine: bool) -> list[str]:
    visible = expected['visible']
    health = api.json('/api/health')
    require(health.get('status') == 'ok' and health.get('revision') == api.revision[:12],
            f'health reports {health.get("status")!r} on {health.get("revision")!r}, the release is {api.revision[:12]}')
    require(not engine or health.get('engine_available') is True, 'the mutation engine is not available')
    stats = api.json('/api/stats')
    require(stats.get('total') == len(visible), f'/api/stats counts {stats.get("total")} visible ideas, the copy holds {len(visible)}')
    require(stats.get('seeds') == expected['seeds'], f'/api/stats counts {stats.get("seeds")} seeds, the copy holds {expected["seeds"]}')
    require(stats.get('latest_id') == (visible[-1] if visible else None), 'the newest visible idea differs')
    rows = api.json(f'/api/idea?limit={LIST_LIMIT}')
    require(isinstance(rows, list) and all(isinstance(row, dict) and isinstance(row.get('id'), int) for row in rows),
            'the idea list is malformed')
    listed = sorted(row['id'] for row in rows)
    if len(visible) <= LIST_LIMIT:
        require(listed == visible, 'the idea list differs from the restored rows')
    else:
        require(len(listed) == LIST_LIMIT and set(listed) <= set(visible), 'the idea list differs from the restored rows')
    checks = ['health', 'stats', 'list']
    if visible:
        status, headers, _ = api.call('GET', f'/i/{visible[-1]}')
        require(status == 200 and headers.get('Content-Type', '').startswith('text/html'), f'the newest share page answered HTTP {status}')
        checks.append('share')
    status, _, _ = api.call('GET', '/sitemap.xml')
    require(status == 200, f'/sitemap.xml answered HTTP {status}')
    # Writes reach only this private copy, which is deleted afterwards.
    stamp = f'{datetime.now(timezone.utc):%Y%m%dT%H%M%SZ}'
    status, _, body = api.call('POST', '/api/idea', {'content': f'Restore drill {stamp}: the garden grows back.'})
    require(status == 201, f'planting a seed answered HTTP {status}')
    seed = decode(body, 'POST /api/idea')
    require(isinstance(seed, dict) and isinstance(seed.get('id'), int), 'the new seed has no id')
    added = 1
    checks += ['sitemap', 'seed']
    if engine:
        status, _, body = api.call('POST', '/api/idea', {'parent_id': seed.get('id'), 'mutation': 'expand'})
        require(status == 201 and decode(body, 'POST /api/idea').get('parent_id') == seed.get('id'),
                f'an engine branch answered HTTP {status}')
        added += 1
        checks.append('branch')
    require(api.json('/api/stats').get('total') == len(visible) + added, 'the new ideas are not counted')
    return checks


def boot(args) -> dict:
    database = args.work / RESTORED
    started = time.monotonic()
    try:
        try:
            summary = json.loads((args.work / SUMMARY).read_text())
        except (OSError, ValueError):
            raise SystemExit('No restored database to boot; unison-restore-drill.service fetches it first') from None
        if offsite.read_snapshot_digest(database) != summary.get('sha256'):
            raise SystemExit('The restored database changed after it was fetched')
        expected = expectations(database)
        with tempfile.TemporaryDirectory(prefix='offsite-', dir=args.work) as directory:
            scratch = Path(directory)
            copy = scratch / 'evolution.db'
            with open(database, 'rb') as source, offsite.create_private(copy) as target:
                shutil.copyfileobj(source, target)
            api = Api(args.release, copy, scratch)
            try:
                api.wait()
                checks = exercise(api, expected, not args.skip_engine)
            finally:
                api.stop()
    finally:
        discard(args.work)
    return {'status': 'ok', 'archive': summary['archive'], 'archive_age_hours': summary['archive_age_hours'],
            'ideas': expected['ideas'], 'visible': len(expected['visible']), 'revision': api.revision[:12],
            'checks': checks, 'seconds': round(time.monotonic() - started, 1)}


def main(argv=None) -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest='command', required=True)
    credentials = os.environ.get('CREDENTIALS_DIRECTORY')
    for command in ('fetch', 'boot'):
        sub = commands.add_parser(command)
        sub.add_argument('--work', type=Path, required='CACHE_DIRECTORY' not in os.environ,
                         default=os.environ.get('CACHE_DIRECTORY'), help="the drill's private cache directory")
        if command == 'fetch':
            sub.add_argument('--remote', type=offsite.remote_folder, required=True)
            sub.add_argument('--config', type=Path, required=credentials is None,
                             default=Path(credentials, 'rclone.conf') if credentials else None)
            sub.add_argument('--rclone', default='/usr/bin/rclone')
        else:
            sub.add_argument('--release', type=Path, default=RELEASE, help='API release to start (default: this one)')
            sub.add_argument('--skip-engine', action='store_true', help='for tests without a compiled engine')
    args = parser.parse_args(argv)
    args.work = Path(args.work)
    print(json.dumps({'fetch': fetch, 'boot': boot}[args.command](args)), flush=True)


if __name__ == '__main__':
    main()
