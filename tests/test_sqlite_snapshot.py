from __future__ import unicode_literals

import hashlib
import inspect
import os
import shutil
import sqlite3
import tempfile
import threading
import unittest
import zipfile
from unittest import mock

from tests.test_backup_bridge import install_kodi_stubs

install_kodi_stubs()

import xbmcvfs  # noqa: E402
from resources.lib import backup as backup_module  # noqa: E402
from resources.lib import sqlite_snapshot as snap  # noqa: E402
from resources.lib import vfs as vfs_module  # noqa: E402
from resources.lib.archive import (  # noqa: E402
    ArchiveValidationError,
    MANIFEST_NAME,
    build_manifest,
    verify_zip_archive,
)
from resources.lib.backup import XbmcBackup  # noqa: E402
from resources.lib.planning import FilePlanner, normalize_path  # noqa: E402
from resources.lib.sqlite_snapshot import (  # noqa: E402
    SqliteSnapshotError,
    SqliteStager,
    is_sqlite_file,
    snapshot_database,
)


def sha(path):
    with open(path, 'rb') as handle:
        return hashlib.sha256(handle.read()).hexdigest()


def make_db(path, wal=False, rows=50, keep_open=False):
    connection = sqlite3.connect(path)
    if wal:
        connection.execute('PRAGMA journal_mode=WAL')
        connection.execute('PRAGMA wal_autocheckpoint=0')
    connection.execute('CREATE TABLE t (id INTEGER PRIMARY KEY, v TEXT)')
    connection.executemany(
        'INSERT INTO t (v) VALUES (?)', [('row%d' % i,) for i in range(rows)])
    connection.commit()
    if keep_open:
        return connection
    connection.close()
    return None


def count_rows(path):
    connection = sqlite3.connect(path)
    try:
        return connection.execute('SELECT COUNT(*) FROM t').fetchone()[0]
    finally:
        connection.close()


class LocalVfs:
    """Minimal os-backed VFS for the real FilePlanner."""

    def listdir(self, path):
        entries = os.listdir(path)
        return ([n for n in entries if os.path.isdir(os.path.join(path, n))],
                [n for n in entries if os.path.isfile(os.path.join(path, n))])

    def exists(self, path):
        return os.path.exists(path)

    def fileSize(self, path):
        return os.path.getsize(path) / 1024.0


class LocalXbmcFile:
    def __init__(self, path, _mode='r'):
        self.handle = open(path, 'rb')

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        self.handle.close()

    def readBytes(self, size=0):
        return self.handle.read(size)


def plan_group(root, name='addon_data'):
    planner = FilePlanner(LocalVfs())
    planner.addDir({'type': 'include', 'path': root, 'recurse': True})
    planner.walk()
    summary = planner.summary()
    files = planner.getFiles()
    return {'name': name, 'source': root, 'plan_root': root,
            'dest': '/backup/', 'files': files, 'summary': summary}


def local_hash(path):
    with open(path, 'rb') as handle:
        data = handle.read()
    return hashlib.sha256(data).hexdigest(), len(data)


def write_zip(directory, groups):
    """Build a Backup Pro ZIP exactly as the pipeline does: manifest first,
    then every file's bytes read from its read source."""
    manifest = build_manifest(groups, local_hash)
    path = os.path.join(directory, 'backup.zip')
    with mock.patch.object(
                vfs_module.xbmcvfs, 'File', LocalXbmcFile, create=True), \
            mock.patch.object(
                vfs_module.xbmcvfs, 'translatePath', lambda value: value,
                create=True):
        zip_vfs = vfs_module.ZipFileSystem(path, 'w')
        zip_vfs.zip.writestr('Root/' + MANIFEST_NAME, __import__(
            'json').dumps(manifest))
        for group in groups:
            for item in group['files']:
                if item['is_dir']:
                    continue
                relative = item['file'][len(group['plan_root']) + 1:]
                assert zip_vfs.put(
                    item.get('read_path', item['file']),
                    'Root/%s/%s' % (group['name'], relative))
        zip_vfs.cleanup()
    return path, manifest


class DetectionTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir, True)

    def test_detects_by_header_not_extension(self):
        make_db(os.path.join(self.dir, 'noext'))
        make_db(os.path.join(self.dir, 'x.bin'))
        with open(os.path.join(self.dir, 'fake.db'), 'wb') as handle:
            handle.write(b'not sqlite' * 100)
        with open(os.path.join(self.dir, 'tiny.db'), 'wb') as handle:
            handle.write(snap.SQLITE_MAGIC)
        self.assertTrue(is_sqlite_file(os.path.join(self.dir, 'noext')))
        self.assertTrue(is_sqlite_file(os.path.join(self.dir, 'x.bin')))
        self.assertFalse(is_sqlite_file(os.path.join(self.dir, 'fake.db')))
        self.assertFalse(is_sqlite_file(os.path.join(self.dir, 'tiny.db')))
        self.assertFalse(is_sqlite_file(os.path.join(self.dir, 'missing')))


class SnapshotTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.src = os.path.join(self.dir, 'live.db')
        self.dst = os.path.join(self.dir, 'staged.db')

    def test_wal_committed_data_is_captured_and_self_contained(self):
        writer = make_db(self.src, wal=True, keep_open=True)
        self.addCleanup(writer.close)
        # The data is committed but lives only in the -wal sidecar.
        self.assertTrue(os.path.getsize(self.src + '-wal') > 0)
        lone = os.path.join(self.dir, 'lone.db')
        shutil.copyfile(self.src, lone)
        # A plain copy of the live main file is stale: the committed table
        # exists only in the WAL, so this copy has no data at all.
        with self.assertRaises(sqlite3.OperationalError):
            count_rows(lone)

        size = snapshot_database(self.src, self.dst)

        self.assertEqual(os.path.getsize(self.dst), size)
        for suffix in ('-wal', '-shm', '-journal'):
            self.assertFalse(os.path.exists(self.dst + suffix))
        isolated = os.path.join(self.dir, 'isolated')
        os.makedirs(isolated)
        shutil.copyfile(self.dst, os.path.join(isolated, 'only.db'))
        self.assertEqual(50, count_rows(os.path.join(isolated, 'only.db')))

    def test_idle_wal_database_without_sidecars_snapshots_fine(self):
        # The normal idle state: every connection closed, no -wal/-shm.
        # mode=ro cannot open this, so the source opener must fall back.
        writer = make_db(self.src, wal=True, keep_open=True)
        writer.execute('PRAGMA wal_checkpoint(TRUNCATE)')
        writer.close()
        for suffix in ('-wal', '-shm'):
            if os.path.exists(self.src + suffix):
                os.remove(self.src + suffix)
        before = sha(self.src)
        snapshot_database(self.src, self.dst, attempts=1)
        for suffix in ('-wal', '-shm', '-journal'):
            self.assertFalse(os.path.exists(self.dst + suffix))
        self.assertEqual(before, sha(self.src))  # live main file untouched
        self.assertEqual(50, count_rows(self.dst))

    def test_rollback_journal_database(self):
        make_db(self.src, wal=False)
        snapshot_database(self.src, self.dst)
        self.assertEqual(50, count_rows(self.dst))
        connection = sqlite3.connect(self.dst)
        self.addCleanup(connection.close)
        self.assertEqual(
            [('ok',)], connection.execute('PRAGMA integrity_check').fetchall())

    def test_snapshot_is_immutable_when_live_db_changes_afterwards(self):
        writer = make_db(self.src, wal=True, keep_open=True)
        self.addCleanup(writer.close)
        snapshot_database(self.src, self.dst)
        before = sha(self.dst)
        writer.executemany(
            'INSERT INTO t (v) VALUES (?)', [('x' * 500,)] * 500)
        writer.commit()
        writer.execute('PRAGMA wal_checkpoint(TRUNCATE)')
        self.assertEqual(before, sha(self.dst))
        self.assertEqual(50, count_rows(self.dst))

    def test_same_size_content_change_does_not_affect_snapshot(self):
        make_db(self.src)
        snapshot_database(self.src, self.dst)
        before = sha(self.dst)
        size = os.path.getsize(self.src)
        connection = sqlite3.connect(self.src)
        connection.execute("UPDATE t SET v = 'ROW' || id")
        connection.commit()
        connection.close()
        self.assertEqual(size, os.path.getsize(self.src))
        self.assertEqual(before, sha(self.dst))

    def test_concurrent_writer_still_yields_consistent_snapshot(self):
        writer = make_db(self.src, wal=True, rows=200, keep_open=True)
        writer.close()
        stop = threading.Event()
        errors = []

        def churn():
            connection = sqlite3.connect(self.src, timeout=5)
            try:
                while not stop.is_set():
                    connection.execute(
                        'INSERT INTO t (v) VALUES (?)', ('y' * 200,))
                    connection.commit()
            except Exception as error:  # pragma: no cover
                errors.append(error)
            finally:
                connection.close()

        thread = threading.Thread(target=churn)
        thread.start()
        try:
            for index in range(5):
                staged = os.path.join(self.dir, 's%d.db' % index)
                snapshot_database(self.src, staged)
                connection = sqlite3.connect(staged)
                rows, top = connection.execute(
                    'SELECT COUNT(*), MAX(id) FROM t').fetchone()
                ok = connection.execute('PRAGMA integrity_check').fetchall()
                connection.close()
                self.assertEqual([('ok',)], ok)
                self.assertEqual(rows, top)  # no torn/missing rows
        finally:
            stop.set()
            thread.join()
        self.assertEqual([], errors)

    def test_locked_database_fails_closed_after_bounded_retries(self):
        make_db(self.src, wal=False)
        locker = sqlite3.connect(self.src, isolation_level=None)
        self.addCleanup(locker.close)
        locker.execute('BEGIN EXCLUSIVE')
        sleeps = []
        logs = []
        with self.assertRaises(SqliteSnapshotError):
            snapshot_database(
                self.src, self.dst, busy_timeout=0.2, attempts=3,
                retry_delay=0.5, sleep=sleeps.append, log=logs.append)
        self.assertEqual([0.5, 0.5], sleeps)  # bounded: attempts - 1 sleeps
        self.assertEqual(3, len(logs))
        for suffix in ('', '-wal', '-shm', '-journal'):
            self.assertFalse(os.path.exists(self.dst + suffix))

    def test_long_healthy_copy_is_not_mistaken_for_a_busy_timeout(self):
        make_db(self.src, rows=200)
        ticks = iter(range(0, 10 ** 6, 1000))  # each clock() read = +1000 s
        waits = []
        size = snapshot_database(
            self.src, self.dst, busy_timeout=10, clock=lambda: next(ticks),
            sleep=lambda _s: None, on_wait=waits.append)
        self.assertEqual(os.path.getsize(self.dst), size)
        self.assertEqual([], waits)  # succeeded first try, nothing waited

    def test_locked_database_waits_one_busy_timeout_per_attempt(self):
        import time
        make_db(self.src, wal=False)
        locker = sqlite3.connect(self.src, isolation_level=None)
        self.addCleanup(locker.close)
        locker.execute('BEGIN EXCLUSIVE')
        started = time.monotonic()
        with self.assertRaises(SqliteSnapshotError):
            snapshot_database(
                self.src, self.dst, busy_timeout=0.4, attempts=2,
                retry_delay=0, sleep=lambda _s: None)
        # Two attempts x one 0.4 s wait each (not two waits per attempt).
        self.assertLess(time.monotonic() - started, 1.2)

    def test_retry_succeeds_when_lock_clears(self):
        make_db(self.src, wal=False)
        real = snap._snapshot_once
        calls = []

        def flaky(*args):
            calls.append(1)
            if len(calls) < 3:
                raise SqliteSnapshotError('database stayed busy or locked')
            return real(*args)

        with mock.patch.object(snap, '_snapshot_once', flaky):
            snapshot_database(
                self.src, self.dst, attempts=3, retry_delay=0,
                sleep=lambda _s: None)
        self.assertEqual(3, len(calls))
        self.assertEqual(50, count_rows(self.dst))

    def test_retry_exhaustion_raises_after_exact_attempts(self):
        calls = []

        def broken(*_args):
            calls.append(1)
            raise SqliteSnapshotError('database stayed busy or locked')

        with mock.patch.object(snap, '_snapshot_once', broken):
            with self.assertRaises(SqliteSnapshotError):
                snapshot_database(
                    self.src, self.dst, attempts=4, retry_delay=0,
                    sleep=lambda _s: None)
        self.assertEqual(4, len(calls))

    def test_cancellation_stops_without_retry(self):
        make_db(self.src)
        with self.assertRaises(SqliteSnapshotError):
            snapshot_database(
                self.src, self.dst, check_cancel=lambda: True,
                sleep=lambda _s: None)
        self.assertFalse(os.path.exists(self.dst))

    def test_sqlite3_unavailable_fails_closed(self):
        make_db(self.src)
        with mock.patch.object(
                snap, '_load_sqlite3',
                side_effect=SqliteSnapshotError('no sqlite3')):
            with self.assertRaises(SqliteSnapshotError):
                snapshot_database(self.src, self.dst)
        self.assertFalse(os.path.exists(self.dst))

    def test_corrupt_sqlite_header_fails_closed(self):
        with open(self.src, 'wb') as handle:
            handle.write(snap.SQLITE_MAGIC + os.urandom(2048))
        with self.assertRaises(SqliteSnapshotError):
            snapshot_database(
                self.src, self.dst, attempts=1, sleep=lambda _s: None)
        self.assertFalse(os.path.exists(self.dst))


