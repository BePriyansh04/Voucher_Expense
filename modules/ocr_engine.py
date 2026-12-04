"""OCR engine wrapper using Pillow and pytesseract with graceful fallback."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path

from PIL import Image, ImageOps

logger = logging.getLogger(__name__)


@dataclass
class OCRResult:
    """Outcome of running OCR on an image or rendered PDF page."""

    text: str
    success: bool
    engine: str = "tesseract"
    error_message: str = ""


def run_ocr_on_image_bytes(image_bytes: bytes) -> OCRResult:
    """Extract text from raw image bytes via pytesseract if installed and available."""
    try:
        import pytesseract
    except ImportError:
        return OCRResult(
            text="",
            success=False,
            error_message="pytesseract package is not installed; skipping local OCR.",
        )

    try:
        with Image.open(BytesIO(image_bytes)) as img:
            gray = ImageOps.grayscale(img)
            if gray.width < 1000:
                scale = 2
                gray = gray.resize((gray.width * scale, gray.height * scale))
            extracted = pytesseract.image_to_string(gray)
            return OCRResult(text=extracted.strip(), success=True)
    except Exception as exc:
        logger.warning("OCR failed: %s", exc)
        return OCRResult(text="", success=False, error_message=str(exc))


def run_ocr_on_file(file_path: Path) -> OCRResult:
    """Run OCR directly on an image file path."""
    try:
        return run_ocr_on_image_bytes(file_path.read_bytes())
    except Exception as exc:
        return OCRResult(text="", success=False, error_message=str(exc))
