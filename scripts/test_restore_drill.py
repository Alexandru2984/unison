"""Restore drill checks: a local rclone crypt remote and this checkout's API in a throwaway release.

Needs rclone and the backend requirements (uvicorn); the engine-made branch also
needs RUN_ENGINE_TESTS=1 with a compiled engine, as in backend/test_engine.py.
"""
import importlib.util
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing, redirect_stdout
from datetime import datetime, timedelta, timezone
from io import StringIO
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'backend'))
try:
    import restore_drill
finally:
    sys.path.pop(0)
RCLONE = shutil.which('rclone')
ENGINE = os.getenv('RUN_ENGINE_TESTS') == '1'
REVISION = 'abcdef0123456789abcdef0123456789abcdef01'


@unittest.skipUnless(RCLONE and importlib.util.find_spec('uvicorn'), 'needs rclone and the backend requirements')
class RestoreDrillTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root)
        self.work, self.store, self.release = self.root / 'cache', self.root / 'store', self.root / 'release'
        for directory in (self.work, self.store, self.release / 'venv/bin'):
            directory.mkdir(mode=0o700, parents=True)
        password = subprocess.run([RCLONE, 'obscure', 'test passphrase only'], capture_output=True, text=True, check=True).stdout.strip()
        self.config = self.root / 'rclone.conf'
        self.config.write_text(f'[store]\ntype = local\n\n[vault]\ntype = crypt\nremote = store:{self.store}\n'
                               f'password = {password}\nfilename_encryption = standard\ndirectory_name_encryption = true\n')
        self.remote = 'vault:apps/test.example'
        # A release laid out as deploy.sh builds it, running this checkout's API.
        for module in (ROOT / 'backend').glob('*.py'):
            if not module.name.startswith('test_'):
                (self.release / module.name).symlink_to(module)
        (self.release / 'capabilities.json').symlink_to(ROOT / 'backend/capabilities.json')
        binary = Path(os.getenv('UNISON_BIN', ROOT / 'ucm-bin/ucm-bin'))
        if ENGINE:
            (self.release / 'evolution.uc').symlink_to(Path(os.getenv('UNISON_PROGRAM', ROOT / 'unison/evolution.uc')).resolve())
        (self.release / 'runtime.env').write_text(f'APP_REVISION={REVISION}\nUNISON_BIN={binary}\n')
        launcher = self.release / 'venv/bin/uvicorn'
        launcher.write_text(f'#!/bin/sh\nexec "{sys.executable}" -m uvicorn "$@"\n')
        launcher.chmod(0o755)

    def archive(self, database: Path) -> str:
        """Upload a snapshot with the production code path."""
        daily = self.root / 'daily'
        daily.mkdir(exist_ok=True)
        shutil.copy(database, daily / database.name)
        with redirect_stdout(StringIO()) as output:
            import offsite
            offsite.main(['upload', '--source', str(daily), '--work', str(self.work), '--remote', self.remote,
                          '--config', str(self.config), '--rclone', RCLONE])
        return json.loads(output.getvalue())['archive']

    def board(self) -> Path:
        """A legacy-shaped board: the API migrates it, as it would an old backup."""
        stamp = f'{datetime.now(timezone.utc) - timedelta(minutes=1):%Y%m%dT%H%M%SZ}'
        path = self.root / f'evolution-{stamp}.db'
        with closing(sqlite3.connect(path)) as database:
            database.execute('CREATE TABLE ideas (id INTEGER PRIMARY KEY AUTOINCREMENT, parent_id INTEGER, '
                             'content TEXT NOT NULL, mutation TEXT NOT NULL, created_at TEXT, '
                             'hidden INTEGER NOT NULL DEFAULT 0)')
            created = '2026-11-01T10:00:00.000+00:00'
            rows = [(None, 'A garden that remembers every visitor', 'base', created, 0),
                    (1, 'A garden that remembers every visitor and their stories', 'expand', created, 0),
                    (None, 'Hidden by moderation', 'base', created, 1),
                    (None, 'Streets that plant trees by themselves', 'base', created, 0)]
            database.executemany('INSERT INTO ideas (parent_id, content, mutation, created_at, hidden) VALUES (?, ?, ?, ?, ?)', rows)
            database.commit()
        return path

    def drill(self, command: str, *extra: str) -> dict:
        args = [command, '--work', str(self.work)]
        args += (['--remote', self.remote, '--config', str(self.config), '--rclone', RCLONE] if command == 'fetch'
                 else ['--release', str(self.release)] + ([] if ENGINE else ['--skip-engine']))
        with redirect_stdout(StringIO()) as output:
            restore_drill.main([*args, *extra])
        return json.loads(output.getvalue())

    def test_newest_copy_boots_serves_its_rows_and_accepts_writes(self):
        board = self.board()
        name = self.archive(board)
        fetched = self.drill('fetch')
        self.assertEqual((fetched['status'], fetched['archive']), ('fetched', name))
        self.assertEqual((self.work / 'restored.db').read_bytes(), board.read_bytes())
        self.assertEqual(os.stat(self.work / 'restored.db').st_mode & 0o777, 0o600)
        result = self.drill('boot')
        self.assertEqual(result['status'], 'ok')
        self.assertEqual((result['ideas'], result['visible'], result['revision']), (4, 3, REVISION[:12]))
        self.assertEqual(result['checks'], ['health', 'stats', 'list', 'share', 'sitemap', 'seed'] + (['branch'] if ENGINE else []))
        # Nothing restored is left behind, and the drill's writes never reached the source.
        self.assertEqual(sorted(p.name for p in self.work.iterdir()), [])
        with closing(sqlite3.connect(board)) as database:
            self.assertEqual(database.execute('SELECT COUNT(*) FROM ideas').fetchone()[0], 4)

    def test_boot_refuses_a_missing_or_altered_copy(self):
        with self.assertRaisesRegex(SystemExit, 'No restored database to boot'):
            self.drill('boot')
        self.archive(self.board())
        self.drill('fetch')
        with open(self.work / 'restored.db', 'ab') as handle:
            handle.write(b'\0')
        with self.assertRaisesRegex(SystemExit, 'changed after it was fetched'):
            self.drill('boot')
        self.assertEqual(list(self.work.iterdir()), [])

    def test_a_release_that_cannot_serve_the_copy_fails(self):
        self.archive(self.board())
        self.drill('fetch')
        (self.release / 'runtime.env').write_text(f'APP_REVISION={REVISION}\nUNISON_BIN=/nonexistent\n')
        (self.release / 'main.py').unlink()
        (self.release / 'main.py').write_text('raise SystemExit(3)\n')
        with self.assertRaisesRegex(SystemExit, 'The API exited with status'):
            self.drill('boot')
        self.assertEqual(list(self.work.iterdir()), [])

    def test_fetch_needs_a_complete_archive(self):
        with self.assertRaisesRegex(SystemExit, 'directory not found'):
            self.drill('fetch')
        self.assertEqual(list(self.work.iterdir()), [])


