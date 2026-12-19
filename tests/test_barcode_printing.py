import os
import re
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import backend
import barcodes_pdf


class BarcodePrintingTests(unittest.TestCase):
    def test_saved_label_geometry_and_pdf_orientation(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            with (patch.object(backend, "BASE_DIR", base),
                  patch.object(barcodes_pdf.tempfile, "gettempdir", return_value=directory)):
                defaults = backend.get_barcode_printer_config()
                self.assertEqual((defaults["barcode_label_width_cm"], defaults["barcode_label_height_cm"],
                                  defaults["barcode_label_rotation"]), (5.9, 2.7, 0))
                backend.set_barcode_printer_config("Test label printer", width_cm=5.5, height_cm=3.2, rotation=90)
                backend.set_barcode_printer_config("Test label printer")
                saved = backend.get_barcode_printer_config()
                self.assertEqual((saved["barcode_label_width_cm"], saved["barcode_label_height_cm"],
                                  saved["barcode_label_rotation"]), (5.5, 3.2, 90))
                with self.assertRaises(ValueError):
                    backend.set_barcode_printer_config("Test label printer", width_cm="invalid")
                self.assertEqual(backend.get_barcode_printer_config(), saved)
                labels = [{"name": "Test jacket", "price": 30, "barcode": "4006381333931", "qty": 2}]
                with patch.object(backend, "_sumatra_print_pdf", return_value=True) as print_pdf:
                    self.assertTrue(backend.print_configured_barcodes(labels))
                    printer, filename = print_pdf.call_args.args
                    self.assertEqual(printer, "Test label printer")
                    self.assertIsNone(print_pdf.call_args.kwargs["orientation"])
                data = Path(filename).read_bytes()
                sizes = re.findall(rb"/MediaBox\s*\[\s*0\s+0\s+([\d.]+)\s+([\d.]+)\s*\]", data)
                self.assertEqual(len(sizes), 2)
                for width, height in sizes:
                    self.assertAlmostEqual(float(width) / barcodes_pdf.cm, 3.2, places=3)
                    self.assertAlmostEqual(float(height) / barcodes_pdf.cm, 5.5, places=3)
                other = barcodes_pdf.make_labels_pdf(labels)
                self.assertNotEqual(other, Path(filename))

    @unittest.skipUnless(os.name == "nt", "Windows printer commands")
    def test_label_print_does_not_force_landscape_and_receipt_keeps_portrait(self):
        with tempfile.TemporaryDirectory() as directory:
            pdf = Path(directory) / "test.pdf"
            pdf.touch()
            with (patch.object(backend, "_sumatra_path", return_value="SumatraPDF.exe"),
                  patch.object(backend.subprocess, "Popen") as process):
                self.assertTrue(backend._sumatra_print_pdf("Label printer", str(pdf), orientation=None))
                self.assertIn("noscale,disable-auto-rotation", process.call_args.args[0])
                self.assertTrue(backend._sumatra_print_pdf("Receipt printer", str(pdf)))
                self.assertIn("noscale,portrait", process.call_args.args[0])
                self.assertTrue(backend.open_barcode_printer_preferences("Label printer"))
                self.assertEqual(process.call_args.args[0], ["rundll32.exe", "printui.dll,PrintUIEntry", "/e", "/n", "Label printer"])

    @unittest.skipUnless(os.name == "nt", "Windows printer driver validation")
    def test_apply_size_validates_driver_before_saving_user_preferences(self):
        import win32print

        previous = SimpleNamespace(PaperSize=256, PaperWidth=787, PaperLength=1016, Orientation=1, Fields=0)
        desired = SimpleNamespace(PaperSize=256, PaperWidth=787, PaperLength=1016, Orientation=1, Fields=0)
        with (patch.object(win32print, "OpenPrinter", return_value=123),
              patch.object(win32print, "ClosePrinter"),
              patch.object(win32print, "GetPrinter", side_effect=[{"pDevMode": previous}, {"pDevMode": desired}, {"pDevMode": desired}]),
              patch.object(win32print, "DocumentProperties", return_value=1),
              patch.object(win32print, "SetPrinter") as write):
            ok, _ = backend.apply_barcode_printer_paper_size("Test printer", 5.9, 2.7)
            self.assertTrue(ok)
            self.assertEqual((desired.PaperWidth, desired.PaperLength, desired.Orientation), (590, 270, 1))
            write.assert_called_once_with(123, 9, {"pDevMode": desired}, 0)
        with (patch.object(win32print, "OpenPrinter", return_value=123),
              patch.object(win32print, "ClosePrinter"),
              patch.object(win32print, "GetPrinter", return_value={"pDevMode": desired}),
              patch.object(win32print, "DocumentProperties", return_value=-1),
              patch.object(win32print, "SetPrinter") as write):
            ok, _ = backend.apply_barcode_printer_paper_size("Test printer", 5.5, 3.2, 90)
            self.assertFalse(ok)
            write.assert_not_called()
