"""Phase 2 Proof of Concept: retrieve one Desire iERP voucher and its attachments."""

from __future__ import annotations

import argparse
import json
import logging
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from config import load_config, setup_logging
from erp.erp_client import ERPError, erp_browser_session
from erp.fetch_attachments import download_voucher_attachments, sanitize_folder_name
from erp.fetch_vouchers import fetch_single_voucher_detail, filter_vouchers
from erp.login import login_to_erp

logger = logging.getLogger(__name__)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Phase 2 POC: Retrieve one Cash Payment voucher and its supporting documents."
    )
    parser.add_argument(
        "--voucher-id",
        help="Optional voucher UUID (e.g. 059c1eda-20c1-47d8-abff-86e4be05d8f2).",
    )
    parser.add_argument("--from-date", help="Filter Date (From) in dd-MMM-yyyy format, e.g. 26-Nov-2026.")
    parser.add_argument("--till-date", help="Filter Date (Till) in dd-MMM-yyyy format, e.g. 27-Nov-2026.")
    parser.add_argument("--voucher-no", help="Optional Voucher No filter, e.g. GPV/15072/26-27.")
    parser.add_argument(
        "--manual-login",
        action="store_true",
        help="Pause at Login.aspx so you can complete sign-in manually in the browser.",
    )
    parser.add_argument(
        "--inspect-dom",
        action="store_true",
        help="Save sanitized DOM element inventories to logs/ for selector verification.",
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    cfg = load_config()
    setup_logging(cfg.paths.logs_dir)

    logger.info("Starting Phase 2 Single-Voucher POC (%s)", cfg.erp)

    try:
        with erp_browser_session(cfg) as (_context, page):
            login_to_erp(
                page,
                cfg,
                manual_login=args.manual_login,
                inspect_dom=args.inspect_dom,
            )

            target_voucher_id = args.voucher_id
            if not target_voucher_id:
                summaries = filter_vouchers(
                    page,
                    cfg,
                    from_date=args.from_date,
                    till_date=args.till_date,
                    voucher_no=args.voucher_no,
                    inspect_dom=args.inspect_dom,
                )
                if not summaries:
                    logger.error("No vouchers matched the filter criteria.")
                    return 1
                target_voucher_id = summaries[0].voucher_id
                logger.info(
                    "Selected first matching voucher: %s (%s)",
                    summaries[0].voucher_no,
                    target_voucher_id,
                )

            voucher = fetch_single_voucher_detail(
                page,
                cfg,
                voucher_id=target_voucher_id,
                inspect_dom=args.inspect_dom,
            )
            attachments = download_voucher_attachments(
                page,
                cfg,
                voucher=voucher,
                inspect_dom=args.inspect_dom,
            )

            # Verify every downloaded attachment belongs to this exact voucher
            for att in attachments:
                if att.voucher_id != voucher.voucher_id:
                    raise ERPError(
                        f"Attachment voucher_id mismatch: expected {voucher.voucher_id}, got {att.voucher_id}"
                    )
                if not Path(att.local_path).exists():
                    raise ERPError(f"Downloaded attachment missing on disk: {att.local_path}")

            payload = voucher.to_dict()
            payload["attachments"] = [att.to_dict() for att in attachments]

            out_name = sanitize_folder_name(
                f"{voucher.voucher_no}_{voucher.voucher_id}" if voucher.voucher_no else voucher.voucher_id
            )
            out_path = cfg.paths.downloaded_vouchers_dir / f"{out_name}.json"
            out_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")

            print("\n========================================")
            print("PHASE 2 SINGLE-VOUCHER POC COMPLETE")
            print("========================================")
            print(f"Voucher No      : {voucher.voucher_no}")
            print(f"Voucher UUID    : {voucher.voucher_id}")
            print(f"Employee        : {voucher.employee_id} - {voucher.employee_name}")
            print(f"Project         : {voucher.project_name}")
            print(f"Line Items      : {len(voucher.line_items)}")
            print(f"Attachments     : {len(attachments)}")
            print(f"Saved JSON      : {out_path}")
            for att in attachments:
                print(
                    f"  - [{att.attachment_no}] {att.original_filename} "
                    f"({att.file_size_bytes} bytes, sha256={att.sha256_hash[:12]}...)"
                )
            print("========================================\n")
            return 0
    except ERPError as exc:
        logger.error("Phase 2 POC failed: %s", exc)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
