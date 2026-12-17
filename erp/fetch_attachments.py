"""Retrieve and verify supporting document attachments from ViewUploadedFiles.aspx."""

from __future__ import annotations

import hashlib
import logging
import re
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from bs4 import BeautifulSoup

from config import AppConfig
from erp.erp_client import (
    ERPNavigationError,
    capture_dom_inventory,
    find_first_visible_locator,
    read_stable_content,
)
from erp.fetch_vouchers import VoucherRecord
from modules.archive_reader import extract_documents, is_archive
from modules.document_reader import SUPPORTED_EXTENSIONS

logger = logging.getLogger(__name__)

_POSTBACK_RE = re.compile(r"__doPostBack\('([^']+)','([^']*)'\)")


@dataclass
class AttachmentMetadata:
    """Row metadata parsed from the ViewUploadedFiles.aspx Uploaded Files grid."""

    attachment_no: str
    original_filename: str
    uploaded_on: str = ""
    uploaded_by: str = ""
    postback_target: str = ""
    postback_argument: str = ""
    row_index: int = 0


@dataclass
class DownloadedAttachment:
    """Downloaded supporting document linked to its exact voucher UUID and number."""

    voucher_id: str
    voucher_no: str
    attachment_no: str
    original_filename: str
    saved_filename: str
    local_path: str
    file_extension: str
    file_size_bytes: int
    sha256_hash: str
    uploaded_on: str = ""
    uploaded_by: str = ""

    def to_dict(self) -> dict[str, Any]:
        """Serialize attachment metadata to a plain dictionary."""
        return asdict(self)


def sanitize_filename(filename: str) -> str:
    """Convert an ERP filename into a safe Windows filename while preserving extension."""
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", filename).strip()
    cleaned = re.sub(r"\s+", " ", cleaned)
    return cleaned or "attachment.bin"


def sanitize_folder_name(name: str) -> str:
    """Convert voucher number/ID into a safe directory name."""
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f/]', "_", name).strip()
    return cleaned or "unknown_voucher"


def compute_sha256(file_path: Path) -> str:
    """Compute SHA-256 hex digest of a downloaded file."""
    digest = hashlib.sha256()
    with file_path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def parse_uploaded_files_html(html: str) -> list[AttachmentMetadata]:
    """Parse the Uploaded Files table on ViewUploadedFiles.aspx."""
    soup = BeautifulSoup(html, "lxml")
    attachments: list[AttachmentMetadata] = []

    target_table = soup.find("table", id=re.compile(r"gvMain", re.IGNORECASE))
    if target_table is None:
        for table in soup.find_all("table"):
            header_row = table.find("tr")
            if header_row is None:
                continue
            headers = {
                re.sub(r"\s+", " ", cell.get_text()).strip().lower()
                for cell in header_row.find_all(["th", "td"])
            }
            if {"no.", "file name"}.issubset(headers):
                target_table = table
                break

    if target_table is None:
        return attachments

    rows = target_table.find_all("tr")
    if len(rows) <= 1:
        return attachments

    header_cells = [
        re.sub(r"\s+", " ", cell.get_text()).strip().lower()
        for cell in rows[0].find_all(["th", "td"])
    ]
    col_map = {name: idx for idx, name in enumerate(header_cells)}

    for row_idx, row in enumerate(rows[1:], start=1):
        cells = row.find_all("td")
        if len(cells) < 2:
            continue

        def text_at(col: str, fallback_idx: int) -> str:
            idx = col_map.get(col, fallback_idx)
            if 0 <= idx < len(cells):
                return re.sub(r"\s+", " ", cells[idx].get_text()).strip()
            return ""

        att_no = text_at("no.", 0)
        if not att_no or not att_no.isdigit():
            continue

        orig_name = text_at("file name", 1)
        uploaded_on = text_at("uploaded on", 3)
        uploaded_by = text_at("uploaded by", 4)

        # Capture BOTH halves of __doPostBack('target','argument').
        # ASP.NET GridViews commonly emit __doPostBack('gvMain','Select$0'),
        # __doPostBack('gvMain','Select$1') ... where the TARGET is identical on
        # every row and only the ARGUMENT differs. Matching on the target alone
        # selects row 1 every time, which silently downloads the first file once
        # per row -- every attachment after the first is then a mislabelled copy.
        postback_target = ""
        postback_argument = ""
        for anchor in row.find_all("a", href=True):
            match = _POSTBACK_RE.search(anchor["href"])
            if match:
                # Prefer the File Name / View link rather than Remove
                if "remove" not in anchor.get_text("", strip=True).lower():
                    postback_target = match.group(1)
                    postback_argument = match.group(2)
                    break

        attachments.append(
            AttachmentMetadata(
                attachment_no=att_no,
                original_filename=orig_name,
                uploaded_on=uploaded_on,
                uploaded_by=uploaded_by,
                postback_target=postback_target,
                postback_argument=postback_argument,
                row_index=row_idx,
            )
        )

    return attachments