class UnitTests(unittest.TestCase):
    def read(self, name: str) -> str:
        return (ROOT / 'infra/systemd' / name).read_text()

    def test_fetch_and_boot_share_a_dynamic_user_but_only_fetch_has_network(self):
        fetch, boot = self.read('unison-restore-drill.service'), self.read('unison-restore-drill-api.service')
        for unit in (fetch, boot):
            for setting in ('DynamicUser=yes', 'User=unison-drill\n', 'CacheDirectory=unison-restore-drill\n',
                            'InaccessiblePaths=/var/lib/unison-backend -/etc/unison-backend -/var/backups/unison-backend -/var/lib/unison-backups\n',
                            'NoNewPrivileges=yes', 'ProtectSystem=strict', 'ProtectHome=yes', 'CapabilityBoundingSet=\n'):
                self.assertIn(setting, unit)
            self.assertNotRegex(unit, r'(?m)^(SupplementaryGroups|Condition\w+)=')
        self.assertIn('LoadCredential=rclone.conf:/etc/unison-backend/offsite-rclone.conf', fetch)
        self.assertIn('OnSuccess=unison-restore-drill-api.service', fetch)
        self.assertIn('restore_drill.py fetch --remote gdrive-vps-crypt:apps/unison.micutu.com', fetch)
        self.assertNotIn('LoadCredential', boot)
        self.assertIn('PrivateNetwork=yes', boot)
        self.assertIn('restore_drill.py boot', boot)
        self.assertNotIn('--skip-engine', boot)
        self.assertIn('Persistent=true', self.read('unison-restore-drill.timer'))
        deploy = (ROOT / 'deploy.sh').read_text()
        self.assertIn('enable --now unison-offsite-check.timer unison-restore-drill.timer', deploy)


if __name__ == '__main__':
    unittest.main()
