"""Tests for document_reader and ai_verifier error handling."""

from __future__ import annotations

from pathlib import Path
from PIL import Image

from config import load_config
from database.database import VoucherDatabase
from erp.fetch_attachments import DownloadedAttachment
from modules.ai_verifier import analyze_voucher_attachments
from modules.document_reader import read_supporting_document


def test_read_valid_image_and_corrupt_image(tmp_path: Path) -> None:
    valid_img = tmp_path / "receipt.png"
    Image.new("RGB", (200, 100), color="white").save(valid_img)

    doc_ok = read_supporting_document(valid_img)
    assert doc_ok.is_supported is True
    assert doc_ok.is_readable is True
    assert len(doc_ok.sha256_hash) == 64

    corrupt_img = tmp_path / "broken.jpg"
    corrupt_img.write_bytes(b"not-a-valid-jpeg")
    doc_bad = read_supporting_document(corrupt_img)
    assert doc_bad.is_supported is True
    assert doc_bad.is_readable is False
    assert "Corrupt" in doc_bad.error_message


def test_read_unsupported_extension(tmp_path: Path) -> None:
    exe_file = tmp_path / "archive.zip"
    exe_file.write_bytes(b"PK\x03\x04dummy")
    doc = read_supporting_document(exe_file)
    assert doc.is_supported is False
    assert doc.is_readable is False
    assert "Unsupported file format" in doc.error_message


def test_ai_verifier_preserves_multiple_attachments_when_gemini_disabled(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("STORAGE_DIR", str(tmp_path))
    cfg = load_config()
    db = VoucherDatabase(tmp_path / "ai_test.db")

    img1 = tmp_path / "bill.png"
    img2 = tmp_path / "upi.jpg"
    Image.new("RGB", (120, 120), color="white").save(img1)
    Image.new("RGB", (120, 120), color="white").save(img2)

    atts = [
        DownloadedAttachment(
            voucher_id="vid-att-1",
            voucher_no="GPV/99/26-27",
            attachment_no="1",
            original_filename="bill.png",
            saved_filename="1_bill.png",
            local_path=str(img1),
            file_extension="png",
            file_size_bytes=img1.stat().st_size,
            sha256_hash="hash1",
        ),
        DownloadedAttachment(
            voucher_id="vid-att-1",
            voucher_no="GPV/99/26-27",
            attachment_no="2",
            original_filename="upi.jpg",
            saved_filename="2_upi.jpg",
            local_path=str(img2),
            file_extension="jpg",
            file_size_bytes=img2.stat().st_size,
            sha256_hash="hash2",
        ),
    ]

    bundle = analyze_voucher_attachments(
        cfg=cfg,
        db=db,
        voucher_id="vid-att-1",
        voucher_no="GPV/99/26-27",
        downloaded_attachments=atts,
    )
    assert len(bundle.attachments) == 2
    assert bundle.attachments[0].original_filename == "bill.png"
    assert bundle.attachments[1].original_filename == "upi.jpg"
    assert bundle.attachments[0].gemini_status == "DISABLED"