class StagerTests(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.root, True)
        self.live = os.path.join(self.root, 'userdata')
        self.data = os.path.join(self.root, 'data')
        os.makedirs(os.path.join(self.live, 'Example'))
        os.makedirs(self.data)
        self.db = os.path.join(self.live, 'Example', 'Items.db')
        self.text = os.path.join(self.live, 'Example', 'settings.xml')
        with open(self.text, 'w') as handle:
            handle.write('<settings/>' * 100)
        self.logs = []

    def stager(self, **kwargs):
        return SqliteStager(self.data, log=self.logs.append, **kwargs)

    def test_stages_sqlite_leaves_ordinary_files_untouched(self):
        writer = make_db(self.db, wal=True, keep_open=True)
        self.addCleanup(writer.close)
        group = plan_group(self.live)
        by_name = {os.path.basename(i['file']): i for i in group['files']}
        text_before = dict(by_name['settings.xml'])
        stager = self.stager()
        count, _delta = stager.stage([group])
        self.assertEqual(1, count)
        self.assertEqual(text_before, by_name['settings.xml'])
        self.assertNotIn('read_path', by_name['settings.xml'])
        item = by_name['Items.db']
        self.assertEqual(self.db, item['file'])
        self.assertTrue(item['read_path'].startswith(stager.stage_root))
        self.assertEqual(
            os.path.getsize(item['read_path']) / 1024.0, item['size'])
        joined = '\n'.join(self.logs)
        self.assertIn('SQLite database detected: addon_data/Example/Items.db',
                      joined)
        self.assertIn('snapshot starting', joined)
        self.assertIn('snapshot complete', joined)
        self.assertNotIn(self.root, joined)  # logical paths only
        stager.cleanup()

    def test_sidecars_stay_excluded_and_are_never_archived(self):
        writer = make_db(self.db, wal=True, keep_open=True)
        self.addCleanup(writer.close)
        self.assertTrue(os.path.exists(self.db + '-wal'))
        group = plan_group(self.live)
        names = [os.path.basename(i['file']) for i in group['files']]
        self.assertNotIn('Items.db-wal', names)
        self.assertNotIn('Items.db-shm', names)
        self.assertEqual(2, len(group['summary']['exclusions']))
        stager = self.stager()
        stager.stage([group])
        with tempfile.TemporaryDirectory() as out:
            path, _manifest = write_zip(out, [group])
            with zipfile.ZipFile(path) as archive:
                members = archive.namelist()
        self.assertFalse([m for m in members if m.endswith(('-wal', '-shm'))])
        self.assertIn('Root/addon_data/Example/Items.db', members)
        stager.cleanup()

    def test_failure_raises_with_logical_path_and_cleanup_removes_stage(self):
        make_db(self.db)
        locker = sqlite3.connect(self.db, isolation_level=None)
        self.addCleanup(locker.close)
        locker.execute('BEGIN EXCLUSIVE')
        group = plan_group(self.live)
        stager = self.stager(
            busy_timeout=0.1, attempts=1, sleep=lambda _s: None)
        with self.assertRaises(SqliteSnapshotError) as caught:
            stager.stage([group])
        self.assertIn('addon_data/Example/Items.db', str(caught.exception))
        self.assertTrue(os.path.isdir(stager.stage_root))
        stage_root = stager.stage_root
        stager.cleanup()
        self.assertFalse(os.path.exists(stage_root))
        self.assertEqual([], os.listdir(self.data))

    def test_cleanup_after_success_leaves_nothing_behind(self):
        make_db(self.db)
        stager = self.stager()
        stager.stage([plan_group(self.live)])
        self.assertEqual(1, len(os.listdir(self.data)))
        stager.cleanup()
        self.assertEqual([], os.listdir(self.data))
        stager.cleanup()  # idempotent

    def test_nothing_created_when_no_sqlite_present(self):
        stager = self.stager()
        self.assertEqual((0, 0.0), stager.stage([plan_group(self.live)]))
        self.assertIsNone(stager.stage_root)
        self.assertEqual([], os.listdir(self.data))

    def test_insufficient_free_space_fails_closed(self):
        make_db(self.db)
        stager = self.stager(free_space=lambda _p: 0)
        with self.assertRaises(SqliteSnapshotError):
            stager.stage([plan_group(self.live)])
        self.assertEqual([], os.listdir(self.data))

    def test_copy_time_never_counts_against_the_wait_budget(self):
        other = os.path.join(self.live, 'Other.db')
        make_db(self.db)
        make_db(other)
        ticks = iter(range(0, 100000, 1000))  # every clock() read jumps 1000 s
        stager = self.stager(
            total_wait_budget=10, clock=lambda: next(ticks))
        count, _delta = stager.stage([plan_group(self.live)])
        self.assertEqual(2, count)  # slow healthy copies are never fatal
        self.assertEqual(0.0, stager.waited)
        stager.cleanup()

    def test_waiting_on_busy_databases_is_bounded_across_the_stage(self):
        make_db(self.db)
        make_db(os.path.join(self.live, 'Other.db'))
        real = snap._snapshot_once
        calls = []

        def slow_then_ok(*args):
            calls.append(1)
            if len(calls) % 2 == 1:
                raise SqliteSnapshotError('database stayed busy or locked')
            return real(*args)

        stager = self.stager(
            total_wait_budget=1.0, retry_delay=0.8, attempts=3,
            sleep=lambda _s: None)
        with mock.patch.object(snap, '_snapshot_once', slow_then_ok):
            with self.assertRaises(SqliteSnapshotError) as caught:
                stager.stage([plan_group(self.live)])
        self.assertIn('waited too long', str(caught.exception))
        stager.cleanup()
        self.assertEqual([], os.listdir(self.data))

    def test_free_space_estimate_includes_committed_wal(self):
        writer = make_db(self.db, wal=True, rows=10, keep_open=True)
        self.addCleanup(writer.close)
        writer.executemany(
            'INSERT INTO t (v) VALUES (?)', [('w' * 2000,)] * 3000)
        writer.commit()
        wal = os.path.getsize(self.db + '-wal')
        main = os.path.getsize(self.db)
        self.assertGreater(wal, 4 * main)  # WAL much larger than main file
        margin = snap.FREE_SPACE_MARGIN_BYTES
        group = plan_group(self.live)
        # Enough for main + margin only: the old accounting would pass.
        stager = self.stager(free_space=lambda _p: main + margin + 1)
        with self.assertRaises(SqliteSnapshotError):
            stager.stage([group])
        self.assertEqual([], os.listdir(self.data))
        stager = self.stager(free_space=lambda _p: main + wal + margin + 1)
        self.assertEqual(1, stager.stage([plan_group(self.live)])[0])
        stager.cleanup()

    def test_staged_copy_can_exceed_main_file_size(self):
        writer = make_db(self.db, wal=True, rows=10, keep_open=True)
        self.addCleanup(writer.close)
        writer.executemany(
            'INSERT INTO t (v) VALUES (?)', [('w' * 2000,)] * 3000)
        writer.commit()
        main = os.path.getsize(self.db)
        wal = os.path.getsize(self.db + '-wal')
        size = snapshot_database(self.db, os.path.join(self.data, 'x.sqlite'))
        self.assertGreater(size, main)
        self.assertLessEqual(size, main + wal)  # the estimate is sufficient

    def test_cancellation_between_databases_stops_the_stage(self):
        make_db(self.db)
        make_db(os.path.join(self.live, 'Other.db'))
        stager = self.stager(check_cancel=lambda: True)
        with self.assertRaises(SqliteSnapshotError) as caught:
            stager.stage([plan_group(self.live)])
        self.assertIn('cancelled', str(caught.exception))
        stager.cleanup()
        self.assertEqual([], os.listdir(self.data))

    def test_unsafe_cleanup_target_is_refused(self):
        stager = self.stager()
        stager.stage_root = self.live
        stager.cleanup()
        self.assertTrue(os.path.isdir(self.live))

    def test_colliding_basenames_get_distinct_staging_files(self):
        other = os.path.join(self.live, 'Other')
        os.makedirs(other)
        make_db(self.db)
        make_db(os.path.join(other, 'Items.db'))
        group = plan_group(self.live)
        stager = self.stager()
        stager.stage([group])
        staged = [i['read_path'] for i in group['files']
                  if 'read_path' in i]
        self.assertEqual(2, len(set(staged)))
        stager.cleanup()


