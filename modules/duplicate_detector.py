"""Duplicate claim detection distinguishing confirmed vs. potential duplicates."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from modules.ai_verifier import VoucherEvidenceBundle
from modules.data_processor import NormalizedVoucherLine


def _norm_token(value: str | None) -> str:
    if not value:
        return ""
    return re.sub(r"[^a-z0-9]+", "", value.lower())


@dataclass
class DuplicateCheckResult:
    """Result of duplicate claim analysis for a voucher line item."""

    status: str  # PASS, CONFIRMED_DUPLICATE, POTENTIAL_DUPLICATE
    issues: list[str] = field(default_factory=list)
    uncertainties: list[str] = field(default_factory=list)


def check_duplicates(
    line: NormalizedVoucherLine,
    evidence: VoucherEvidenceBundle,
    historical_claims: list[dict[str, Any]],
    rounding_tolerance: float = 1.0,
) -> DuplicateCheckResult:
    """Compare current voucher/attachments against previously seen claims.

    Note: Two rows sharing the SAME voucher_id (multi-line voucher) are never
    treated as duplicates of one another. Similarly, matching employee or amount
    alone is never enough for a confirmed duplicate.
    """
    issues: list[str] = []
    uncertainties: list[str] = []

    current_hashes = {att.sha256_hash for att in evidence.attachments if att.sha256_hash}
    current_refs: set[str] = set()
    current_inv_merchant: set[tuple[str, str]] = set()
    current_merchant_date_amt: set[tuple[str, str, float]] = set()
    current_invoices: set[str] = set()

    for att in evidence.attachments:
        g = att.gemini_data or {}
        tx_ref = _norm_token(g.get("transaction_reference"))
        if len(tx_ref) >= 5:
            current_refs.add(tx_ref)

        inv_no = _norm_token(g.get("invoice_number"))
        merchant = _norm_token(g.get("merchant_name"))
        doc_date = (g.get("document_date") or g.get("transaction_date") or "").strip()
        amt = g.get("extracted_amount")

        if inv_no:
            current_invoices.add(inv_no)
            if merchant:
                current_inv_merchant.add((inv_no, merchant))
        if merchant and doc_date and amt is not None:
            current_merchant_date_amt.add((merchant, doc_date, float(amt)))

    for hist in historical_claims:
        hist_vid = str(hist.get("voucher_id") or "")
        if not hist_vid or hist_vid == line.voucher_id:
            continue  # Never treat same voucher's own rows/attachments as duplicate

        hist_vno = hist.get("voucher_no") or hist_vid
        hist_hash = str(hist.get("sha256_hash") or "")
        if hist_hash and hist_hash in current_hashes:
            issues.append(
                f"Confirmed duplicate attachment file (identical SHA-256) already submitted under voucher {hist_vno}."
            )

        hg = hist.get("gemini_data") or {}
        h_ref = _norm_token(hg.get("transaction_reference"))
        if h_ref and h_ref in current_refs:
            issues.append(
                f"Confirmed duplicate transaction reference ({hg.get('transaction_reference')}) already used in voucher {hist_vno}."
            )

        h_inv = _norm_token(hg.get("invoice_number"))
        h_merch = _norm_token(hg.get("merchant_name"))
        h_date = (hg.get("document_date") or hg.get("transaction_date") or "").strip()
        h_amt = hg.get("extracted_amount")

        if h_inv and h_merch and (h_inv, h_merch) in current_inv_merchant:
            if h_amt is None or abs(float(h_amt) - line.amount_including_tax) <= rounding_tolerance:
                issues.append(
                    f"Confirmed duplicate invoice ({hg.get('invoice_number')}) from {hg.get('merchant_name')} found in voucher {hist_vno}."
                )
            else:
                uncertainties.append(
                    f"Potential duplicate: same invoice number & merchant as voucher {hist_vno} but differing amounts."
                )
        elif h_inv and h_inv in current_invoices:
            uncertainties.append(
                f"Potential duplicate: matching invoice number ({hg.get('invoice_number')}) seen in voucher {hist_vno}."
            )
        elif h_merch and h_date and h_amt is not None:
            for m, d, a in current_merchant_date_amt:
                if m == h_merch and d == h_date and abs(a - float(h_amt)) <= rounding_tolerance:
                    uncertainties.append(
                        f"Potential duplicate: matching merchant ({hg.get('merchant_name')}), date ({h_date}), and amount (INR {h_amt}) in voucher {hist_vno}."
                    )

    if issues:
        return DuplicateCheckResult(status="CONFIRMED_DUPLICATE", issues=issues, uncertainties=uncertainties)
    if uncertainties:
        return DuplicateCheckResult(status="POTENTIAL_DUPLICATE", issues=[], uncertainties=uncertainties)
    return DuplicateCheckResult(status="PASS")
