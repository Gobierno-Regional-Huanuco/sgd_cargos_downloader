from dataclasses import FrozenInstanceError, replace
from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from cargos_downloader.api import SgdApiClient, SgdApiError
from cargos_downloader.config import AppConfig
from cargos_downloader.downloader import DownloadOptions, run_download, run_file_download
from cargos_downloader.request_context import parse_bool
from cargos_downloader.storage import database_path, file_download_sources, read_context, write_context
from test_batch_download import CAPS, make_zip


def document(identifier, kind=0, file_id=None):
    return dict(iddocumento=identifier, docu_tipo=kind, docu_origen=1, docu_idusuario=7,
                docu_numero_doc=identifier, tdoc_descripcion="OFICIO", docu_fecha_doc="2026-01-01",
                files=[dict(id=file_id or identifier, file_name=f"{identifier}.pdf", file_size=3)])


class ListingContextTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.options = DownloadOptions("https://sgd.invalid", "SECRET", self.root, "oficina", 45,
                                       2026, 10, 1000, True, False, identity="synthetic-user")
        self.messages = []

    def sync(self, options, pages):
        client = Mock()
        client.documents.side_effect = pages
        client.related_documents_batch.return_value = {"data": [], "meta": {}}
        with patch("cargos_downloader.downloader.SgdApiClient", return_value=client):
            run_download(options, self.messages.append)
        return client

    def test_records_start_in_2015_and_files_start_in_2023(self):
        for period in (2015, 2022, 2023):
            with self.subTest(period=period):
                options = replace(self.options, period=period)
                client = self.sync(options, [{"data": [document(period)], "meta": {}}])
                self.assertEqual(client.documents.call_args.kwargs["fecha_desde"], f"{period}-01-01")
                self.assertEqual(client.documents.call_args.kwargs["fecha_hasta"], f"{period}-12-31")
                self.assertEqual(client.documents.call_args.kwargs["include_files"], True)
                if period < 2023:
                    with patch("cargos_downloader.downloader.SgdApiClient") as file_client:
                        with self.assertRaisesRegex(SgdApiError, "desde el periodo 2023"):
                            run_file_download(options, self.messages.append)
                        file_client.assert_not_called()

        with patch("cargos_downloader.downloader.SgdApiClient") as client:
            with self.assertRaisesRegex(SgdApiError, "desde el periodo 2015"):
                run_download(replace(self.options, period=2014), self.messages.append)
            client.assert_not_called()

    def test_period_selector_and_file_button_follow_year_boundary(self):
        from cargos_downloader.ui import MainWindow

        window = Mock(config=AppConfig(period=2023))
        window.period_combo.findData.return_value = 8
        MainWindow._load_config_values(window)
        years = [call.args[1] for call in window.period_combo.addItem.call_args_list]
        self.assertEqual(years, list(range(2015, date.today().year + 1)))
        window.period_combo.setCurrentIndex.assert_called_once_with(8)

        window.token = "test"
        window.office_combo.currentData.return_value = {"depe_id": 45}
        window._is_downloading.return_value = False
        window._active_database_has_data.return_value = True
        window._preview_has_records.return_value = True
        for period, enabled in ((2022, False), (2023, True)):
            with self.subTest(period=period):
                window.period_combo.currentData.return_value = period
                MainWindow._update_action_buttons(window)
                window.files_button.setEnabled.assert_called_with(enabled)
                window.start_button.setEnabled.assert_called_with(True)
                window.export_button.setEnabled.assert_called_with(True)

    def sources(self):
        return file_download_sources(database_path(self.root), period=2026, scope="oficina", depe_id=45)

    def test_boolean_normalization_and_frozen_options(self):
        self.assertFalse(AppConfig(include_personal_for_office="false").include_personal_for_office)
        self.assertFalse(replace(self.options, include_personal_for_office="0").context.include_personal)
        self.assertTrue(parse_bool("true"))
        with self.assertRaises(ValueError):
            parse_bool("invalid")
        with self.assertRaises(FrozenInstanceError):
            self.options.include_personal_for_office = True

    def test_context_changes_and_legacy_metadata_block_before_network(self):
        write_context(self.root, period=2026, scope="oficina", depe_id=45)
        with patch("cargos_downloader.downloader.SgdApiClient") as client:
            with self.assertRaisesRegex(SgdApiError, "Descargar registros"):
                run_file_download(self.options, self.messages.append)
            client.assert_not_called()
        write_context(self.root, period=2026, scope="oficina", depe_id=45,
                      snapshot=self.options.context.metadata())
        for change in (dict(include_personal_for_office=True), dict(depe_id=46), dict(scope="personal"),
                       dict(identity="other"), dict(service_url="https://other.invalid"),
                       dict(period=2025), dict(include_related=False)):
            with self.subTest(change=change), patch("cargos_downloader.downloader.SgdApiClient") as client:
                with self.assertRaises(SgdApiError):
                    run_file_download(replace(self.options, **change), self.messages.append)
                client.assert_not_called()
        self.assertNotIn("SECRET", str(read_context(self.root)))

    def test_new_listing_replaces_personal_selection_and_allows_null(self):
        self.sync(replace(self.options, include_personal_for_office=True),
                  [{"data": [document(1, 1)], "meta": {}}])
        self.sync(self.options, [{"data": [document(2, 0), document(3, None), document(4, 1)], "meta": {}}])
        self.assertEqual({s[0]["iddocumento"] for s in self.sources()}, {2, 3})
        self.assertTrue(any("principal apartado" in m and "4" in m for m in self.messages))

    def test_other_server_cannot_reuse_local_files_on_refresh(self):
        self.sync(self.options, [{"data": [document(1)], "meta": {}}])
        for change in (dict(service_url="https://other.invalid"), dict(identity="other")):
            with patch("cargos_downloader.downloader.SgdApiClient") as client:
                with self.assertRaisesRegex(SgdApiError, "otra carpeta"):
                    run_download(replace(self.options, **change), self.messages.append)
                client.assert_not_called()

    def test_failed_refresh_preserves_previous_selection(self):
        self.sync(self.options, [{"data": [document(1)], "meta": {}}])
        client = Mock()
        client.documents.side_effect = SgdApiError("denied", 403)
        with patch("cargos_downloader.downloader.SgdApiClient", return_value=client):
            with self.assertRaises(SgdApiError):
                run_download(self.options, self.messages.append)
        self.assertEqual([s[0]["iddocumento"] for s in self.sources()], [1])
        client.documents.assert_called_once()

    def test_stale_personal_principal_is_excluded_but_not_counted_as_success(self):
        from cargos_downloader.storage import upsert_documents
        self.sync(self.options, [{"data": [], "meta": {}}])
        upsert_documents(database_path(self.root), [document(1, 1)], period=2026, scope="oficina", depe_id=45)
        with patch("cargos_downloader.downloader.SgdApiClient") as client:
            stats = run_file_download(self.options, self.messages.append)
            client.assert_not_called()
        self.assertEqual((stats.files_excluded, stats.files_downloaded, stats.files_skipped), (1, 0, 0))

    def test_mixed_manifest_keeps_success_and_correlates_individual_errors(self):
        self.sync(self.options, [{"data": [document(1), document(2), document(3)], "meta": {}}])
        client = Mock()
        client.batch_capabilities.return_value = CAPS
        def download(items, context, path, *args):
            def mutate(manifest):
                manifest.update(success_count=1, error_count=2, total_size_bytes=3)
                for index, code in ((1, "file_missing"), (2, "not_found_or_forbidden")):
                    manifest["results"][index] = dict(index=index, **items[index], status="error",
                                                      error={"code": code})
            make_zip(path, items, context, mutate=mutate)
        client.download_batch.side_effect = download
        with patch("cargos_downloader.downloader.SgdApiClient", return_value=client), \
             patch("cargos_downloader.batch_download.service_config_path", return_value=self.root / "app/config.json"):
            stats = run_file_download(self.options, self.messages.append)
        self.assertEqual((stats.files_downloaded, stats.files_failed), (1, 2))
        self.assertTrue(any("request_id=r1" in m and "file_missing" in m for m in self.messages))
        self.assertTrue(any("request_id=r2" in m and "not_found_or_forbidden" in m for m in self.messages))
        client.download_file.assert_not_called()

    def test_global_denial_does_not_fallback_or_expand_context(self):
        self.sync(self.options, [{"data": [document(1)], "meta": {}}])
        for status in (403, 429):
            client = Mock()
            client.batch_capabilities.return_value = CAPS
            client.download_batch.side_effect = SgdApiError("denied", status)
            with patch("cargos_downloader.downloader.SgdApiClient", return_value=client):
                with self.assertRaises(SgdApiError):
                    run_file_download(self.options, self.messages.append)
            client.download_file.assert_not_called()
            self.assertIs(client.download_batch.call_args.args[1]["include_personal"], False)

    def test_true_survives_pages_related_and_download_without_response_context(self):
        options = replace(self.options, include_personal_for_office=True)
        client = self.sync(options, [{"data": [document(1, 1)], "meta": {"has_more_pages": True}},
                                     {"data": [document(2, 1)], "meta": {}}])
        self.assertTrue(all(c.kwargs["include_personal"] is True for c in client.documents.call_args_list))
        self.assertIs(client.related_documents_batch.call_args.kwargs["include_personal"], True)
        download = Mock()
        download.batch_capabilities.return_value = CAPS
        download.download_batch.side_effect = lambda items, context, path, *args: make_zip(path, items, context)
        with patch("cargos_downloader.downloader.SgdApiClient", return_value=download):
            stats = run_file_download(options, self.messages.append)
        self.assertEqual(stats.files_downloaded, 2)
        self.assertEqual(download.download_batch.call_args.args[1], options.context.payload())

    def test_personal_child_retains_real_master_with_false(self):
        from cargos_downloader.storage import upsert_related_records
        parent, child = document(10, 1 if self.options.context.include_personal else 0), document(20, 1)
        self.sync(self.options, [{"data": [parent], "meta": {}}])
        # Exercise the same relation writer used by the synchronizer.
        upsert_related_records(database_path(self.root), [(child, 10)],
                               period=2026, scope="oficina", depe_id=45)
        download = Mock()
        download.batch_capabilities.return_value = CAPS
        download.download_batch.side_effect = lambda items, context, path, *args: make_zip(path, items, context)
        with patch("cargos_downloader.downloader.SgdApiClient", return_value=download):
            stats = run_file_download(self.options, self.messages.append)
        self.assertEqual(stats.files_downloaded, 2)
        items, context = download.download_batch.call_args.args[:2]
        self.assertEqual({(i["file_id"], i["master_id"]) for i in items}, {(10, None), (20, 10)})
        self.assertIs(context["include_personal"], self.options.context.include_personal)

    def test_personal_parent_and_child_keep_true(self):
        self.options = replace(self.options, include_personal_for_office=True)
        self.test_personal_child_retains_real_master_with_false()

    def test_late_preview_cannot_replace_new_selection(self):
        from cargos_downloader.ui import MainWindow
        window = Mock(preview_request_id=2, preview_sheets_data=["new-context"])
        MainWindow._preview_loaded(window, 1, ["old-context"])
        self.assertEqual(window.preview_sheets_data, ["new-context"])
        window.sheet_combo.clear.assert_not_called()

    def test_urls_missing_flag_and_conflicts(self):
        for flag in (False, True):
            context = replace(self.options, include_personal_for_office=flag).context
            self.assertTrue(context.url_agrees("/api/cargos/archivos/1/download?scope=oficina&depe_id=45&master_id=10", 10))
            self.assertFalse(context.url_agrees(f"/x?include_personal={int(not flag)}", None))
            self.assertFalse(context.url_agrees("/x?master_id=99", 10))
            self.assertFalse(context.url_agrees("/x?depe_id=46", None))

    def test_transport_uses_explicit_query_and_json_boolean(self):
        client = SgdApiClient("https://sgd.invalid")
        self.addCleanup(client.session.close)
        for flag in (False, True):
            with patch.object(client, "_request", return_value={}) as request:
                client.documents(scope="oficina", depe_id=45, page=1, per_page=10, include_personal=flag)
                self.assertEqual(request.call_args.kwargs["params"]["include_personal"], int(flag))
                client.related_documents_batch([10], scope="oficina", depe_id=45, include_personal=flag)
                payload = request.call_args.kwargs["json"]
                self.assertIs(payload["include_personal"], flag)
                self.assertNotIn("context", payload)
            response = Mock(status_code=200, headers={"Content-Length": "3"})
            response.iter_content.return_value = [b"abc"]
            with patch.object(client, "_send_with_retries", return_value=response) as request:
                client.download_file(20, self.root / "test.pdf", scope="oficina", depe_id=45,
                                     master_id=10, include_personal=flag)
                self.assertEqual(request.call_args.kwargs["params"],
                                 dict(scope="oficina", depe_id=45, master_id=10, include_personal=int(flag)))
