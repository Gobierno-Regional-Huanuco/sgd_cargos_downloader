from __future__ import annotations

import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock, patch

from cargos_downloader.api import DownloadCancelled, SgdApiClient, SgdApiError
from cargos_downloader.downloader import DownloadOptions, run_file_download
from cargos_downloader.storage import file_catalog_path, write_context


class LocalDownloadTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        (self.root / "cargos_sgd.sqlite").touch()
        self.options = DownloadOptions("https://sgd.invalid", "test", self.root,
                                       "oficina", 1, 2025, 10, 1000, True, True)
        write_context(self.root, period=2025, scope="oficina", depe_id=1,
                      snapshot=self.options.context.metadata())
        self.messages = []
        self.events = []
        for name in ("file_download_sources", "registrant_names"):
            mock = patch("cargos_downloader.downloader." + name, return_value=[])
            mock.start()
            self.addCleanup(mock.stop)

    def tasks(self, count):
        return [dict(relative_path=f"{i}.pdf", file_id=i, document_id=i, master_id=None,
                     file_name=f"{i}.pdf", mime_type="application/pdf", expected_size=5,
                     file_data={"file_size": 5}) for i in range(count)]

    def run_tasks(self, tasks, stopped=None):
        with patch("cargos_downloader.downloader._file_tasks", return_value=tasks):
            return run_file_download(self.options, self.messages.append, stopped=stopped,
                                     progress=lambda *event: self.events.append(event))

    def snapshot(self):
        with closing(sqlite3.connect(file_catalog_path(self.root))) as connection:
            return connection.execute("SELECT * FROM file_downloads ORDER BY relative_path").fetchall()

    def test_existing_files_never_construct_http_client_and_preserve_catalog(self):
        tasks = self.tasks(1000)
        for task in tasks:
            (self.root / task["relative_path"]).write_bytes(b"12345")
        with patch("cargos_downloader.downloader.SgdApiClient") as client:
            first = self.run_tasks(tasks)
            with closing(sqlite3.connect(file_catalog_path(self.root))) as connection:
                connection.execute("UPDATE file_downloads SET downloaded_at='2000-01-01', last_seen_at='2000-01-01'")
                connection.commit()
            before = self.snapshot()
            statements = []
            connections = []
            connect = sqlite3.connect

            def tracked(*args, **kwargs):
                connection = connect(*args, **kwargs)
                connection.set_trace_callback(statements.append)
                connections.append(connection)
                return connection

            with patch("cargos_downloader.storage.sqlite3.connect", side_effect=tracked):
                second = self.run_tasks(tasks)
            client.assert_not_called()
        self.assertEqual(first.files_skipped, 1000)
        self.assertEqual(second.files_skipped, 1000)
        self.assertEqual(before, self.snapshot())
        self.assertEqual(len(connections), 2)  # One provenance read and one reused file catalog.
        self.assertLessEqual(sum(sql == "COMMIT" for sql in statements), 5)
        self.assertLess(len(self.messages), 15)
        self.assertLess(len(self.events), 20)

    def test_only_missing_and_wrong_size_files_download_after_verification(self):
        tasks = self.tasks(1003)
        for task in tasks[:1000]:
            (self.root / task["relative_path"]).write_bytes(b"12345")
        (self.root / "1002.pdf").write_bytes(b"x")

        def download(file_id, destination, **kwargs):
            self.assertTrue(any("Verificacion local:" in line for line in self.messages))
            self.assertIn("esperando respuesta", self.events[-1][2])
            destination.write_bytes(b"12345")
            kwargs["progress"](5)
            return {"size_bytes": 5, "sha256": None, "source": "individual"}

        with patch("cargos_downloader.downloader.SgdApiClient") as client:
            client.return_value.batch_capabilities.return_value = None
            client.return_value.download_file.side_effect = download
            stats = self.run_tasks(tasks)
            self.assertEqual(client.return_value.download_file.call_count, 3)
        self.assertEqual((stats.files_skipped, stats.files_downloaded), (1000, 3))
        self.assertTrue(any("tamano diferente" in line for line in self.messages))
        self.assertTrue(any("archivo ausente en la carpeta local" in line for line in self.messages))

    def test_cancel_verification_commits_partial_results_without_network(self):
        tasks = self.tasks(10)
        for task in tasks:
            (self.root / task["relative_path"]).write_bytes(b"12345")
        checks = 0

        def stopped():
            nonlocal checks
            checks += 1
            return checks >= 8

        with patch("cargos_downloader.downloader.SgdApiClient") as client:
            stats = self.run_tasks(tasks, stopped)
            client.assert_not_called()
        self.assertTrue(stats.cancelled)
        self.assertGreater(stats.files_skipped, 0)
        self.assertLess(stats.files_skipped, 10)
        with patch("cargos_downloader.downloader.SgdApiClient") as client:
            self.assertEqual(self.run_tasks(tasks).files_skipped, 10)
            client.assert_not_called()

    def test_cancel_transfer_is_not_a_failure_and_does_not_complete_task(self):
        with patch("cargos_downloader.downloader.SgdApiClient") as client:
            client.return_value.batch_capabilities.return_value = None
            client.return_value.download_file.side_effect = DownloadCancelled
            stats = self.run_tasks(self.tasks(1))
        self.assertTrue(stats.cancelled)
        self.assertEqual((stats.files_downloaded, stats.files_failed), (0, 0))
        self.assertEqual(self.snapshot()[0][7], "pendiente")


class TransportTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.destination = Path(self.temp.name) / "file.pdf"
        self.client = SgdApiClient("https://sgd.invalid")
        self.addCleanup(self.client.session.close)

    def response(self, chunks):
        response = Mock(status_code=200, headers={"Content-Length": "5"})
        response.__enter__ = Mock(return_value=response)
        response.__exit__ = Mock(return_value=False)
        response.iter_content.return_value = iter(chunks)
        return response

    def download(self, **kwargs):
        self.client.download_file(1, self.destination, scope="oficina", depe_id=1, **kwargs)

    def test_cancel_between_chunks_preserves_partial_then_resume(self):
        response = self.response([b"123", b"45"])
        cancelled = False

        def received(count):
            nonlocal cancelled
            cancelled = True

        with patch.object(self.client.session, "request", return_value=response):
            with self.assertRaises(DownloadCancelled):
                self.download(progress=received, stopped=lambda: cancelled, expected_bytes=5)
        self.assertFalse(self.destination.exists())
        self.assertEqual(self.destination.with_suffix(".pdf.part").read_bytes(), b"123")
        response.close.assert_called_once()
        with patch.object(self.client.session, "request", return_value=self.response([b"12345"])):
            self.download(expected_bytes=5)
        self.assertEqual(self.destination.read_bytes(), b"12345")
        self.assertFalse(self.destination.with_suffix(".pdf.part").exists())

    def test_wrong_size_never_replaces_destination(self):
        self.destination.write_bytes(b"old")
        with patch.object(self.client.session, "request", return_value=self.response([b"12"])):
            with self.assertRaises(SgdApiError):
                self.download(expected_bytes=5)
        self.assertEqual(self.destination.read_bytes(), b"old")

    def test_retry_429_reports_wait_and_cancels_before_second_request(self):
        response = Mock(status_code=429, headers={"Retry-After": "12"})
        waits = []
        with patch.object(self.client.session, "request", return_value=response) as request:
            with patch("cargos_downloader.api.time.sleep") as sleep:
                with self.assertRaises(DownloadCancelled):
                    self.download(stopped=lambda: bool(waits), retry_progress=waits.append)
        self.assertEqual(request.call_count, 1)
        response.close.assert_called_once()
        self.assertTrue(0 < waits[0] <= 12)
        self.assertLessEqual(sleep.call_args.args[0], 0.1)

    def test_non_429_is_not_retried(self):
        response = self.response([])
        response.status_code = 404
        response.json.return_value = {"message": "No disponible"}
        with patch.object(self.client.session, "request", return_value=response) as request:
            with self.assertRaises(SgdApiError):
                self.download()
        request.assert_called_once()

    def test_retry_429_eventually_succeeds(self):
        limited = Mock(status_code=429, headers={"Retry-After": "1"})
        waits = []
        with patch.object(self.client.session, "request", side_effect=[limited, self.response([b"12345"])]) as request:
            with patch("cargos_downloader.api.time.monotonic", side_effect=[0, 0.5, 1.1]):
                with patch("cargos_downloader.api.time.sleep"):
                    self.download(expected_bytes=5, retry_progress=waits.append)
        self.assertEqual(request.call_count, 2)
        self.assertEqual(waits, [0.5, 0])
        self.assertEqual(self.destination.read_bytes(), b"12345")


class CancelledUiTests(unittest.TestCase):
    def test_cancelled_result_does_not_show_complete_progress(self):
        from cargos_downloader.downloader import FileDownloadStats
        from cargos_downloader.ui import MainWindow

        window = Mock()
        stats = FileDownloadStats(files_total=100, files_skipped=3, cancelled=True)
        MainWindow._file_download_completed(window, stats)
        window.progress.setValue.assert_called_once_with(3)
        window.progress.setFormat.assert_called_once_with("3/100 - Cancelado")
        window._set_progress_done.assert_not_called()


if __name__ == "__main__":
    unittest.main()
