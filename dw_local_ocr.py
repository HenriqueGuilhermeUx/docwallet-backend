"""Optional local image OCR. No remote provider, credentials or document upload."""

import io
import os
import re
import shutil
import subprocess
from decimal import Decimal, InvalidOperation
from pathlib import Path

MAX_BYTES = 12 * 1024 * 1024
MAX_PIXELS = 12_000_000
MAX_SIDE = 6000
MAX_TEXT = 100_000
IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".webp", ".tif", ".tiff"}


def is_image(document):
    return str(document.file_type or "").lower().startswith("image/") or Path(document.file_path).suffix.lower() in IMAGE_SUFFIXES


def enabled():
    return os.environ.get("DOCUMENT_INTELLIGENCE_LOCAL_OCR", "false").lower() == "true"


def ocr_status():
    """Diagnóstico sem efeito colateral: flag, binário e Pillow presentes?

    Nunca levanta: boot e health-check não podem quebrar por falta de OCR.
    """
    binary = shutil.which("tesseract")
    try:
        import PIL  # noqa: F401
        pillow = True
    except Exception:
        pillow = False
    return {
        "enabled": enabled(),
        "tesseract": bool(binary),
        "pillow": pillow,
        "ready": bool(enabled() and binary and pillow),
        "languages": "por+eng",
    }


def extract_image_text(path):
    if not enabled():
        return ""
    binary = shutil.which("tesseract")
    if not binary:
        return ""
    try:
        from PIL import Image, ImageOps
        p = Path(path)
        if not p.is_file() or p.stat().st_size > MAX_BYTES:
            return ""
        with Image.open(p) as image:
            if image.format not in {"PNG", "JPEG", "WEBP", "TIFF"}:
                return ""
            width, height = image.size
            if width * height > MAX_PIXELS or max(width, height) > MAX_SIDE:
                return ""
            if getattr(image, "n_frames", 1) != 1:
                return ""
            safe = ImageOps.exif_transpose(image).convert("RGB")
            safe.thumbnail((3200, 3200))
            payload = io.BytesIO()
            safe.save(payload, format="PNG")
        # Do not inherit API keys, database credentials, or the service environment.
        env = {"PATH": os.defpath, "LANG": "C.UTF-8", "OMP_THREAD_LIMIT": "1"}
        result = subprocess.run(
            [binary, "stdin", "stdout", "-l", "por+eng", "--psm", "6"],
            input=payload.getvalue(), stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            timeout=12, check=True, env=env,
        )
        return result.stdout[:MAX_TEXT].decode("utf-8", errors="replace").strip()
    except Exception:
        # Invalid image, absent language pack, timeout, or other OCR failure:
        # the original document remains available for manual review.
        return ""


def explicit_brl_total(raw_text):
    """Only an unambiguous, labeled total in BRL notation is a candidate."""
    matches = set()
    for line in str(raw_text or "").splitlines():
        m = re.fullmatch(
            r"\s*(?:valor\s+total(?:\s+a\s+pagar)?|total\s+a\s+pagar|total\s+geral|total)"
            r"\s*[:=\-]?\s*(?:R\$\s*)?(\d{1,3}(?:\.\d{3})*,\d{2}|\d+,\d{2})\s*",
            line, flags=re.I,
        )
        if not m:
            continue
        try:
            amount = Decimal(m.group(1).replace(".", "").replace(",", "."))
            if Decimal("0") < amount <= Decimal("100000000"):
                matches.add(amount)
        except InvalidOperation:
            continue
    return format(matches.pop(), ".2f") if len(matches) == 1 else None