def download_voucher_attachments(
    page: Any,
    cfg: AppConfig,
    voucher: VoucherRecord,
    inspect_dom: bool = False,
) -> list[DownloadedAttachment]:
    """Download every supporting document attached to a single voucher."""
    doc_page, popup = _open_uploaded_files_page(page, cfg, voucher, inspect_dom=inspect_dom)
    try:
        metadata_list = parse_uploaded_files_html(read_stable_content(doc_page))
        if not metadata_list:
            logger.info(
                "No uploaded attachments found for voucher %s",
                voucher.voucher_no or voucher.voucher_id,
            )
            return []
        return _download_from_uploaded_files_page(doc_page, cfg, voucher, metadata_list)
    finally:
        if popup is not None:
            try:
                popup.close()
            except Exception:
                logger.debug("Supporting-documents popup already closed.")


def _open_uploaded_files_page(
    page: Any,
    cfg: AppConfig,
    voucher: VoucherRecord,
    inspect_dom: bool = False,
) -> tuple[Any, Any]:
    """Open a voucher's Uploaded Files list and return (page_to_read, popup_or_None).

    The supporting documents are NOT reachable by URL alone: ViewUploadedFiles.aspx
    takes a second query parameter beyond recordId, and iERP opens it in a popup
    window from the paperclip icon beside "Attach document here :" at the foot of
    the voucher detail page. Clicking that icon is therefore the reliable route,
    and it is the one shown in the walkthrough recording.

    Note the page name: ViewUpload**ed**Files.aspx. Requesting ViewUploadFiles.aspx
    returns "The resource cannot be found."
    """
    # voucher.source_url is the URL iERP itself served, so it already carries the
    # correct module path segment. Only fall back to settings if it is missing.
    detail_url = voucher.source_url or (
        f"{cfg.erp.cash_pay_voucher_detail_url}?CashPayVoucherId={voucher.voucher_id}"
    )
    # Normally the browser is already on this voucher's page (opened to read its
    # header a moment ago), so no second page load is needed.
    if voucher.voucher_id and voucher.voucher_id.lower() not in page.url.lower():
        logger.info("Opening voucher detail page for attachments: %s", detail_url)
        page.goto(detail_url, wait_until="networkidle")

    if "Login.aspx" in page.url:
        raise ERPNavigationError("Session expired while opening the voucher detail page.")

    # The voucher page has TWO icons side by side beside "Attach document here":
    #   hlFileUpload          -> ItmFileUpload.aspx      (upload a NEW file)
    #   hlViewUploadedFiles   -> ViewUploadedFiles.aspx  (list EXISTING files)
    # Only the second one is what we want. Ordering matters here: a generic
    # "first link after the label" match lands on the upload icon instead.
    paperclip = find_first_visible_locator(
        page,
        [
            "a[id$='hlViewUploadedFiles']",
            "a[href*='ViewUploadedFiles' i]",
            "a[onclick*='ViewUploadedFiles' i]",
            "img[src*='view' i]",
            "xpath=//*[contains(normalize-space(.), 'Attach document here')]"
            "/following::a[2]",
        ],
        timeout_ms=6000,
    )
    if paperclip is None:
        dump = capture_dom_inventory(
            page, f"attach_icon_missing_{voucher.voucher_id}", cfg.paths.logs_dir
        )
        raise ERPNavigationError(
            "Could not find the paperclip icon beside 'Attach document here :' on voucher "
            f"{voucher.voucher_no or voucher.voucher_id}. Inspect {dump}."
        )

    popup = None
    try:
        with page.context.expect_page(timeout=cfg.erp.navigation_timeout_ms) as popup_info:
            paperclip.click()
        popup = popup_info.value
        popup.wait_for_load_state("networkidle")
        doc_page = popup
        logger.info("Supporting documents popup opened: %s", popup.url)
    except Exception:
        # Some iERP builds render the file list inline instead of in a popup.
        logger.info("No popup opened; reading the Uploaded Files list inline.")
        page.wait_for_load_state("networkidle")
        doc_page = page

    if inspect_dom:
        capture_dom_inventory(
            doc_page, f"uploaded_files_{voucher.voucher_id}", cfg.paths.logs_dir
        )

    return doc_page, popup


