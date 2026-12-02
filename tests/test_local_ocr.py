import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from PIL import Image, ImageDraw, ImageFont

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from dw_local_ocr import explicit_brl_total, extract_image_text, MAX_BYTES


class LocalReceiptOcrTest(unittest.TestCase):
    def test_amount_candidates(self):
        self.assertEqual(explicit_brl_total("SUBTOTAL 20,00\nTOTAL A PAGAR R$ 19,90\nTROCO 0,10"), "19.90")
        self.assertEqual(explicit_brl_total("VALOR TOTAL: 1.234,56\nTOTAL 1.234,56"), "1234.56")
        self.assertIsNone(explicit_brl_total("SUBTOTAL 10,00\nTROCO 5,00"))
        self.assertIsNone(explicit_brl_total("TOTAL 10,00\nTOTAL GERAL 12,00"))
        self.assertIsNone(explicit_brl_total("TOTAL 0,00"))
        self.assertIsNone(explicit_brl_total("TOTAL USD 10,00"))

    def test_disabled_and_missing_binary(self):
        with patch.dict(os.environ, {"DOCUMENT_INTELLIGENCE_LOCAL_OCR": "false"}), patch("dw_local_ocr.subprocess.run") as run:
            self.assertEqual(extract_image_text("/nonexistent"), "")
            run.assert_not_called()
        with patch.dict(os.environ, {"DOCUMENT_INTELLIGENCE_LOCAL_OCR": "true"}), patch("dw_local_ocr.shutil.which", return_value=None):
            self.assertEqual(extract_image_text("/nonexistent"), "")

    def test_untrusted_input_and_timeout(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            invalid = root / "invalid.png"
            invalid.write_bytes(b"not an image")
            large = root / "too-big.png"
            with large.open("wb") as out:
                out.truncate(MAX_BYTES + 1)
            valid = root / "synthetic.png"
            Image.new("RGB", (300, 100), "white").save(valid)
            with patch.dict(os.environ, {"DOCUMENT_INTELLIGENCE_LOCAL_OCR": "true", "JWT_SECRET": "synthetic-key"}), patch("dw_local_ocr.shutil.which", return_value="/usr/bin/tesseract"), patch("dw_local_ocr.subprocess.run") as run:
                self.assertEqual(extract_image_text(invalid), "")
                self.assertEqual(extract_image_text(large), "")
                run.assert_not_called()
                run.side_effect = subprocess.TimeoutExpired("tesseract", 12)
                self.assertEqual(extract_image_text(valid), "")
                self.assertEqual(run.call_args.kwargs["timeout"], 12)
                self.assertNotIn("JWT_SECRET", run.call_args.kwargs["env"])
                self.assertTrue(run.call_args.kwargs["input"].startswith(b"\x89PNG"))

    @unittest.skipUnless(os.environ.get("DW_REAL_OCR_TEST") == "true", "real OCR engine CI job only")
    def test_actual_ocr_synthetic_receipt(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "receipt.png"
            image = Image.new("RGB", (900, 360), "white")
            font = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf", 48)
            draw = ImageDraw.Draw(image)
            draw.multiline_text((30, 30), "RECIBO TESTE\nSUBTOTAL 20,00\nTOTAL A PAGAR 19,90\nTROCO 0,10", fill="black", font=font, spacing=15)
            image.save(path)
            with patch.dict(os.environ, {"DOCUMENT_INTELLIGENCE_LOCAL_OCR": "true"}):
                extracted = extract_image_text(path)
                self.assertIn("RECIBO", extracted.upper())
                self.assertEqual(explicit_brl_total(extracted), "19.90")


if __name__ == "__main__":
    unittest.main()
