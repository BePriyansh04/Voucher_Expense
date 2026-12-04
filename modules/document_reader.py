"""Read PDF and image supporting documents with PyMuPDF + OCR fallback."""

from __future__ import annotations

import hashlib
import logging
import mimetypes
from dataclasses import dataclass
from pathlib import Path

from PIL import Image, UnidentifiedImageError

from modules.ocr_engine import run_ocr_on_image_bytes

logger = logging.getLogger(__name__)

SUPPORTED_IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".tif", ".tiff"}
SUPPORTED_PDF_EXTENSIONS = {".pdf"}
SUPPORTED_EXTENSIONS = SUPPORTED_IMAGE_EXTENSIONS | SUPPORTED_PDF_EXTENSIONS

_MIME_OVERRIDE = {
    ".pdf": "application/pdf",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
    ".bmp": "image/bmp",
    ".tif": "image/tiff",
    ".tiff": "image/tiff",
}


@dataclass
class DocumentContent:
    """Extracted document representation ready for Gemini and deterministic checks."""

    file_path: Path
    original_filename: str
    file_extension: str
    mime_type: str
    sha256_hash: str
    is_supported: bool
    is_readable: bool
    extracted_text: str = ""
    ocr_used: bool = False
    page_count: int = 0
    raw_bytes: bytes = b""
    error_message: str = ""


def _compute_bytes_sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def read_supporting_document(file_path: Path, original_filename: str = "") -> DocumentContent:
    """Read PDF or image supporting document without crashing on corrupt/unsupported files."""
    orig_name = original_filename or file_path.name
    ext = file_path.suffix.lower() or Path(orig_name).suffix.lower()
    mime_type = _MIME_OVERRIDE.get(ext) or mimetypes.guess_type(orig_name)[0] or "application/octet-stream"

    if not file_path.exists():
        return DocumentContent(
            file_path=file_path,
            original_filename=orig_name,
            file_extension=ext.lstrip("."),
            mime_type=mime_type,
            sha256_hash="",
            is_supported=ext in SUPPORTED_EXTENSIONS,
            is_readable=False,
            error_message=f"File not found: {file_path}",
        )

    raw_bytes = file_path.read_bytes()
    file_hash = _compute_bytes_sha256(raw_bytes)

    if len(raw_bytes) == 0:
        return DocumentContent(
            file_path=file_path,
            original_filename=orig_name,
            file_extension=ext.lstrip("."),
            mime_type=mime_type,
            sha256_hash=file_hash,
            is_supported=ext in SUPPORTED_EXTENSIONS,
            is_readable=False,
            error_message="Downloaded file is empty (0 bytes).",
        )

    if ext not in SUPPORTED_EXTENSIONS:
        return DocumentContent(
            file_path=file_path,
            original_filename=orig_name,
            file_extension=ext.lstrip("."),
            mime_type=mime_type,
            sha256_hash=file_hash,
            is_supported=False,
            is_readable=False,
            raw_bytes=raw_bytes,
            error_message=f"Unsupported file format: {ext or 'unknown'}",
        )

    if ext in SUPPORTED_IMAGE_EXTENSIONS:
        try:
            with Image.open(file_path) as img:
                img.verify()
        except (UnidentifiedImageError, OSError, ValueError) as exc:
            return DocumentContent(
                file_path=file_path,
                original_filename=orig_name,
                file_extension=ext.lstrip("."),
                mime_type=mime_type,
                sha256_hash=file_hash,
                is_supported=True,
                is_readable=False,
                raw_bytes=raw_bytes,
                error_message=f"Corrupt or unreadable image: {exc}",
            )

        ocr_res = run_ocr_on_image_bytes(raw_bytes)
        return DocumentContent(
            file_path=file_path,
            original_filename=orig_name,
            file_extension=ext.lstrip("."),
            mime_type=mime_type,
            sha256_hash=file_hash,
            is_supported=True,
            is_readable=True,
            extracted_text=ocr_res.text,
            ocr_used=ocr_res.success,
            page_count=1,
            raw_bytes=raw_bytes,
            error_message="" if ocr_res.success else ocr_res.error_message,
        )

    # PDF handling via PyMuPDF (fitz)
    try:
        import fitz  # PyMuPDF
    except ImportError:
        return DocumentContent(
            file_path=file_path,
            original_filename=orig_name,
            file_extension="pdf",
            mime_type="application/pdf",
            sha256_hash=file_hash,
            is_supported=True,
            is_readable=True,
            raw_bytes=raw_bytes,
            error_message="PyMuPDF (fitz) not installed; passing raw PDF bytes to Gemini.",
        )

    try:
        doc = fitz.open(stream=raw_bytes, filetype="pdf")
    except Exception as exc:
        return DocumentContent(
            file_path=file_path,
            original_filename=orig_name,
            file_extension="pdf",
            mime_type="application/pdf",
            sha256_hash=file_hash,
            is_supported=True,
            is_readable=False,
            raw_bytes=raw_bytes,
            error_message=f"Corrupt or unreadable PDF: {exc}",
        )

    try:
        page_texts: list[str] = []
        for page in doc:
            page_texts.append(page.get_text("text").strip())
        combined_text = "\n".join(t for t in page_texts if t).strip()
        ocr_used = False

        # Scanned PDF fallback: render pages when embedded text is minimal
        if len(combined_text) < 40 and len(doc) > 0:
            ocr_chunks: list[str] = []
            for page in doc[:5]:
                pix = page.get_pixmap(dpi=180)
                ocr_res = run_ocr_on_image_bytes(pix.tobytes("png"))
                if ocr_res.success and ocr_res.text:
                    ocr_chunks.append(ocr_res.text)
                    ocr_used = True
            if ocr_chunks:
                combined_text = "\n".join(ocr_chunks).strip()

        return DocumentContent(
            file_path=file_path,
            original_filename=orig_name,
            file_extension="pdf",
            mime_type="application/pdf",
            sha256_hash=file_hash,
            is_supported=True,
            is_readable=True,
            extracted_text=combined_text,
            ocr_used=ocr_used,
            page_count=len(doc),
            raw_bytes=raw_bytes,
        )
    finally:
        doc.close()