_MAGIC_SIGNATURES: list[tuple[bytes, str]] = [
    (b"%PDF-", ".pdf"),
    (b"\xff\xd8\xff", ".jpg"),
    (b"\x89PNG\r\n\x1a\n", ".png"),
    (b"GIF87a", ".gif"),
    (b"GIF89a", ".gif"),
    (b"PK\x03\x04", ".zip"),  # also xlsx/docx containers
    (b"\xd0\xcf\x11\xe0", ".doc"),  # legacy OLE: .doc/.xls
]


def _sniff_extension(path: Path) -> str:
    """Return the real file extension from magic bytes, or '' if unrecognised."""
    try:
        with path.open("rb") as fh:
            head = fh.read(8)
    except OSError:
        return ""
    for signature, ext in _MAGIC_SIGNATURES:
        if head.startswith(signature):
            # Treat .jpeg and .jpg as the same thing, so a correctly named
            # .jpeg file is not renamed for no reason.
            if ext == ".jpg" and path.suffix.lower() in {".jpg", ".jpeg"}:
                return path.suffix.lower()
            if ext == ".zip" and path.suffix.lower() in {".xlsx", ".docx", ".pptx", ".zip"}:
                return path.suffix.lower()
            if ext == ".doc" and path.suffix.lower() in {".doc", ".xls", ".ppt"}:
                return path.suffix.lower()
            return ext
    return ""


def _locate_attachment_trigger(page: Any, meta: Any) -> Any | None:
    """Find the exact link that downloads THIS row's file.

    Strategies in order of precision:
      1. The full __doPostBack('target','argument') call -- unique per row even
         when the target is shared across rows.
      2. The target alone, but only when it is genuinely unique on the page.
      3. The row carrying this attachment number, then its first link.
    """
    # 1. Exact postback call.
    if meta.postback_target and meta.postback_argument:
        call = f"__doPostBack('{meta.postback_target}','{meta.postback_argument}')"
        exact = page.locator(f'a[href*="{call}"]')
        try:
            if exact.count() == 1:
                return exact.first
        except Exception:
            pass

    # 2. Target alone -- safe only if it identifies a single link.
    if meta.postback_target:
        by_target = page.locator(f'a[href*="{meta.postback_target}"]')
        try:
            if by_target.count() == 1:
                return by_target.first
        except Exception:
            pass

    # 3. Row-scoped lookup: find the row whose first cell is this attachment
    #    number, then take its file link (skipping Remove).
    row = page.locator(
        f"xpath=//tr[td[1][normalize-space(.)='{meta.attachment_no}']]"
    ).first
    try:
        if row.count() > 0:
            links = row.locator("a")
            for i in range(links.count()):
                link = links.nth(i)
                if "remove" not in (link.inner_text() or "").strip().lower():
                    return link
    except Exception:
        pass

    return None


