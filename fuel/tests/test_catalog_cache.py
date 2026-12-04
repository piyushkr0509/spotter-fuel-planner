from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from django.test import SimpleTestCase

from fuel.service import _catalog_for_revision, _station_catalog


class CatalogSnapshotTests(SimpleTestCase):
    def setUp(self):
        _catalog_for_revision.cache_clear()

    def tearDown(self):
        _catalog_for_revision.cache_clear()

    def test_database_and_wal_changes_refresh_the_snapshot(self):
        with TemporaryDirectory() as directory:
            database = Path(directory) / 'catalog.sqlite3'
            database.write_bytes(b'first')
            database_connection = SimpleNamespace(
                vendor='sqlite', in_atomic_block=False, connection=None, settings_dict={'NAME': str(database)},
            )
            with patch('fuel.service.connection', database_connection), patch(
                'fuel.service.Station.objects.filter', side_effect=[[1], [2], [3]],
            ) as query:
                self.assertEqual(_station_catalog(), (1,))
                self.assertEqual(_station_catalog(), (1,))
                database.write_bytes(b'second revision')
                self.assertEqual(_station_catalog(), (2,))
                database.with_name(database.name + '-wal').write_bytes(b'')
                self.assertEqual(_station_catalog(), (2,))
                database.with_name(database.name + '-wal').write_bytes(b'wal revision')
                self.assertEqual(_station_catalog(), (3,))
                self.assertEqual(query.call_count, 3)

    def test_transaction_reads_bypass_the_shared_snapshot(self):
        database_connection = SimpleNamespace(vendor='sqlite', in_atomic_block=True)
        with patch('fuel.service.connection', database_connection), patch(
            'fuel.service.Station.objects.filter', side_effect=[[1], [2]],
        ) as query:
            self.assertEqual(_station_catalog(), (1,))
            self.assertEqual(_station_catalog(), (2,))
            self.assertEqual(query.call_count, 2)

    def test_manual_transactions_do_not_publish_uncommitted_rows(self):
        for autocommit, in_transaction in [(False, False), (True, True)]:
            with self.subTest(autocommit=autocommit, in_transaction=in_transaction):
                database_connection = SimpleNamespace(
                    vendor='sqlite', in_atomic_block=False, autocommit=autocommit,
                    connection=SimpleNamespace(in_transaction=in_transaction),
                )
                with patch('fuel.service.connection', database_connection), patch(
                    'fuel.service.Station.objects.filter', side_effect=[[1], [2]],
                ) as query:
                    self.assertEqual(_station_catalog(), (1,))
                    self.assertEqual(_station_catalog(), (2,))
                    self.assertEqual(query.call_count, 2)

    def test_simultaneous_readers_share_one_cold_catalog_load(self):
        with TemporaryDirectory() as directory:
            database = Path(directory) / 'catalog.sqlite3'
            database.write_bytes(b'catalog')
            database_connection = SimpleNamespace(
                vendor='sqlite', in_atomic_block=False, connection=None, settings_dict={'NAME': str(database)},
            )
            with patch('fuel.service.connection', database_connection), patch(
                'fuel.service.Station.objects.filter', return_value=[1, 2],
            ) as query:
                with ThreadPoolExecutor(max_workers=16) as pool:
                    results = list(pool.map(lambda _: _station_catalog(), range(32)))
                self.assertEqual(results, [(1, 2)] * 32)
                self.assertEqual(query.call_count, 1)
