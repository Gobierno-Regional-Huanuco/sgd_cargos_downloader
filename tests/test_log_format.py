import unittest

from cargos_downloader.log_format import format_log


class LogFormatTests(unittest.TestCase):
    def test_levels_do_not_confuse_local_absence_or_zero_errors(self):
        cases = [
            ("En lote: archivo 1; motivo: archivo ausente en la carpeta local", "INFO"),
            ("Lote procesado: 10 resultados; errores: 0", "INFO"),
            ("Error archivo 1: not_found_or_forbidden", "ERROR"),
            ("Cancelacion solicitada.", "AVISO"),
            ("Descarga de archivos cancelada; se conserva el avance local.", "AVISO"),
            ("Reintentando archivo 1: read_error.", "AVISO"),
            ("No se pudo guardar el diagnostico del lote", "AVISO"),
            ("Descargado archivo 1.", "OK"),
        ]
        for message, level in cases:
            with self.subTest(message=message):
                self.assertTrue(format_log(message, dark=True)[0].startswith(f"[{level}]"))

    def test_plain_log_and_html_escape_and_theme(self):
        message = 'Error archivo <b> & "nombre"'
        plain, dark = format_log(message, dark=True)
        _, light = format_log(message, dark=False)
        self.assertEqual(plain, '[ERROR] ' + message)
        self.assertIn('&lt;b&gt;', dark)
        self.assertIn('&amp;', dark)
        self.assertNotIn('<b>', dark)
        self.assertNotEqual(dark, light)
        self.assertTrue(format_log("Archivos finalizados. errores: 2", dark=True,
                                   level="AVISO")[0].startswith("[AVISO]"))