def _download_from_uploaded_files_page(
    page: Any,
    cfg: AppConfig,
    voucher: VoucherRecord,
    metadata_list: list[Any],
) -> list[DownloadedAttachment]:
    """Click through each row of the Uploaded Files grid and save the file."""
    folder_label = sanitize_folder_name(
        f"{voucher.voucher_no}_{voucher.voucher_id}" if voucher.voucher_no else voucher.voucher_id
    )
    target_dir = cfg.paths.supporting_documents_dir / folder_label
    target_dir.mkdir(parents=True, exist_ok=True)

    downloaded: list[DownloadedAttachment] = []
    for meta in metadata_list:
        safe_orig = sanitize_filename(meta.original_filename)
        saved_name = f"{meta.attachment_no}_{safe_orig}"
        dest_path = target_dir / saved_name

        trigger = _locate_attachment_trigger(page, meta)
        if trigger is None:
            logger.warning(
                "Could not locate a download link for attachment #%s (%s) on voucher %s; skipping.",
                meta.attachment_no,
                meta.original_filename,
                voucher.voucher_no or voucher.voucher_id,
            )
            continue

        try:
            with page.expect_download(timeout=cfg.erp.download_timeout_ms) as download_info:
                trigger.click()
            download = download_info.value
        except Exception as exc:
            logger.warning(
                "Could not download attachment #%s (%s) for voucher %s: %s",
                meta.attachment_no,
                meta.original_filename,
                voucher.voucher_no or voucher.voucher_id,
                exc,
            )
            continue
        download.save_as(str(dest_path))

        # Preserve extension from original filename, falling back to suggested filename
        ext = Path(safe_orig).suffix.lower() or Path(download.suggested_filename).suffix.lower()
        if not dest_path.suffix and ext:
            renamed = dest_path.with_suffix(ext)
            dest_path.replace(renamed)
            dest_path = renamed
            saved_name = dest_path.name

        file_hash = compute_sha256(dest_path)
        size_bytes = dest_path.stat().st_size

        # Correct the extension from the file's real magic bytes. iERP sometimes
        # stores a PDF under a .jpeg name; trusting the name makes the document
        # reader fail with a misleading "corrupt image" error.
        true_ext = _sniff_extension(dest_path)
        if true_ext and true_ext != dest_path.suffix.lower():
            logger.info(
                "Attachment #%s is actually %s despite the name %r; saving with the real extension.",
                meta.attachment_no,
                true_ext,
                meta.original_filename,
            )
            corrected = dest_path.with_suffix(true_ext)
            dest_path.replace(corrected)
            dest_path = corrected
            saved_name = dest_path.name
            ext = true_ext

        # Guard against the row-targeting bug ever returning silently: two rows
        # of the same voucher must never yield byte-identical files.
        clash = next((d for d in downloaded if d.sha256_hash == file_hash), None)
        if clash is not None:
            same_name = clash.original_filename == meta.original_filename
            if same_name:
                # Same bytes AND same filename: the user genuinely uploaded the
                # file twice in iERP. Not a bug, and not extra evidence either --
                # skip the redundant copy and carry on.
                logger.info(
                    "Attachment #%s (%s) is the same file as #%s, uploaded twice in iERP. "
                    "Keeping one copy.",
                    meta.attachment_no,
                    meta.original_filename,
                    clash.attachment_no,
                )
            else:
                # Same bytes but DIFFERENT filenames means the row link resolved
                # to the wrong row -- the bug this guard exists to catch.
                logger.error(
                    "Attachment #%s (%s) is byte-identical to #%s (%s) but has a different "
                    "name. The download link for this row resolved to the wrong row -- "
                    "treating it as NOT retrieved rather than reporting a duplicate as evidence.",
                    meta.attachment_no,
                    meta.original_filename,
                    clash.attachment_no,
                    clash.original_filename,
                )
            dest_path.unlink(missing_ok=True)
            continue

        if is_archive(meta.original_filename):
            # A zip is not evidence; what is inside it is. Unpacked here so each
            # bill goes through the run as an ordinary attachment - read, matched
            # against the expense head, and named in the report. Before this, a
            # voucher whose bills arrived zipped was reported as having none.
            members = extract_documents(
                dest_path,
                dest_path.parent,
                keep_suffixes=SUPPORTED_EXTENSIONS,
                prefix=f"{dest_path.stem}_",
            )
            if members:
                for member_no, member in enumerate(members, start=1):
                    downloaded.append(DownloadedAttachment(
                        voucher_id=voucher.voucher_id,
                        voucher_no=voucher.voucher_no,
                        attachment_no=f"{meta.attachment_no}.{member_no}",
                        original_filename=f"{meta.original_filename} > {member.name}",
                        saved_filename=member.path.name,
                        local_path=str(member.path),
                        file_extension=member.path.suffix.lstrip("."),
                        file_size_bytes=member.size_bytes,
                        sha256_hash=compute_sha256(member.path),
                        uploaded_on=meta.uploaded_on,
                        uploaded_by=meta.uploaded_by,
                    ))
                logger.info("Attachment #%s (%s) is an archive holding %d document(s).",
                            meta.attachment_no, meta.original_filename, len(members))
                continue
            logger.warning("Attachment #%s (%s) is an archive with nothing readable inside; "
                           "keeping it as it is.", meta.attachment_no, meta.original_filename)

        record = DownloadedAttachment(
            voucher_id=voucher.voucher_id,
            voucher_no=voucher.voucher_no,
            attachment_no=meta.attachment_no,
            original_filename=meta.original_filename,
            saved_filename=saved_name,
            local_path=str(dest_path),
            file_extension=ext.lstrip("."),
            file_size_bytes=size_bytes,
            sha256_hash=file_hash,
            uploaded_on=meta.uploaded_on,
            uploaded_by=meta.uploaded_by,
        )
        downloaded.append(record)
        logger.info(
            "Downloaded attachment #%s (%s) -> %s [%d bytes, sha256=%s...]",
            meta.attachment_no,
            meta.original_filename,
            dest_path,
            size_bytes,
            file_hash[:12],
        )

    return downloaded
