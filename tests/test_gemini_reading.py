"""Gemini document-reading layer: client call shape, policy context, and how AI findings
reach the verdict. No network: the google-genai client is replaced with a fake."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from PIL import Image

from config import GeminiConfig, load_config
from database.database import VoucherDatabase
from erp.fetch_attachments import DownloadedAttachment
from modules.ai_verifier import (
    AnalyzedAttachment,
    VoucherEvidenceBundle,
    analyze_voucher_attachments,
    build_voucher_context,
)
from modules.decision_engine import decide_voucher_line
from modules.document_reader import read_supporting_document
import modules.gemini_client as gc
from modules.gemini_client import QUOTA_PREFIX, ExtractedDocumentSchema, GeminiDocumentClient
from modules.master_rules import SupportingRequirement, create_master_rules_workbook, load_expense_rules, requirement_components
from modules.voucher_validator import validate_voucher_line
from tests.test_voucher_validator import _sample_line


def _rules(tmp_path: Path):
    p = tmp_path / "rules.xlsx"
    create_master_rules_workbook(p)
    return load_expense_rules(p)


class _FakeModels:
    def __init__(self, payload: ExtractedDocumentSchema, fail_times: int = 0, exc: Exception | None = None):
        self.payload = payload
        self.calls: list[dict] = []
        self.fail_times = fail_times
        self.exc = exc

    def generate_content(self, *, model, contents, config):
        self.calls.append({"model": model, "contents": contents, "config": config})
        if self.fail_times > 0:
            self.fail_times -= 1
            raise self.exc
        return SimpleNamespace(parsed=self.payload, text=self.payload.model_dump_json())

    def get(self, *, model):
        return SimpleNamespace(name=model)


def _client_with(fake_models: _FakeModels, enabled: bool = True) -> GeminiDocumentClient:
    client = GeminiDocumentClient(
        GeminiConfig(api_key="test-key", model="gemini-3.8-flash", enabled=enabled, timeout_seconds=5, max_retries=3)
    )
    client._client = SimpleNamespace(models=fake_models)
    return client


def _payload(**kw) -> ExtractedDocumentSchema:
    base = {
        "document_type": "GST Invoice",
        "merchant_name": "Indian Oil",
        "extracted_amount": 2500.0,
        "readability": "Clear",
        "extraction_confidence": 0.95,
    }
    base.update(kw)
    return ExtractedDocumentSchema(**base)


def _png(tmp_path: Path, name: str = "bill.png") -> Path:
    p = tmp_path / name
    Image.new("RGB", (60, 60), color="white").save(p)
    return p


# ---------------------------------------------------------------- client


def test_client_sends_document_and_policy_context(tmp_path: Path) -> None:
    fake = _FakeModels(_payload())
    client = _client_with(fake)
    doc = read_supporting_document(_png(tmp_path))
    res = client.analyze_document(doc, voucher_context='REQUIRED SUPPORTING DOCUMENTS: "GPS Photo"')

    assert res.status == "SUCCESS"
    assert res.data.extracted_amount == 2500.0
    call = fake.calls[0]
    assert call["model"] == "gemini-3.8-flash"
    part, prompt = call["contents"]
    assert part.inline_data.mime_type == "image/png"
    assert '"GPS Photo"' in prompt
    assert call["config"].response_mime_type == "application/json"
    assert call["config"].response_schema is ExtractedDocumentSchema


def test_large_photo_is_shrunk_before_sending(tmp_path: Path) -> None:
    import io

    p = tmp_path / "phone.jpg"
    Image.new("RGB", (4000, 3000), color="white").save(p, quality=95)
    fake = _FakeModels(_payload())
    _client_with(fake).analyze_document(read_supporting_document(p))
    sent = fake.calls[0]["contents"][0].inline_data
    assert sent.mime_type == "image/jpeg"
    with Image.open(io.BytesIO(sent.data)) as img:
        assert max(img.size) == 1800


def test_low_thinking_is_requested_and_dropped_if_model_rejects_it(tmp_path: Path) -> None:
    class _NoThinking(_FakeModels):
        def generate_content(self, *, model, contents, config):
            self.calls.append({"model": model, "config": config})
            if config.thinking_config is not None:
                err = RuntimeError("400 INVALID_ARGUMENT: thinking_level is not supported for this model")
                err.code = 400
                raise err
            return SimpleNamespace(parsed=self.payload, text="")

    fake = _NoThinking(_payload())
    client = _client_with(fake)
    doc = read_supporting_document(_png(tmp_path))
    assert client.analyze_document(doc).status == "SUCCESS"
    first, retry = fake.calls
    assert str(first["config"].thinking_config.thinking_level).upper().endswith("LOW")
    assert retry["config"].thinking_config is None
    fake.calls.clear()
    assert client.analyze_document(doc).status == "SUCCESS"
    assert len(fake.calls) == 1  # remembered: no wasted rejected call next time


def test_bmp_is_converted_to_png_for_gemini(tmp_path: Path) -> None:
    p = tmp_path / "scan.bmp"
    Image.new("RGB", (30, 30), color="white").save(p)
    fake = _FakeModels(_payload())
    _client_with(fake).analyze_document(read_supporting_document(p))
    assert fake.calls[0]["contents"][0].inline_data.mime_type == "image/png"


def test_rate_limit_is_retried_then_succeeds(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(gc, "_sleep", lambda _s: None)
    err = RuntimeError("429 RESOURCE_EXHAUSTED")
    fake = _FakeModels(_payload(), fail_times=2, exc=err)
    res = _client_with(fake).analyze_document(read_supporting_document(_png(tmp_path)))
    assert res.status == "SUCCESS"
    assert len(fake.calls) == 3


def test_overloaded_primary_falls_back_to_next_model(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(gc, "_sleep", lambda _s: None)

    class _Overloaded(_FakeModels):
        def generate_content(self, *, model, contents, config):
            self.calls.append({"model": model})
            if model == "gemini-3.8-flash":
                err = RuntimeError("503 UNAVAILABLE. This model is currently experiencing high demand.")
                err.code = 503
                raise err
            return SimpleNamespace(parsed=self.payload, text="")

    fake = _Overloaded(_payload())
    client = GeminiDocumentClient(
        GeminiConfig("k", "gemini-3.8-flash", True, 5, 3, fallback_models=("gemini-3.6-flash",))
    )
    client._client = SimpleNamespace(models=fake)
    res = client.analyze_document(read_supporting_document(_png(tmp_path)))
    assert res.status == "SUCCESS"
    assert res.model == "gemini-3.6-flash"
    assert [c["model"] for c in fake.calls] == ["gemini-3.8-flash"] * 3 + ["gemini-3.6-flash"]


_DAILY_429 = (
    "429 RESOURCE_EXHAUSTED. Quota exceeded for metric: generate_content_free_tier_requests, limit: 20. "
    "'quotaId': 'GenerateRequestsPerDayPerProjectPerModel-FreeTier' Please retry in 19h41m29.4s. "
    "'retryDelay': '70889s'"
)


class _QuotaModels(_FakeModels):
    """Primary model has used its daily quota; fallback works."""

    def generate_content(self, *, model, contents, config):
        self.calls.append({"model": model})
        if model in self.dead:
            err = RuntimeError(_DAILY_429)
            err.code = 429
            raise err
        return SimpleNamespace(parsed=self.payload, text="")


def _quota_client(dead: set[str]):
    fake = _QuotaModels(_payload())
    fake.dead = dead
    client = GeminiDocumentClient(
        GeminiConfig("k", "gemini-3.8-flash", True, 5, 6, fallback_models=("gemini-3.6-flash",))
    )
    client._client = SimpleNamespace(models=fake)
    return client, fake


def test_daily_quota_is_not_retried_and_model_is_skipped_afterwards(tmp_path: Path, monkeypatch) -> None:
    slept: list[float] = []
    monkeypatch.setattr(gc, "_sleep", slept.append)
    client, fake = _quota_client({"gemini-3.8-flash"})
    doc = read_supporting_document(_png(tmp_path))

    first = client.analyze_document(doc)
    assert first.status == "SUCCESS" and first.model == "gemini-3.6-flash"
    assert [c["model"] for c in fake.calls] == ["gemini-3.8-flash", "gemini-3.6-flash"]
    assert slept == []  # no waiting on a quota that resets tomorrow

    fake.calls.clear()
    second = client.analyze_document(doc)
    assert second.status == "SUCCESS"
    assert [c["model"] for c in fake.calls] == ["gemini-3.6-flash"]  # used-up model skipped


def test_all_models_used_up_fails_fast_with_clear_message(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(gc, "_sleep", lambda _s: None)
    client, fake = _quota_client({"gemini-3.8-flash", "gemini-3.6-flash"})
    doc = read_supporting_document(_png(tmp_path))

    res = client.analyze_document(doc)
    assert res.status == "ERROR"
    assert res.error_message.startswith(QUOTA_PREFIX)
    assert "billing-enabled key" in res.error_message

    fake.calls.clear()
    again = client.analyze_document(doc)
    assert again.status == "ERROR" and fake.calls == []  # no network at all once known


def test_per_minute_limit_waits_the_delay_google_asks_for(tmp_path: Path, monkeypatch) -> None:
    slept: list[float] = []
    monkeypatch.setattr(gc, "_sleep", slept.append)
    err = RuntimeError("429 RESOURCE_EXHAUSTED per minute. 'retryDelay': '7s'")
    err.code = 429
    fake = _FakeModels(_payload(), fail_times=1, exc=err)
    res = _client_with(fake).analyze_document(read_supporting_document(_png(tmp_path)))
    assert res.status == "SUCCESS"
    assert slept == [8.0]


def test_documents_read_in_parallel_keep_original_order(tmp_path: Path, monkeypatch) -> None:
    import threading

    monkeypatch.setenv("STORAGE_DIR", str(tmp_path))
    monkeypatch.setenv("ENABLE_GEMINI_API", "true")
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    monkeypatch.setenv("GEMINI_MAX_CONCURRENCY", "4")
    cfg = load_config()
    db = VoucherDatabase(tmp_path / "par.db")

    atts = []
    for i in range(4):
        p = tmp_path / f"doc{i}.png"
        Image.new("RGB", (40 + i, 40), color="white").save(p)
        atts.append(
            DownloadedAttachment(
                voucher_id="v9", voucher_no="GPV/9", attachment_no=str(i + 1), original_filename=p.name,
                saved_filename=p.name, local_path=str(p), file_extension="png",
                file_size_bytes=p.stat().st_size, sha256_hash=f"h{i}",
            )
        )

    barrier = threading.Barrier(4, timeout=5)  # only passes if all 4 calls are in flight at once

    class _Parallel(_FakeModels):
        def generate_content(self, *, model, contents, config):
            barrier.wait()
            return SimpleNamespace(parsed=self.payload, text="")

    client = _client_with(_Parallel(_payload()))
    bundle = analyze_voucher_attachments(cfg, db, "v9", "GPV/9", atts, gemini_client=client, voucher_context="c")
    assert [a.original_filename for a in bundle.attachments] == [f"doc{i}.png" for i in range(4)]
    assert bundle.ai_read_count == 4


def test_stalled_model_is_not_retried_and_is_skipped_for_later_documents(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(gc, "_sleep", lambda _s: None)

    class _Stalled(_FakeModels):
        def generate_content(self, *, model, contents, config):
            self.calls.append({"model": model})
            if model == "gemini-3.8-flash":
                err = RuntimeError("504 DEADLINE_EXCEEDED. Deadline expired before operation could complete.")
                err.code = 504
                raise err
            return SimpleNamespace(parsed=self.payload, text="")

    fake = _Stalled(_payload())
    client = GeminiDocumentClient(
        GeminiConfig("k", "gemini-3.8-flash", True, 5, 3, fallback_models=("gemini-3.5-flash-lite",))
    )
    client._client = SimpleNamespace(models=fake)
    doc = read_supporting_document(_png(tmp_path))

    assert client.analyze_document(doc).model == "gemini-3.5-flash-lite"
    assert [c["model"] for c in fake.calls] == ["gemini-3.8-flash", "gemini-3.5-flash-lite"]  # one try, no retries

    fake.calls.clear()
    assert client.analyze_document(doc).status == "SUCCESS"
    assert [c["model"] for c in fake.calls] == ["gemini-3.5-flash-lite"]  # stalled model cooling down


def test_permanent_error_does_not_try_fallbacks(tmp_path: Path) -> None:
    fake = _FakeModels(_payload(), fail_times=5, exc=ValueError("400 API key not valid"))
    client = GeminiDocumentClient(
        GeminiConfig("k", "gemini-3.8-flash", True, 5, 3, fallback_models=("gemini-3.6-flash",))
    )
    client._client = SimpleNamespace(models=fake)
    res = client.analyze_document(read_supporting_document(_png(tmp_path)))
    assert res.status == "ERROR"
    assert len(fake.calls) == 1


def test_permanent_error_is_reported_not_raised(tmp_path: Path) -> None:
    fake = _FakeModels(_payload(), fail_times=1, exc=ValueError("400 invalid model"))
    res = _client_with(fake).analyze_document(read_supporting_document(_png(tmp_path)))
    assert res.status == "ERROR"
    assert "invalid model" in res.error_message
    assert len(fake.calls) == 1


def test_disabled_and_missing_key_never_call_api(tmp_path: Path) -> None:
    fake = _FakeModels(_payload())
    doc = read_supporting_document(_png(tmp_path))
    assert _client_with(fake, enabled=False).analyze_document(doc).status == "DISABLED"
    nokey = GeminiDocumentClient(GeminiConfig("", "gemini-3.8-flash", True, 5, 1))
    assert nokey.analyze_document(doc).status == "ERROR"
    assert fake.calls == []


def test_check_connection_reports_model(tmp_path: Path) -> None:
    res = _client_with(_FakeModels(_payload())).check_connection()
    assert res["ok"] is True
    assert "gemini-3.8-flash" in res["message"]


# ------------------------------------------------------- requirement parsing


def test_requirement_components_split_and_conditional_approval() -> None:
    req = SupportingRequirement(
        "Repair & Maintenance Other", "AC Repair Maintenance", "Invoice + Payment Proof",
        True, True, True, "Approval from TL/HOD if > Rs.2000.",
    )
    assert requirement_components(req, 1500) == ["Invoice", "Payment Proof"]
    assert requirement_components(req, 2500) == ["Invoice", "Payment Proof", "Approval from TL/HOD"]


def test_voucher_context_lists_annexure_requirements(tmp_path: Path) -> None:
    rules = _rules(tmp_path)
    line = _sample_line(expense_group="Operation & Maintenance", expense_subgroup="Site Maintenance Repair Expense")
    ctx = build_voucher_context([line], rules)
    assert "GPV/100/26-27" in ctx
    assert '"GPS Photo"' in ctx


# ----------------------------------------------------- verdict consequences


def _ai_att(name: str, **g) -> AnalyzedAttachment:
    data = {"readability": "Clear", "extraction_confidence": 0.95, "uncertainties": []}
    data.update(g)
    return AnalyzedAttachment(
        attachment_no=name, original_filename=name, local_path=name, file_extension="pdf",
        sha256_hash=f"sha-{name}", is_supported=True, is_readable=True,
        gemini_status="SUCCESS", gemini_model="gemini-3.8-flash", gemini_data=data,
    )


def _om_line():
    return _sample_line(
        expense_group="Operation & Maintenance",
        expense_subgroup="Site Maintenance Repair Expense",
        amount_including_tax=1500.0, amt_before_gst=1500.0, voucher_total_amount=1500.0,
    )


def _om_evidence(gps: bool, **extra) -> VoucherEvidenceBundle:
    comps = ["Invoice / Payment Proof (or both)", "Cash Voucher"] + (["GPS Photo"] if gps else [])
    bill = _ai_att(
        "bill.pdf", document_type="Cash Memo", merchant_name="Sharma Motors", invoice_number="77",
        document_date="2026-11-26", extracted_amount=1500.0, has_seal_or_signature=True,
        satisfies_requirements=comps, **extra,
    )
    return VoucherEvidenceBundle(voucher_id="vid-100", voucher_no="GPV/100/26-27", attachments=[bill])


def test_all_requirements_met_approves(tmp_path: Path) -> None:
    rules = _rules(tmp_path)
    rep = validate_voucher_line(_om_line(), _om_evidence(gps=True), rules, historical_claims=[])
    assert decide_voucher_line(rep).final_decision == "APPROVE", rep.supporting_doc_verification


def test_missing_gps_photo_is_suspect_not_disapprove(tmp_path: Path) -> None:
    rules = _rules(tmp_path)
    rep = validate_voucher_line(_om_line(), _om_evidence(gps=False), rules, historical_claims=[])
    dec = decide_voucher_line(rep)
    assert dec.final_decision == "SUSPECT"
    assert any("GPS Photo" in u for u in rep.supporting_doc_verification.uncertainties)


def test_alteration_signs_and_irrelevance_raise_suspect(tmp_path: Path) -> None:
    rules = _rules(tmp_path)
    ev = _om_evidence(gps=True, tampering_indicators=["total overwritten in different ink"])
    rep = validate_voucher_line(_om_line(), ev, rules, historical_claims=[])
    assert decide_voucher_line(rep).final_decision == "SUSPECT"
    assert any("overwritten" in u for u in rep.supporting_doc_verification.uncertainties)

    ev2 = _om_evidence(gps=True, relevance_to_claim="Not Relevant", relevance_note="Restaurant bill, not a repair.")
    rep2 = validate_voucher_line(_om_line(), ev2, rules, historical_claims=[])
    assert decide_voucher_line(rep2).final_decision == "SUSPECT"


# ------------------------------------------------------------ caching


def test_cache_reused_only_for_same_context(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("STORAGE_DIR", str(tmp_path))
    monkeypatch.setenv("ENABLE_GEMINI_API", "true")
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    cfg = load_config()
    db = VoucherDatabase(tmp_path / "cache.db")
    img = _png(tmp_path)
    att = DownloadedAttachment(
        voucher_id="v1", voucher_no="GPV/1", attachment_no="1", original_filename="bill.png",
        saved_filename="1_bill.png", local_path=str(img), file_extension="png",
        file_size_bytes=img.stat().st_size, sha256_hash="h1",
    )
    fake = _FakeModels(_payload())
    client = _client_with(fake)

    def run(ctx: str) -> VoucherEvidenceBundle:
        return analyze_voucher_attachments(cfg, db, "v1", "GPV/1", [att], gemini_client=client, voucher_context=ctx)

    first = run("ctx A")
    assert first.attachments[0].gemini_status == "SUCCESS" and len(fake.calls) == 1
    assert run("ctx A").attachments[0].gemini_status == "CACHED" and len(fake.calls) == 1
    assert run("ctx B").attachments[0].gemini_status == "SUCCESS" and len(fake.calls) == 2

    # Switching the primary model keeps reads made by a model still in the list.
    monkeypatch.setenv("GEMINI_MODEL", "gemini-3.5-flash-lite")
    monkeypatch.setenv("GEMINI_FALLBACK_MODELS", "gemini-3.8-flash,gemini-3.6-flash")
    cfg2 = load_config()
    again = analyze_voucher_attachments(cfg2, db, "v1", "GPV/1", [att], gemini_client=client, voucher_context="ctx B")
    assert again.attachments[0].gemini_status == "CACHED" and len(fake.calls) == 2
