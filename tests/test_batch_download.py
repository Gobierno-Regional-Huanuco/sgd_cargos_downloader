import hashlib
import json
import tempfile
import sqlite3
from contextlib import closing
import unittest
import zipfile
from pathlib import Path
from unittest.mock import Mock, patch

from cargos_downloader.api import SgdApiClient, SgdApiError, DownloadCancelled
from cargos_downloader.batch_archive import validate_archive
from cargos_downloader.downloader import DownloadOptions, run_file_download
from cargos_downloader.storage import init_file_catalog, file_catalog_path


CONTEXT = {"scope": "oficina", "depe_id": 1, "include_personal": True}
CAPS = dict(version=1, available=True, method="POST", path="/api/cargos/archivos/download/batch",
            max_files=10, max_bytes=104857600, max_archive_bytes=105906176,
            requests_per_minute=6, bytes_per_minute=209715200, prepare_seconds=60, send_seconds=120)


def make_zip(path, items, context=CONTEXT, mutate=None, extra=None):
    results = [dict(index=i, **item, status="ok", size_bytes=3, declared_size_bytes=999,
                    sha256=hashlib.sha256(b"abc").hexdigest(), entry=f"files/{i:04d}.bin")
               for i, item in enumerate(items)]
    manifest = dict(version=1, context=context, requested_count=len(items), success_count=len(items),
                    error_count=0, total_size_bytes=3 * len(items), results=results)
    if mutate:
        mutate(manifest)
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("manifest.json", json.dumps(manifest))
        for result in results:
            if result["status"] == "ok":
                archive.writestr(result["entry"], b"abc")
        if extra:
            archive.writestr(extra, b"x")


class BatchTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.items = [dict(request_id="r0", file_id=1, master_id=None)]

    def test_archive_rejects_context_hash_counts_extra_and_paths(self):
        mutations = [lambda m: m.update(context={}), lambda m: m.update(success_count=0),
                     lambda m: m["results"][0].update(sha256="0" * 64),
                     lambda m: m["results"][0].update(entry="../escape"),
                     lambda m: m["results"][0].update(request_id="wrong")]
        for mutate in mutations:
            with self.subTest(mutate=mutate):
                path = self.root / "archive.zip"
                make_zip(path, self.items, mutate=mutate)
                with self.assertRaises(SgdApiError):
                    validate_archive(path, self.root, self.items, CONTEXT, 100)
        make_zip(path, self.items, extra="extra")
        with self.assertRaises(SgdApiError):
            validate_archive(path, self.root, self.items, CONTEXT, 100)

    def test_valid_archive_and_cancellation(self):
        path = self.root / "archive.zip"
        make_zip(path, self.items)
        results = validate_archive(path, self.root, self.items, CONTEXT, 100)
        self.assertEqual(results[0]["size_bytes"], 3)
        self.assertEqual((self.root / "0.verified").read_bytes(), b"abc")
        with self.assertRaises(DownloadCancelled):
            validate_archive(path, self.root, self.items, CONTEXT, 100, lambda: True)

    def run_queue(self, count=11, side_effect=None):
        (self.root / "cargos_sgd.sqlite").touch()
        tasks = [dict(relative_path=f"{i}.pdf", file_id=1, document_id=i + 1, master_id=i + 1,
                      file_name=f"{i}.pdf", mime_type="application/pdf", expected_size=999,
                      file_data={"file_size": 999}) for i in range(count)]
        options = DownloadOptions("https://sgd.invalid", "fake", self.root, "oficina", 1, 2025,
                                  10, 1000, True, True)
        client = Mock()
        client.batch_capabilities.return_value = CAPS
        client.download_batch.side_effect = side_effect or (
            lambda items, context, path, *args: make_zip(path, items, context))
        with patch("cargos_downloader.downloader.file_download_sources", return_value=[]), \
             patch("cargos_downloader.downloader.registrant_names", return_value={}), \
             patch("cargos_downloader.downloader._file_tasks", return_value=tasks), \
             patch("cargos_downloader.downloader.SgdApiClient", return_value=client):
            first = run_file_download(options, lambda message: None)
            client.batch_capabilities.reset_mock()
            second = run_file_download(options, lambda message: None)
            client.batch_capabilities.assert_not_called()
        return first, second, client

    def test_batches_ten_plus_one_and_verified_size_prevents_redownload(self):
        first, second, client = self.run_queue()
        self.assertEqual(first.files_downloaded, 11)
        self.assertEqual(second.files_skipped, 11)
        self.assertEqual([len(call.args[0]) for call in client.download_batch.call_args_list], [10, 1])
        client.download_file.assert_not_called()

    def test_413_splits_batch(self):
        calls = []
        def download(items, context, path, *args):
            calls.append(len(items))
            if len(items) > 1:
                raise SgdApiError("large", 413, {"code": "batch_too_large"})
            make_zip(path, items, context)
        first, _, _ = self.run_queue(2, download)
        self.assertEqual(first.files_downloaded, 2)
        self.assertEqual(calls, [2, 1, 1])

    def test_capabilities_and_old_server_detection(self):
        client = SgdApiClient("https://sgd.invalid")
        self.addCleanup(client.session.close)
        response = Mock(status_code=200, headers={"X-Cargo-Batch-Version": "1"})
        response.json.return_value = CAPS
        with patch.object(client, "_send_with_retries", return_value=response):
            self.assertEqual(client.batch_capabilities(), CAPS)
        response.status_code = 404
        with patch.object(client, "_send_with_retries", return_value=response), patch.object(client, "me") as me:
            self.assertIsNone(client.batch_capabilities())
            me.assert_called_once()
        response.status_code = 403
        response.json.return_value = {"message": "denied"}
        with patch.object(client, "_send_with_retries", return_value=response), patch.object(client, "me") as me:
            with self.assertRaises(SgdApiError):
                client.batch_capabilities()
            me.assert_not_called()

    def test_capability_diagnostics_explain_fallback_without_sensitive_payload(self):
        client = SgdApiClient("https://sgd.invalid", token="SECRET_TOKEN")
        self.addCleanup(client.session.close)
        response = Mock(status_code=200, headers={"X-Cargo-Batch-Version": "1"})
        response.json.return_value = dict(CAPS, available=False, secret="SECRET_PAYLOAD")
        messages = []
        with patch.object(client, "_send_with_retries", return_value=response):
            self.assertIsNone(client.batch_capabilities(log=messages.append))
        self.assertTrue(any("available=false" in message for message in messages))
        self.assertTrue(any("ZipArchive" in message for message in messages))
        response.status_code = 404
        with patch.object(client, "_send_with_retries", return_value=response), \
             patch.object(client, "me", return_value={"name": "SECRET_USER"}):
            self.assertIsNone(client.batch_capabilities(log=messages.append))
        self.assertTrue(any("Modo individual por HTTP 404" in message for message in messages))
        response.status_code = 200
        response.json.return_value = CAPS
        with patch.object(client, "_send_with_retries", return_value=response):
            self.assertEqual(client.batch_capabilities(log=messages.append), CAPS)
        self.assertTrue(any("max_files=10" in message for message in messages))
        self.assertNotIn("SECRET", "\n".join(messages))

    def test_http_zip_length_and_headers(self):
        client = SgdApiClient("https://sgd.invalid")
        self.addCleanup(client.session.close)
        response = Mock(status_code=200, headers={"Content-Type": "application/zip",
                        "Content-Length": "3", "X-Cargo-Batch-Version": "1"})
        response.iter_content.return_value = [b"abc"]
        with patch.object(client.session, "post", return_value=response):
            client.download_batch(self.items, CONTEXT, self.root / "x.zip", CAPS)
        response.headers["Content-Length"] = "4"
        with patch.object(client.session, "post", return_value=response):
            with self.assertRaises(SgdApiError):
                client.download_batch(self.items, CONTEXT, self.root / "x.zip", CAPS)

    def test_migration_preserves_existing_rows(self):
        path = file_catalog_path(self.root)
        with closing(sqlite3.connect(path)) as connection:
            connection.execute("CREATE TABLE file_downloads (relative_path TEXT PRIMARY KEY, status TEXT)")
            connection.execute("INSERT INTO file_downloads VALUES ('old.pdf', 'descargado')")
            connection.commit()
        init_file_catalog(self.root)
        with closing(sqlite3.connect(path)) as connection:
            self.assertEqual(connection.execute(
                "SELECT relative_path, status, verified_size FROM file_downloads").fetchone(),
                ("old.pdf", "descargado", None))

    def test_partial_manifest_keeps_success_and_error(self):
        items = self.items + [dict(request_id="r1", file_id=1, master_id=2)]
        def mutate(manifest):
            manifest.update(success_count=1, error_count=1, total_size_bytes=3)
            manifest["results"][1] = dict(index=1, **items[1], status="error",
                                         error={"code": "not_found_or_forbidden"})
        path = self.root / "archive.zip"
        make_zip(path, items, mutate=mutate)
        results = validate_archive(path, self.root, items, CONTEXT, 100)
        self.assertEqual([r["status"] for r in results], ["ok", "error"])
        self.assertFalse((self.root / "1.verified").exists())

    def test_batch_429_waits_then_receives_package(self):
        client = SgdApiClient("https://sgd.invalid")
        self.addCleanup(client.session.close)
        limited = Mock(status_code=429, headers={"Retry-After": "47"})
        limited.json.return_value = {"code": "batch_rate_limit", "message": "wait"}
        ok = Mock(status_code=200, headers={"Content-Type": "application/zip",
                  "Content-Length": "3", "X-Cargo-Batch-Version": "1"})
        ok.iter_content.return_value = [b"abc"]
        with patch.object(client.session, "post", side_effect=[limited, ok]) as post, \
             patch.object(client, "wait_download") as wait:
            client.download_batch(self.items, CONTEXT, self.root / "x.zip", CAPS)
        self.assertEqual(post.call_count, 2)
        self.assertGreaterEqual(wait.call_args.args[0], 47)
        limited.close.assert_called()

    def test_individual_ignores_historical_size(self):
        client = SgdApiClient("https://sgd.invalid")
        self.addCleanup(client.session.close)
        response = Mock(status_code=200, headers={"Content-Length": "3"})
        response.iter_content.return_value = [b"abc"]
        with patch.object(client.session, "request", return_value=response):
            result = client.download_file(1, self.root / "doc", scope="oficina", depe_id=1,
                                          expected_bytes=999)
        self.assertEqual(result["size_bytes"], 3)


if __name__ == "__main__":
    unittest.main()
