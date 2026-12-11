"""Known remounts retain postings; altered sources and concurrent writers fail closed."""
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import unittest
from unittest.mock import patch

from leitor_dados.acervo_index_build import AcervoIndexBuildError, build_acervo_index, _writer_lock
from leitor_dados.acervo_index_remount import revalidate_acervo_index
from leitor_dados.acervo_search_index import AcervoSearchIndex, read_index_metadata
from tests import test_acervo_browser as fixtures


class AcervoIndexRemountTests(unittest.TestCase):
    setUp = fixtures.AcervoBrowserTests.setUp
    query = fixtures.AcervoBrowserTests.query
    fingerprint = fixtures.AcervoBrowserTests.fingerprint

    @property
    def index(self):
        return self.root / 'fictitious-search.sqlite'

    def metadata(self):
        with closing(sqlite3.connect(self.index)) as con:
            return read_index_metadata(con)

    def prepare(self, partial=False):
        class Stop(Exception):
            pass

        def progress(event):
            if partial and event['stage'] == 'index_rows_committed':
                raise Stop()
        try:
            build_acervo_index(self.database, self.index, batch_size=2, cache_mib=16, progress=progress)
        except Stop:
            pass

    def old_inode(self):
        s = self.database.stat()
        identity = [s.st_dev, s.st_ino + 1, s.st_size, s.st_mtime_ns]
        self.set_meta('source_identity', json.dumps(identity))
        return identity

    def set_meta(self, key, value):
        with closing(sqlite3.connect(self.index)) as con:
            con.execute('UPDATE meta SET value=? WHERE key=?', (str(value), key))
            con.commit()

    def rebind(self, **kwargs):
        return revalidate_acervo_index(self.database, self.index, accept_remount=True, **kwargs)

    def test_partial_remount_keeps_checkpoint_gaps_and_postings_source_unchanged(self):
        self.prepare(partial=True)
        previous = self.old_inode()
        before_source = self.fingerprint()
        before = self.metadata()
        self.assertEqual(AcervoSearchIndex(self.database, self.index).status()['state'], 'stale')
        result = self.rebind()
        after = self.metadata()
        self.assertEqual(result['state'], 'building')
        self.assertFalse(result['already_current'])
        for key in ('state','last_id','upper_id','indexed_rows','scanned_rows','hidden_rows','gap_rows','gap_count'):
            self.assertEqual(after[key], before[key])
        self.assertEqual(json.loads(after['remount_previous_identity']), previous)
        self.assertEqual(len(after['remount_controls_sha256']), 64)
        self.assertEqual(self.fingerprint(), before_source)
        reader = AcervoSearchIndex(self.database, self.index)
        self.assertEqual(reader.status()['state'], 'building')
        self.assertEqual([r['id'] for r in reader.search('FICTITIOUS')['records']], [1, 2])
        resumed = build_acervo_index(self.database, self.index, batch_size=2, cache_mib=16)
        self.assertEqual(resumed['state'], 'ready')
        self.assertEqual(resumed['last_id'], 6)

    def test_operator_acknowledgement_required_and_matching_identity_is_idempotent(self):
        self.prepare()
        before = self.metadata()
        result = revalidate_acervo_index(self.database, self.index)
        self.assertTrue(result['already_current'])
        self.assertEqual(self.metadata(), before)
        self.old_inode()
        before = self.metadata()
        with self.assertRaises(AcervoIndexBuildError):
            revalidate_acervo_index(self.database, self.index)
        self.assertEqual(self.metadata(), before)

    def test_existing_gap_and_next_remount_are_preserved_without_rebuilding(self):
        self.query('DELETE FROM registros WHERE id=2')
        self.prepare()
        self.assertEqual(self.metadata()['state'], 'partial')
        self.assertEqual(self.metadata()['gap_count'], 1)
        self.old_inode()
        first = self.rebind()
        fingerprint = self.metadata()['remount_controls_sha256']
        self.old_inode()
        second = self.rebind()
        self.assertEqual(first['last_id'], second['last_id'])
        self.assertEqual(second['gap_count'], 1)
        self.assertEqual(second['gap_rows'], 1)
        self.assertEqual(self.metadata()['remount_controls_sha256'], fingerprint)

    def test_size_time_path_unicode_and_upper_id_changes_are_refused(self):
        self.prepare(partial=True)
        base = self.metadata()
        for key, value in (
            ('source_path', str(self.root / 'other.sqlite')),
            ('source_identity', json.dumps([0, 1, base['source_identity'][2]+1, base['source_identity'][3]])),
            ('source_identity', json.dumps([0, 1, base['source_identity'][2], base['source_identity'][3]+1])),
            ('unicode_version', 'FICTITIOUS_OTHER_VERSION'),
            ('upper_id', base['upper_id']+1),
        ):
            with self.subTest(key=key, value=value):
                self.set_meta(key, value)
                with self.assertRaises(ValueError):
                    self.rebind()
                self.set_meta(key, json.dumps(base[key]) if key == 'source_identity' else base[key])

    def test_later_rebind_rejects_changed_control_metadata_even_with_preserved_timestamp(self):
        self.prepare()
        self.old_inode()
        self.rebind()
        self.old_inode()
        original_stat = self.database.stat()
        self.query("UPDATE configuracao SET valor='123456' WHERE chave='geracao'")
        os.utime(self.database, ns=(original_stat.st_atime_ns, original_stat.st_mtime_ns))
        self.assertEqual(self.database.stat().st_size, original_stat.st_size)
        before = self.metadata()
        with self.assertRaises(AcervoIndexBuildError):
            self.rebind()
        self.assertEqual(self.metadata(), before)

    def test_writer_lease_and_original_sidecars_are_respected(self):
        self.prepare()
        self.old_inode()
        before = self.metadata()
        with _writer_lock(Path(str(self.index) + '.build.lock')):
            with self.assertRaises(AcervoIndexBuildError):
                self.rebind()
        self.assertEqual(self.metadata(), before)
        sidecar = Path(str(self.database) + '-journal')
        sidecar.write_bytes(b'FICTITIOUS_PENDING')
        with self.assertRaises(ValueError):
            self.rebind()
        self.assertEqual(sidecar.read_bytes(), b'FICTITIOUS_PENDING')

    def test_mid_transaction_source_change_rolls_back_binding(self):
        self.prepare()
        self.old_inode()
        before = self.metadata()
        from leitor_dados import acervo_index_remount as module
        original = module.read_index_metadata

        def change_after_update(con):
            meta = original(con)
            if 'remount_checked_at' in meta:
                stamp = self.database.stat()
                os.utime(self.database, ns=(stamp.st_atime_ns, stamp.st_mtime_ns + 2000000000))
            return meta
        with patch.object(module, 'read_index_metadata', side_effect=change_after_update):
            with self.assertRaises(ValueError):
                self.rebind()
        self.assertEqual(self.metadata(), before)

    def test_source_destination_collision_is_refused_before_any_creation(self):
        before = self.fingerprint()
        with self.assertRaises(ValueError):
            revalidate_acervo_index(self.database, self.database, accept_remount=True)
        self.assertEqual(self.fingerprint(), before)

    def test_cli_rebind_and_existing_reader_use_existing_index_without_data_in_output(self):
        self.prepare()
        self.old_inode()
        reader = AcervoSearchIndex(self.database, self.index)
        self.assertEqual(reader.status()['state'], 'stale')
        original_hash = hashlib.sha256(self.database.read_bytes()).hexdigest()
        run = subprocess.run([sys.executable, 'scripts/revalidar_indice_acervo.py',
                              '--database', str(self.database), '--index', str(self.index),
                              '--aceitar-remontagem'], capture_output=True, text=True, timeout=30)
        self.assertEqual(run.returncode, 0, run.stderr)
        payload = json.loads(run.stdout)
        self.assertEqual(payload['stage'], 'index_remount_verified')
        self.assertEqual(payload['state'], 'ready')
        self.assertNotIn('PRIVATE', run.stdout)
        self.assertNotIn('source_identity', run.stdout)
        self.assertEqual(reader.status()['state'], 'ready')
        self.assertEqual(hashlib.sha256(self.database.read_bytes()).hexdigest(), original_hash)


if __name__ == '__main__':
    unittest.main()