class PipelineTests(unittest.TestCase):
    """Manifest, archive and verification all see the staged snapshot."""

    def setUp(self):
        self.root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.root, True)
        self.live = os.path.join(self.root, 'userdata')
        self.data = os.path.join(self.root, 'data')
        os.makedirs(os.path.join(self.live, 'database_07'))
        os.makedirs(self.data)
        self.db = os.path.join(self.live, 'database_07', 'ItemQueries.db')

    def grow_live_db(self):
        """What TMDb Helper did on the Shield: write and checkpoint."""
        connection = sqlite3.connect(self.db)
        connection.executemany(
            'INSERT INTO t (v) VALUES (?)', [('z' * 900,)] * 400)
        connection.commit()
        connection.execute('PRAGMA wal_checkpoint(TRUNCATE)')
        connection.close()

    def test_shield_regression_old_behavior_races_new_behavior_verifies(self):
        writer = make_db(self.db, wal=True, rows=300, keep_open=True)
        writer.close()

        # OLD behavior: manifest hashed from the live file, then the DB
        # changes before the ZIP read -> strict verification must reject.
        old_group = plan_group(self.live)
        manifest = build_manifest([old_group], local_hash)
        self.grow_live_db()
        old_size_in_manifest = [
            f['size'] for f in manifest['directories'][0]['files']][0]
        self.assertNotEqual(
            old_size_in_manifest, os.path.getsize(self.db))

        # Reset to an equivalent starting DB, then NEW behavior.
        os.remove(self.db)
        for suffix in ('-wal', '-shm'):
            if os.path.exists(self.db + suffix):
                os.remove(self.db + suffix)
        writer = make_db(self.db, wal=True, rows=300, keep_open=True)
        self.addCleanup(writer.close)
        group = plan_group(self.live)
        stager = SqliteStager(self.data)
        stager.stage([group])
        original_hash_file = local_hash

        def hash_then_change(path):
            result = original_hash_file(path)
            if path.endswith('.sqlite'):
                # the live DB is rewritten right after the manifest hash
                connection = sqlite3.connect(self.db)
                connection.executemany(
                    'INSERT INTO t (v) VALUES (?)', [('q' * 900,)] * 400)
                connection.commit()
                connection.execute('PRAGMA wal_checkpoint(TRUNCATE)')
                connection.close()
            return result

        with tempfile.TemporaryDirectory() as out:
            with mock.patch(
                    __name__ + '.local_hash', hash_then_change):
                path, manifest = write_zip(out, [group])
            live_count = count_rows(self.db)
            result = verify_zip_archive(path)
        self.assertEqual(1, result['file_count'])
        self.assertGreater(live_count, 300)  # live DB really did change
        entry = manifest['directories'][0]['files'][0]
        self.assertEqual('database_07/ItemQueries.db', entry['path'])
        stager.cleanup()

    def test_old_pipeline_without_staging_fails_verification(self):
        writer = make_db(self.db, wal=True, rows=300, keep_open=True)
        writer.close()
        group = plan_group(self.live)
        manifest = build_manifest([group], local_hash)
        self.grow_live_db()
        with tempfile.TemporaryDirectory() as out:
            path = os.path.join(out, 'b.zip')
            with zipfile.ZipFile(path, 'w') as archive:
                archive.writestr(
                    'Root/' + MANIFEST_NAME,
                    __import__('json').dumps(manifest))
                archive.write(
                    self.db, 'Root/addon_data/database_07/ItemQueries.db')
            with self.assertRaises(ArchiveValidationError) as caught:
                verify_zip_archive(path)
        self.assertIn('size does not match manifest', str(caught.exception))
        self.assertIn('expected', str(caught.exception))

    def test_archive_logical_path_unchanged_and_manifest_describes_stage(self):
        make_db(self.db, wal=False)
        group = plan_group(self.live)
        stager = SqliteStager(self.data)
        stager.stage([group])
        item = [i for i in group['files'] if not i['is_dir']][0]
        with tempfile.TemporaryDirectory() as out:
            path, manifest = write_zip(out, [group])
            verify_zip_archive(path)
            with zipfile.ZipFile(path) as archive:
                self.assertIn(
                    'Root/addon_data/database_07/ItemQueries.db',
                    archive.namelist())
                payload = archive.read(
                    'Root/addon_data/database_07/ItemQueries.db')
        entry = manifest['directories'][0]['files'][0]
        self.assertEqual(sha(item['read_path']), entry['sha256'])
        self.assertEqual(
            hashlib.sha256(payload).hexdigest(), entry['sha256'])
        self.assertEqual(len(payload), entry['size'])
        stager.cleanup()

    def test_verification_still_catches_genuine_corruption(self):
        make_db(self.db, wal=False)
        group = plan_group(self.live)
        stager = SqliteStager(self.data)
        stager.stage([group])
        item = [i for i in group['files'] if not i['is_dir']][0]
        manifest = build_manifest([group], local_hash)
        with open(item['read_path'], 'rb') as handle:
            data = bytearray(handle.read())
        data[-1] ^= 0xFF  # same size, different content
        with tempfile.TemporaryDirectory() as out:
            path = os.path.join(out, 'b.zip')
            with zipfile.ZipFile(path, 'w') as archive:
                archive.writestr(
                    'Root/' + MANIFEST_NAME,
                    __import__('json').dumps(manifest))
                archive.writestr(
                    'Root/addon_data/database_07/ItemQueries.db', bytes(data))
            with self.assertRaises(ArchiveValidationError) as caught:
                verify_zip_archive(path)
        self.assertIn('checksum mismatch', str(caught.exception))
        stager.cleanup()


class BackupIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.root, True)
        self.live = os.path.join(self.root, 'userdata')
        self.data = os.path.join(self.root, 'data')
        os.makedirs(self.live)
        os.makedirs(self.data)
        self.db = os.path.join(self.live, 'Addons33.db')
        make_db(self.db)

    def instance(self):
        instance = object.__new__(XbmcBackup)
        instance.progressBar = mock.Mock()
        instance.progressBar.checkCancel.return_value = False
        instance.transferSize = 10.0
        instance._sqlite_stager = None
        return instance

    def patches(self):
        return (
            mock.patch.object(
                backup_module.xbmcvfs, 'translatePath', lambda v: v,
                create=True),
            mock.patch.object(
                backup_module.utils, 'data_dir', lambda: self.data),
            mock.patch.object(backup_module.utils, 'log', lambda *a: None),
        )

    def test_stage_then_copy_uses_staged_source_and_logical_destination(self):
        instance = self.instance()
        group = plan_group(self.live)
        puts = []

        class Dest:
            root_path = '/zip/'

            def exists(self, _path):
                return True

            def put(self, source, dest):
                puts.append((source, dest))
                return True

        class Source:
            root_path = self.live + '/'

        with self.patches()[0], self.patches()[1], self.patches()[2]:
            instance._stageSqliteDatabases([group])
            stage_root = instance._sqlite_stager.stage_root
            instance._operation_revoked = lambda: False
            instance._setting_bool = lambda _n: False
            instance._updateProgress = lambda _m: None
            instance.transferLeft = 100.0
            ok = instance._copyFiles(
                [i for i in group['files'] if not i['is_dir']],
                Source(), Dest())
            self.assertTrue(ok)
            self.assertEqual(1, len(puts))
            source, dest = puts[0]
            self.assertTrue(source.startswith(stage_root))
            self.assertEqual('/zip/Addons33.db', dest)
            instance._cleanupSqliteStage()
            self.assertFalse(os.path.exists(stage_root))
            self.assertEqual([], os.listdir(self.data))

    def test_stage_failure_propagates_so_backup_fails_closed(self):
        instance = self.instance()
        group = plan_group(self.live)
        with self.patches()[0], self.patches()[1], self.patches()[2]:
            with mock.patch.object(
                    snap, '_load_sqlite3',
                    side_effect=SqliteSnapshotError('no sqlite3')):
                with self.assertRaises(SqliteSnapshotError):
                    instance._stageSqliteDatabases([group])
            instance._cleanupSqliteStage()
        self.assertEqual([], os.listdir(self.data))
        item = [i for i in group['files'] if not i['is_dir']][0]
        self.assertNotIn('read_path', item)  # no live-file fallback

    def test_transfer_size_tracks_staged_size(self):
        instance = self.instance()
        group = plan_group(self.live)
        item = [i for i in group['files'] if not i['is_dir']][0]
        old = item['size']
        with self.patches()[0], self.patches()[1], self.patches()[2]:
            instance._stageSqliteDatabases([group])
            expected = max(1.0, 10.0 + item['size'] - old)
            self.assertAlmostEqual(expected, instance.transferSize)
            instance._cleanupSqliteStage()

    def test_staging_is_released_before_verification_and_upload(self):
        source = inspect.getsource(XbmcBackup._runBackup)
        cleanup = source.index('self._cleanupSqliteStage()')
        self.assertLess(cleanup, source.index('verify_zip_archive('))
        self.assertLess(cleanup, source.index('self._verifyCompressedUpload('))

    def test_scheduled_and_manual_share_one_pipeline(self):
        # Both entry points call XbmcBackup.backup(); the snapshot stage is
        # inside the single _collectBackupFiles -> _runBackup path, with
        # cleanup in backup()'s finally.
        scheduler_path = os.path.join(
            os.path.dirname(os.path.dirname(__file__)),
            'resources', 'lib', 'scheduler.py')
        with open(scheduler_path) as handle:
            self.assertIn('.backup(', handle.read())
        self.assertIn(
            '_stageSqliteDatabases(allFiles)',
            inspect.getsource(XbmcBackup._collectBackupFiles))
        self.assertIn(
            'self._collectBackupFiles()',
            inspect.getsource(XbmcBackup._runBackup))
        self.assertIn(
            '_cleanupSqliteStage()', inspect.getsource(XbmcBackup.backup))


if __name__ == '__main__':
    unittest.main()
