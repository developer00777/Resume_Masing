"""Resume-masking service — FastAPI.

Custom watermark IMAGE per client, configured on the Salesforce side. Salesforce
can hand it to us two ways:
  1. Inline: the caller (Apex/Flow) reads the client's watermark File and sends
     its base64 content directly in the /mask request (watermark_base64) — preferred,
     no extra round-trip.
  2. Stored: a File titled 'ResumeWatermark' on the Account record, which we fetch
     ourselves via SOQL (account_id) if watermark_base64 isn't supplied.
Falls back to a text watermark if neither is present.

Flow (RecruitChamp: Job list -> click Job Id -> joined view of that job's requirements
+ eligible professionals -> Mask button on each row of that joined view):
  join-view Mask button → POST /mask {job_applicant_id, account_id?, mask_strings, watermark_base64?}
    1. Fetch resume PDF from Salesforce
    2. Resolve the client Account: use account_id if the button passed one, else
       look it up from Job Applicant's own Account lookup (SCSCHAMPS__Account__c) —
       the join view already has both the job and the client in scope, so callers
       don't have to also pass account_id explicitly.
    3. Resolve the watermark image: use watermark_base64 if the caller sent it inline
       (no extra round-trip), else fetch that client's watermark image from Salesforce
       (by the resolved Account), else fall back to plain text.
    4. True-redact PII strings + overlay centered watermark image
    5. Upload masked PDF back to Salesforce
    6. Return {status, masked_content_version_id}

  Per-client watermark upload (once per client, reused for every job/applicant
  under that client; alternative to sending watermark_base64 inline each call):
    POST /watermark/upload {account_id, image_file} → stores as 'ResumeWatermark'
    on the client's Account record.

  Bulk masking (same client_key, many Job Applicants in one call):
    POST /mask/batch {client_key?, items: [{job_applicant_id, ...}]} → runs the
    same per-item flow as /mask for each item against one shared Salesforce
    session, so one bad item returns its own error without failing the batch.

  Inline masking (no Salesforce I/O — for callers that fetch/write themselves,
  e.g. Apex reading a Contact's Notes & Attachments and writing to a different
  object's Notes & Attachments; we don't need to know that object model at all):
    POST /mask/inline {resume_base64, mask_strings?, watermark_base64?} →
    {masked_pdf_base64, ...}. Pure bytes-in/bytes-out, no client_key, no
    Salesforce connection made.

Every Salesforce operation in /mask and /mask/batch runs through
sf_client.with_session(), which retries once with a forced-fresh token if the
session turns out to be expired mid-request (see sf_client.py's with_session
docstring for why the cached-token TTL is a conservative guess, not a guarantee).
/mask/inline never touches Salesforce, so this doesn't apply to it.

Auth: this is a public Railway URL (same pattern as RecruitChamp/LakeStream's other
Salesforce-facing services), so every write endpoint is gated by a shared
secret (MASK_API_KEY, Railway env) checked via the X-API-Key header — otherwise
anyone with the URL could trigger a masking job or overwrite a client's watermark.
It fails CLOSED (503) when MASK_API_KEY is unset. The browser pages never see the
key: they get a short-lived, record-scoped page token instead (app/page_auth.py),
sent as X-Page-Token. /health stays open for Railway's healthcheck.
"""
from __future__ import annotations

import asyncio
import base64
import binascii
from contextlib import asynccontextmanager
import hmac
import logging
import os
import re

import pymupdf as fitz
from fastapi import Depends, FastAPI, Request, UploadFile, File, Form, Header, HTTPException
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, Field

from app import (crypto_util, docx_convert, jobs, mask, ocr, page_auth, pii, sf_client,
                 template_resume)

logger = logging.getLogger(__name__)

_APP_DIR = os.path.dirname(os.path.abspath(__file__))

@asynccontextmanager
async def _lifespan(_app: FastAPI):
    """Run the async masking queue's consumer pool alongside the API.

    Nothing starts when REDIS_URL is unset, so a deployment without the Redis
    service keeps working exactly as before on the synchronous endpoints.
    _queued_item_worker is defined further down the module; by the time this
    runs at startup the module is fully imported.

    Nothing starts with MASK_RUN_WORKERS=0 either, which is how the API hands
    the backlog over to a dedicated worker container (see app/worker.py) and
    stops competing with masking for its own CPU. Left unset it drains as it
    always has, so adding a worker container changes nothing here until this
    service is told to stop.
    """
    handle = ({} if not jobs.run_workers_here()
              else await jobs.start_workers(_queued_item_worker))
    try:
        yield
    finally:
        await jobs.stop_workers(handle)


app = FastAPI(title="Salesforce Resume Masking Service", version="1.4.0",
              lifespan=_lifespan)
app.mount("/static", StaticFiles(directory=os.path.join(_APP_DIR, "static")), name="static")
templates = Jinja2Templates(directory=os.path.join(_APP_DIR, "templates"))


def _expected_api_key() -> str:
    expected = os.environ.get("MASK_API_KEY", "").strip()
    if not expected:
        # Fails closed. It used to mean "open to anyone", which turned a
        # missing env var into an unauthenticated masking service.
        raise HTTPException(status_code=503,
                            detail="Service not configured (MASK_API_KEY unset).")
    return expected


def require_api_key(x_api_key: str | None = Header(default=None)) -> None:
    """The API key itself -- for server-to-server callers (Apex, scripts)."""
    expected = _expected_api_key()
    if not hmac.compare_digest((x_api_key or "").encode(), expected.encode()):
        raise HTTPException(status_code=401, detail="Missing or invalid X-API-Key.")


def page_or_api_key(x_api_key: str | None = Header(default=None),
                    x_page_token: str | None = Header(default=None)) -> dict | None:
    """The API key, or a page token from one of this service's own pages.

    Returns None for the API key (unrestricted) or the token's claims, which
    the route then uses to keep the page to the records it was opened for
    (page_auth.allows)."""
    expected = _expected_api_key()
    if x_api_key and hmac.compare_digest(x_api_key.encode(), expected.encode()):
        return None
    claims = page_auth.verify(x_page_token)
    if claims is not None:
        return claims
    raise HTTPException(status_code=401, detail="Missing or invalid X-API-Key / page token.")


def _forbidden(record_ids: list[str]) -> str:
    return ("This page was not opened for " + ", ".join(record_ids[:5])
            + ". Open the masking page from Salesforce with those records selected.")


def require_admin_api_key(x_admin_api_key: str | None = Header(default=None)) -> None:
    """Unlike require_api_key, this fails CLOSED when unset -- /admin/* can
    register/overwrite any client org's credentials, a more sensitive surface
    than /mask, so a forgotten ADMIN_API_KEY must not silently mean "open"."""
    expected = os.environ.get("ADMIN_API_KEY", "").strip()
    if not expected:
        raise HTTPException(status_code=503, detail="Admin API not configured (ADMIN_API_KEY unset).")
    if x_admin_api_key != expected:
        raise HTTPException(status_code=401, detail="Missing or invalid X-Admin-API-Key.")


# --- PII detection fallback ---
# Detection itself lives in app/pii.py; see that module on why a digit run must
# carry positive evidence of being a phone number before we will mask it. The
# rule this replaced ("a long-ish run of digits and separators") reported
# employment date ranges and credential ids as phone numbers, and those then
# got redacted out of the resume.
_EMAIL_RE = pii.EMAIL_RE


def _build_revision() -> str:
    """Which commit is actually serving requests.

    Reported by /health because without it there is no way to tell a masking
    bug from a stale deploy. That distinction is not academic: over-masking
    "came back" once after it had already been fixed and pushed, and the only
    real difference was that the running container predated the fix.

    Railway injects RAILWAY_GIT_COMMIT_SHA on every deploy; the others are
    there so this still says something useful on Heroku or a plain container.
    """
    for var in ("RAILWAY_GIT_COMMIT_SHA", "GIT_COMMIT_SHA", "SOURCE_VERSION"):
        sha = os.environ.get(var)
        if sha:
            return sha[:12]
    return "unknown"


def detect_pii(pdf_bytes: bytes) -> list[str]:
    """Emails and phone numbers found in the resume's own text.

    Names are not masked, so they are not looked for.
    """
    import pymupdf as fitz
    doc = fitz.open(stream=pdf_bytes, filetype="pdf")
    # Page-by-page, joined with a newline: concatenating page text directly
    # would glue the last line of one page to the first line of the next and
    # let a phone candidate span the seam.
    text = "\n".join(page.get_text() for page in doc)
    doc.close()
    found: list[str] = []
    found += pii.find_emails(text)
    found += pii.find_phones(text)
    seen: set[str] = set()
    out: list[str] = []
    for s in found:
        s = s.strip()
        if s and s not in seen:
            seen.add(s)
            out.append(s)
    return out


# --- API Models ---
class MaskRequest(BaseModel):
    job_applicant_id: str = Field(..., description="Salesforce Job Applicant record Id.")
    account_id: str | None = Field(default=None, description="Salesforce Account Id (for per-client watermark).")
    mask_strings: list[str] | None = Field(default=None, description="Exact PII strings to redact.")
    watermark_text: str = Field(default="", description="Fallback text if no watermark image found.")
    watermark_base64: str | None = Field(
        default=None,
        description="Base64-encoded PNG/JPEG watermark image, set up client-side in Salesforce and "
                    "sent inline. Takes priority over the Salesforce-stored 'ResumeWatermark' File "
                    "lookup (account_id) when both are present.")
    client_key: str | None = Field(
        default=None,
        description="Which registered Salesforce org to use for this call, by convention the org's "
                    "own Organization Id (Apex: UserInfo.getOrganizationId()). Required when the "
                    "service is configured for multiple clients; omit for a single-tenant "
                    "username/password deployment. See POST /clients/self-register to register a "
                    "new org's credentials.")


class MaskResponse(BaseModel):
    status: str
    masked_content_version_id: str | None = None
    redacted_regions: int | None = None
    watermark_used: str = "none"
    detail: str | None = None
    job_applicant_name: str | None = Field(
        default=None,
        description="Job Applicant's human-readable Name (e.g. \"JA-26469\"), display-only -- "
                    "never used for masking, which always operates on job_applicant_id.")
    masked_file_url: str | None = Field(
        default=None,
        description="Salesforce URL for the masked resume, so a recruiter can open and check "
                    "it in Salesforce directly. Links to the ContentDocument rather than the "
                    "ContentVersion so it survives a later version being added. Null if the "
                    "link could not be resolved -- cosmetic only, the file itself is uploaded.")
    generated_from_template: bool = Field(
        default=False,
        description="True when the applicant had no resume on file and the masked copy was "
                    "built from their Contact record in the house template instead.")
    ocr_pages: int = Field(
        default=0,
        description="How many pages were read with OCR before masking.")
    review: list[str] = Field(
        default_factory=list,
        description="Contact details ('phone', 'email') the candidate's record holds but that "
                    "could not be found anywhere in the resume, even after reading its images. "
                    "Usually the resume simply does not contain them; a recruiter should glance "
                    "at the masked copy to be sure. Empty when everything was found.")
    images_removed: int = Field(
        default=0,
        description="Corner branding/photographs removed. Not included in redacted_regions.")


class WatermarkUploadResponse(BaseModel):
    status: str
    content_version_id: str | None = None
    detail: str | None = None


class BatchMaskItem(BaseModel):
    job_applicant_id: str = Field(..., description="Salesforce Job Applicant record Id.")
    account_id: str | None = Field(default=None, description="Salesforce Account Id (for per-client watermark).")
    mask_strings: list[str] | None = Field(default=None, description="Exact PII strings to redact.")
    watermark_base64: str | None = Field(
        default=None,
        description="Per-item watermark override. Falls back to the batch-level watermark_base64, "
                    "then to the Salesforce-stored lookup, then to text — same priority as /mask.")


class BatchMaskRequest(BaseModel):
    items: list[BatchMaskItem] = Field(..., min_length=1, max_length=500,
                                       description="Job Applicants to mask in this batch.")
    client_key: str | None = Field(
        default=None,
        description="Which registered Salesforce org (by convention, its Organization Id) to use "
                    "for the whole batch — one shared session, reused across all items.")
    watermark_text: str = Field(default="", description="Fallback text watermark, shared by all items.")
    watermark_base64: str | None = Field(
        default=None,
        description="Batch-level watermark image, used for any item that doesn't set its own.")


class BatchMaskResult(BaseModel):
    job_applicant_id: str
    result: MaskResponse


class BatchMaskResponse(BaseModel):
    status: str
    results: list[BatchMaskResult] = Field(default_factory=list)
    succeeded: int = 0
    failed: int = 0
    detail: str | None = None
    job_id: str | None = Field(
        default=None,
        description="Set only when the batch was too large to mask inline and "
                    "was handed to the queue instead (status is then 'queued'). "
                    "Poll GET /mask/jobs/{job_id} for progress and results.")
    queued: int = Field(
        default=0, description="How many items were queued, when status is 'queued'.")


class InlineMaskRequest(BaseModel):
    resume_base64: str = Field(..., description="Base64-encoded source resume PDF.")
    mask_strings: list[str] | None = Field(default=None, description="Exact PII strings to redact.")
    watermark_text: str = Field(default="", description="Fallback text if no watermark image found.")
    watermark_base64: str | None = Field(default=None, description="Base64-encoded PNG/JPEG watermark image.")


class InlineMaskResponse(BaseModel):
    status: str
    masked_pdf_base64: str | None = None
    redacted_regions: int | None = None
    watermark_used: str = "none"
    detail: str | None = None
    review: list[str] = Field(default_factory=list)
    images_removed: int = 0


class ClientOrgUpsertRequest(BaseModel):
    client_id: str = Field(..., description="Connected App Consumer Key.")
    client_secret: str = Field(..., description="Connected App Consumer Secret.")
    token_url: str = Field(..., description="e.g. https://acme.my.salesforce.com/services/oauth2/token")
    instance_url: str = Field(..., description="e.g. https://acme.my.salesforce.com")


class SelfRegisterRequest(BaseModel):
    client_key: str = Field(..., description="The org's own Organization Id.")
    client_id: str = Field(..., description="Connected App Consumer Key.")
    client_secret: str = Field(..., description="Connected App Consumer Secret.")
    token_url: str = Field(..., description="e.g. https://acme.my.salesforce.com/services/oauth2/token")
    instance_url: str = Field(..., description="e.g. https://acme.my.salesforce.com")


class ClientOrgSummary(BaseModel):
    client_key: str
    client_id: str
    token_url: str
    instance_url: str
    source: str  # "db" | "env" -- client_secret is never included in any response


class ClientOrgListResponse(BaseModel):
    status: str
    clients: list[ClientOrgSummary] = Field(default_factory=list)


class AdminActionResponse(BaseModel):
    status: str
    detail: str | None = None


class CandidateSettingsRequest(BaseModel):
    password: str | None = Field(default=None, description="Salesforce password, with the security "
                                            "token concatenated onto the end if the org requires one. "
                                            "Blank/omitted keeps whatever's already saved -- required "
                                            "only if nothing is saved yet.")
    client_key: str | None = Field(default=None, description="Connected App Consumer Key. Blank/omitted "
                                                              "(together with client_secret) keeps "
                                                              "whatever's already saved.")
    client_secret: str | None = Field(default=None, description="Connected App Consumer Secret, "
                                                                 "required together with client_key when either is provided.")
    login_host: str = Field(..., description='"login" (prod), "test" (sandbox), or a My Domain host.')


class CandidateSettingsResponse(BaseModel):
    status: str
    detail: str | None = None


class CandidateSettingsStatusResponse(BaseModel):
    status: str
    configured: bool = False
    login_host: str | None = None
    has_client_credentials: bool = False


# --- Routes ---

@app.get("/health")
async def health() -> dict:
    return {
        "status": "ok",
        "revision": _build_revision(),
        "queue": await jobs.stats(),
        "salesforce_configured": sf_client.creds_configured(),
        "client_keys": sf_client.list_client_keys(),
        "registry_backend": sf_client.registry_backend(),
    }


#: A scanned resume OCR could not read. Uploading it as "ok" is exactly how
#: JA-9703 went out fully unmasked.
_UNREAD_SCAN =("This resume is a scanned image and the candidate's details could not be "
                "read from it reliably, so it was not masked. Please mask it manually.")

#: The post-mask check found a value still on the page. Nothing is uploaded.
_STILL_VISIBLE = ("A phone number or email address was still readable after masking, so the "
                  "masked copy was not saved. Please mask this resume manually.")


class MaskFailure(Exception):
    """A resume that must not be reported as masked; str() is the reason."""


def _ocr_if_scanned(pdf_bytes: bytes, known: list[str]) -> tuple[bytes, int, str | None]:
    """Give image-only pages a text layer. Returns (pdf_bytes, pages_ocrd,
    error). An error means a page is a picture this service cannot read, and
    the resume must not be reported as masked."""
    pdf_bytes, needed, done = ocr.ensure_text_layer(pdf_bytes, known)
    if needed and not ocr.available():
        return pdf_bytes, done, ("This resume is a scanned image and OCR is not installed on "
                                 "this server, so it could not be masked.")
    if needed and done < needed:
        return pdf_bytes, done, _UNREAD_SCAN
    return pdf_bytes, done, None


def _find_known(pdf_bytes: bytes, values: list[str]) -> tuple[list[str], set[str], list[int]]:
    """(looked_for, found, pages_that_could_hide_text) for `values` in `pdf_bytes`."""
    doc = fitz.open(stream=pdf_bytes, filetype="pdf")
    try:
        if doc.needs_pass:
            return [], set(), []
        wanted, found = mask.find_known(doc, values)
        hiding = [p.number for p in doc if ocr.may_hide_text(p)] if set(wanted) - found else []
        return wanted, found, hiding
    finally:
        doc.close()


def _review_kinds(missing) -> list[str]:
    kinds = {"phone" if pii.classify(v) == pii.PHONE else "email" for v in missing}
    return sorted(kinds)


def _mask_document(pdf_bytes: bytes, contact_strings: list[str],
                   watermark_png: bytes | None, watermark_text: str,
                   allow_no_pii: bool = False) -> dict:
    """Everything between "here is a PDF" and "here is the masked PDF".

    Shared by /mask, /mask/batch, the queue worker and /mask/inline, so all of
    them make the same decisions. Raises MaskFailure for a resume that must
    not be reported as masked.

    Steps beyond the redaction itself:

      * Hidden contact details. A known phone/email (from the Contact record
        or the caller) that is not in the text layer may be in an image -- a
        header banner, a pasted screenshot -- or in text converted to
        outlines. Such pages are OCR'd for it, so it can be redacted out of
        the pixels like a scanned resume. A value still not found anywhere is
        reported in `review`, not silently passed: the resume usually just
        does not contain it, but a recruiter should look.
      * Leak guard. After masking, the output is searched for every value
        that was meant to go. Anything still readable fails the resume and
        nothing is uploaded.
    """
    pdf_bytes, ocr_pages, ocr_error = _ocr_if_scanned(pdf_bytes, contact_strings)
    if ocr_error:
        raise MaskFailure(ocr_error)

    wanted, found, hiding = _find_known(pdf_bytes, contact_strings)
    if hiding and ocr.available():
        pdf_bytes, _, _ = ocr.ensure_text_layer(pdf_bytes, contact_strings, force=hiding)
        ocr_pages += len(hiding)
        wanted, found, _ = _find_known(pdf_bytes, contact_strings)
    review = _review_kinds(set(wanted) - found)

    seen: set[str] = set()
    mask_strings: list[str] = []
    for s in list(contact_strings) + detect_pii(pdf_bytes):
        if s and s not in seen:
            seen.add(s)
            mask_strings.append(s)
    if not mask_strings and not allow_no_pii:
        raise MaskFailure("No PII strings to mask.")

    report: dict = {}
    try:
        masked_bytes, hits = mask.mask_pdf_bytes(
            pdf_bytes, mask_strings,
            watermark_png=watermark_png, watermark_text=watermark_text, report=report)
    except mask.EncryptedPdfError as e:
        raise MaskFailure(str(e)) from e

    _, still, _ = _find_known(masked_bytes, mask_strings)
    if still:
        logger.warning("post-mask check: %d value(s) still readable", len(still))
        raise MaskFailure(_STILL_VISIBLE)

    notes = []
    if review:
        notes.append("The candidate's " + " and ".join(review) + " could not be found in the "
                     "resume; please check the masked copy.")
    if watermark_png and not report.get("watermark_stamped"):
        notes.append("The client's watermark image could not be read (use a PNG or JPEG), "
                     "so no watermark was stamped.")
    return {
        "bytes": masked_bytes, "hits": hits, "ocr_pages": ocr_pages, "review": review,
        "images_removed": report.get("images_removed", 0),
        "watermark_stamped": bool(report.get("watermark_stamped")),
        "detail": " ".join(notes) or None,
    }


def _mask_one(req: MaskRequest, sf) -> MaskResponse:
    """Run the full mask pipeline for one Job Applicant against an already-connected
    Salesforce session. Shared by /mask and /mask/batch so both retry and batch
    behavior stay in one place."""
    # 0) Look up the display name (e.g. "JA-26469") up front, best-effort, so
    #    every return path below -- success or error -- can show it instead of
    #    the raw Id on the frontend. Purely cosmetic: every Salesforce
    #    operation from here on still uses req.job_applicant_id, never this.
    ja_name = sf_client.fetch_job_applicant_name(req.job_applicant_id, sf=sf)

    # 1) Fetch resume file -- pdf, docx, or doc (real candidate resumes on
    #    this org are legacy .docx Attachments; see sf_client.fetch_resume_pdf's
    #    docstring for the full lookup order).
    #    No file at all: build one from the Contact record in the house
    #    template (app/template_resume.py) and mask that instead. It carries
    #    no email/phone to begin with; the masking pass below still runs
    #    over it, for anything typed into its free-text fields.
    generated = False
    try:
        resume_bytes, ext = sf_client.fetch_resume_pdf(req.job_applicant_id, sf=sf)
    except sf_client.ResumeNotFoundError as e:
        # Only when there is genuinely no resume. Files that exist but can't
        # be read (a scanned image) are the candidate's real resume, and a
        # template must never stand in for it.
        if getattr(e, "files_present", False):
            return MaskResponse(status="error", detail=f"{e} Files are attached, but none "
                                "is a PDF or Word document.", job_applicant_name=ja_name)
        profile = sf_client.fetch_contact_profile(
            req.job_applicant_id, template_resume.PROFILE_FIELDS, sf=sf)
        if not template_resume.has_enough(profile):
            return MaskResponse(
                status="error", job_applicant_name=ja_name,
                detail=f"{e} The Contact record has too little detail to build one from the template.")
        resume_bytes, ext, generated = template_resume.render(profile), "pdf", True
    except sf_client.InvalidIdError as e:
        return MaskResponse(status="error", detail=str(e), job_applicant_name=ja_name)

    if ext == "pdf":
        pdf_bytes = resume_bytes
    else:
        # docx/doc -> pdf via LibreOffice headless (app/docx_convert.py),
        # then the rest of this pipeline is unchanged -- PyMuPDF only opens PDFs.
        try:
            pdf_bytes = docx_convert.docx_bytes_to_pdf_bytes(resume_bytes)
        except docx_convert.DocxConversionError as e:
            return MaskResponse(status="error", detail=f"Could not convert {ext} resume to PDF: {e}"[:300],
                                 job_applicant_name=ja_name)

    # 2) PII to mask comes from two sources that are always MERGED, never
    #    either/or (see _mask_document):
    #
    #    a) structured values -- the candidate's Phone/Email. Either the
    #       caller sent them (MassMaskingController reads the Contact in Apex
    #       and puts them in mask_strings), or we resolve the Contact
    #       ourselves. Needed because some resume templates (e.g. Microsoft's
    #       built-in "Contoso" template, which puts the phone and email in a
    #       Word content control) extract with that contact info silently
    #       blank or garbled -- confirmed against real candidates.
    #
    #    b) detect_pii() over the resume's own text, which catches PII the
    #       record doesn't have: a second email or a phone written only in the
    #       document.
    if req.mask_strings:
        contact_strings = list(req.mask_strings)
    else:
        contact_strings = []
        contact_id = sf_client.resolve_contact_id(req.job_applicant_id, sf=sf)
        if contact_id:
            contact_strings = sf_client.fetch_contact_pii_strings(contact_id, sf=sf)

    # 3) Resolve the client watermark image, in priority order:
    #    a) inline base64 (caller sent it directly, no extra round-trip)
    #    b) Salesforce File on the client's Account (account_id if passed,
    #       else the Job Applicant's own Account lookup), then the org-wide
    #       one -- never another client's (see sf_client.fetch_watermark).
    #    A failure to READ it is not "no watermark": a client that has one
    #    must not get an unbranded resume reported as ok. A Salesforce blip
    #    is re-raised so with_session() can ride it out; anything else fails
    #    this resume.
    watermark_png = None
    watermark_source = "none"
    if req.watermark_base64:
        try:
            watermark_png = base64.b64decode(req.watermark_base64, validate=True)
            watermark_source = "image:inline_base64"
        except (binascii.Error, ValueError):
            return MaskResponse(status="error", detail="watermark_base64 is not valid base64.",
                                 job_applicant_name=ja_name)
    else:
        account_id = req.account_id or sf_client.resolve_account_id(req.job_applicant_id, sf=sf)
        try:
            found = sf_client.fetch_watermark(account_id=account_id, sf=sf)
        except sf_client.SESSION_EXPIRED_ERRORS:
            raise
        except Exception as e:
            if sf_client.is_transient(e):
                raise
            return MaskResponse(status="error", job_applicant_name=ja_name,
                                detail=f"Could not read the client's watermark from Salesforce: {e}"[:300])
        if found:
            watermark_png, scope = found
            watermark_source = f"image:account_{account_id}" if scope == "account" else "image:global"

    # 4) Redact, verify, watermark.
    try:
        result = _mask_document(pdf_bytes, contact_strings, watermark_png, req.watermark_text,
                                allow_no_pii=generated)
    except MaskFailure as e:
        return MaskResponse(status="error", detail=str(e), job_applicant_name=ja_name)

    # 5) Upload masked PDF back to Salesforce
    filename = f"masked_{req.job_applicant_id}.pdf"
    new_id = sf_client.upload_masked_pdf(req.job_applicant_id, result["bytes"], filename, sf=sf)

    return MaskResponse(
        status="ok",
        masked_content_version_id=new_id,
        redacted_regions=result["hits"],
        watermark_used=watermark_source if result["watermark_stamped"] else "none",
        detail=result["detail"],
        job_applicant_name=ja_name,
        masked_file_url=sf_client.masked_file_url(new_id, sf=sf),
        generated_from_template=generated,
        ocr_pages=result["ocr_pages"],
        review=result["review"],
        images_removed=result["images_removed"],
    )


@app.post("/mask", response_model=MaskResponse)
def mask_endpoint(req: MaskRequest, claims: dict | None = Depends(page_or_api_key)) -> MaskResponse:
    if not page_auth.allows(claims, req.job_applicant_id):
        return MaskResponse(status="error", detail=_forbidden([req.job_applicant_id]))
    try:
        return _mask_endpoint(req)
    except Exception as e:                       # never a bare 500 for one resume
        logger.exception("/mask failed")
        return MaskResponse(status="error", detail=f"{type(e).__name__}: {e}"[:300])


def _mask_endpoint(req: MaskRequest) -> MaskResponse:
    # No creds_configured() pre-check here -- it used to gate this call, but
    # creds_configured() swallows UnknownClientError into a plain bool, which
    # made an unregistered client_key report the generic "not configured"
    # message instead of the specific "Unknown client_key '...'" one below.
    # connect() (via with_session()) raises the same two exception types
    # directly, with no extra network call for the client_key branch, so the
    # pre-check was redundant as well as lossy -- removed, not replaced.
    try:
        return sf_client.with_session(lambda sf: _mask_one(req, sf), client_key=req.client_key)
    except (sf_client.MissingCredentialsError, sf_client.UnknownClientError,
            sf_client.SalesforceAuthenticationError) as e:
        return MaskResponse(status="error", detail=str(e))


def _batch_item_to_mask_request(item: BatchMaskItem, batch: BatchMaskRequest) -> MaskRequest:
    return MaskRequest(
        job_applicant_id=item.job_applicant_id,
        account_id=item.account_id,
        mask_strings=item.mask_strings,
        watermark_text=batch.watermark_text,
        watermark_base64=item.watermark_base64 or batch.watermark_base64,
        client_key=batch.client_key,
    )


async def _queue_if_too_large(req: BatchMaskRequest) -> BatchMaskResponse | None:
    """Hand an oversized batch to the queue, or None to mask it inline.

    Only when there is somewhere to hand it to: with no Redis, or with Redis
    unreachable, the inline path is still the best available answer and is far
    better than refusing the work. Falling back that way is deliberate -- the
    point of the threshold is to stop long batches timing out, not to add a
    new way for them to fail.
    """
    threshold = jobs.BATCH_ASYNC_THRESHOLD
    if threshold <= 0 or len(req.items) <= threshold:
        return None
    if not jobs.configured() or not await jobs.ping():
        return None
    job_id = await jobs.submit(
        [item.model_dump() for item in req.items],
        client_key=req.client_key,
        watermark_text=req.watermark_text,
        watermark_base64=req.watermark_base64)
    return BatchMaskResponse(
        status="queued", job_id=job_id, queued=len(req.items),
        detail=f"{len(req.items)} items queued, {jobs.MAX_CONCURRENT} masked at "
               f"a time. Poll GET /mask/jobs/{job_id} for progress.")


@app.post("/mask/batch", response_model=BatchMaskResponse)
async def mask_batch_endpoint(req: BatchMaskRequest,
                              claims: dict | None = Depends(page_or_api_key)) -> BatchMaskResponse:
    """Mask many Job Applicants in one call, one shared Salesforce session/org.

    Each item is independent: one item's Salesforce/PDF error is captured in its
    own result and does NOT abort the rest of the batch. _mask_one() is safe to
    re-run (it only ever creates a new masked ContentVersion, never mutates the
    original), so if the shared session expires mid-batch, with_session()'s
    retry re-runs the whole batch once against a fresh session -- items already
    completed before the expiry just produce a second masked copy, not a
    duplicate-charge or inconsistent-state problem.

    Items are masked one after another inside this request, so the caller waits
    for all of them. That is fine for a handful and hopeless for a hundred: at a
    few seconds each, a large batch outlives any HTTP timeout between here and
    Salesforce, and every item already finished is lost with the connection.

    So above MASK_BATCH_ASYNC_THRESHOLD items this hands the whole batch to the
    queue instead and returns a job_id immediately -- the same queue, the same
    workers, the same MASK_MAX_CONCURRENT cap, nothing refused and nothing
    dropped. The threshold is 0 (never hand off) unless it is set, so callers
    that expect results inline keep getting them until this is deliberately
    turned on.
    """
    outside = [i.job_applicant_id for i in req.items if not page_auth.allows(claims, i.job_applicant_id)]
    if outside:
        return BatchMaskResponse(status="error", detail=_forbidden(outside))
    handoff = await _queue_if_too_large(req)
    if handoff is not None:
        return handoff

    # Credentials are a property of the batch, not of an item: if the org
    # cannot be reached at all, saying so once is the honest answer, and
    # reporting it as N identical per-item failures would bury it. Checked up
    # front, against a cached token, so it costs nothing per batch.
    try:
        await asyncio.to_thread(
            lambda: sf_client.with_session(lambda sf: None,
                                           client_key=req.client_key))
    except (sf_client.MissingCredentialsError, sf_client.UnknownClientError,
            sf_client.SalesforceAuthenticationError) as e:
        return BatchMaskResponse(status="error", detail=str(e))

    # One slot per item, never more than MASK_MAX_CONCURRENT at once. The
    # items do not touch each other: each opens its own Salesforce session,
    # masks its own PDF in its own thread, and writes its result into its own
    # slot in a list sized up front. Nothing is appended and nothing is
    # shared, so the order of the results is the order of the request however
    # the timings fall out.
    gate = asyncio.Semaphore(max(1, jobs.MAX_CONCURRENT))
    results: list[BatchMaskResult | None] = [None] * len(req.items)

    async def run_one(index: int, item: BatchMaskItem) -> None:
        item_req = _batch_item_to_mask_request(item, req)
        async with gate:
            try:
                # Its own session, like the queue worker's: a session expiring
                # mid-batch then fails that one item instead of forcing every
                # item to be re-run, and no two threads share one HTTP session.
                result = await asyncio.to_thread(
                    lambda: sf_client.with_session(
                        lambda sf: _mask_one(item_req, sf),
                        client_key=req.client_key))
            except (sf_client.MissingCredentialsError,
                    sf_client.UnknownClientError,
                    sf_client.SalesforceAuthenticationError) as e:
                result = MaskResponse(status="error", detail=str(e)[:300])
            except Exception as e:
                # A per-item failure (a validation rule rejecting the upload,
                # a resume that will not convert) must not take down the rest.
                result = MaskResponse(status="error", detail=str(e)[:300])
        results[index] = BatchMaskResult(
            job_applicant_id=item.job_applicant_id, result=result)

    await asyncio.gather(*(run_one(i, item) for i, item in enumerate(req.items)))

    done = [r for r in results if r is not None]
    succeeded = sum(1 for r in done if r.result.status == "ok")
    return BatchMaskResponse(status="ok", results=done, succeeded=succeeded,
                             failed=len(done) - succeeded)


class AsyncSubmitResponse(BaseModel):
    status: str
    job_id: str | None = None
    queued: int = 0
    max_concurrent: int = jobs.MAX_CONCURRENT
    detail: str | None = None


class AsyncJobResponse(BaseModel):
    status: str
    job_id: str | None = None
    job_status: str | None = Field(default=None,
        description="queued | running | done")
    total: int = 0
    succeeded: int = 0
    failed: int = 0
    pending: int = 0
    results: list[BatchMaskResult] = Field(default_factory=list)
    detail: str | None = None


def _queued_item_worker(payload: dict) -> dict:
    """Mask one queued item. Runs on a worker thread, not the event loop.

    Each item opens its own Salesforce session rather than sharing one across
    the batch. That costs a token lookup per item (cached by sf_client), and
    buys isolation: a session expiring mid-drain fails that one item instead of
    forcing a whole batch to be re-run, which is what the synchronous
    /mask/batch has to do.
    """
    item = payload["item"]
    req = MaskRequest(
        job_applicant_id=item["job_applicant_id"],
        account_id=item.get("account_id"),
        mask_strings=item.get("mask_strings"),
        watermark_text=payload.get("watermark_text") or "",
        watermark_base64=item.get("watermark_base64") or payload.get("watermark_base64"),
        client_key=payload.get("client_key"),
    )
    try:
        return sf_client.with_session(
            lambda sf: _mask_one(req, sf), client_key=payload.get("client_key")
        ).model_dump()
    except Exception as e:
        return {"status": "error", "detail": f"{type(e).__name__}: {e}"[:300]}


@app.post("/mask/batch/async", response_model=AsyncSubmitResponse,
          dependencies=[Depends(require_api_key)])
async def mask_batch_async_endpoint(req: BatchMaskRequest) -> AsyncSubmitResponse:
    """Queue a batch and return immediately with a job id.

    Use this instead of /mask/batch whenever the caller has more resumes than
    it is willing to hold an HTTP request open for. Salesforce Apex in
    particular cannot: it allows 120 seconds of cumulative callout time per
    transaction, which is roughly ten resumes.

    The queue drains MAX_CONCURRENT items at a time and holds the rest, so
    submitting 200 is safe -- it does not open 200 Salesforce sessions or 200
    LibreOffice processes. Poll GET /mask/jobs/{job_id} for progress.
    """
    if not jobs.configured():
        return AsyncSubmitResponse(
            status="error",
            detail="Async masking is not enabled: REDIS_URL is not configured. "
                   "Use POST /mask/batch for synchronous masking.")
    if not await jobs.ping():
        return AsyncSubmitResponse(
            status="error", detail="Redis is configured but unreachable.")

    job_id = await jobs.submit(
        [item.model_dump() for item in req.items],
        client_key=req.client_key,
        watermark_text=req.watermark_text,
        watermark_base64=req.watermark_base64,
    )
    return AsyncSubmitResponse(status="ok", job_id=job_id, queued=len(req.items))


@app.get("/mask/jobs/{job_id}", response_model=AsyncJobResponse,
         dependencies=[Depends(page_or_api_key)])
async def mask_job_status_endpoint(job_id: str) -> AsyncJobResponse:
    """Progress and per-item results for a queued batch.

    Results accumulate as items finish, so a caller can show partial progress
    rather than waiting for the whole batch. Records expire after MASK_JOB_TTL;
    the masked PDFs themselves live in Salesforce, so this is progress
    reporting rather than a system of record.
    """
    if not jobs.configured():
        return AsyncJobResponse(status="error", job_id=job_id,
                                detail="Async masking is not enabled (REDIS_URL unset).")
    snapshot = await jobs.status(job_id)
    if snapshot is None:
        return AsyncJobResponse(status="error", job_id=job_id,
                                detail="Unknown or expired job_id.")
    return AsyncJobResponse(
        status="ok",
        job_id=job_id,
        job_status=snapshot["status"],
        total=snapshot["total"],
        succeeded=snapshot["succeeded"],
        failed=snapshot["failed"],
        pending=snapshot["pending"],
        results=[BatchMaskResult(job_applicant_id=r["job_applicant_id"],
                                 result=MaskResponse(**r["result"]))
                 for r in snapshot["results"]],
    )


@app.post("/mask/inline", response_model=InlineMaskResponse, dependencies=[Depends(require_api_key)])
def mask_inline_endpoint(req: InlineMaskRequest) -> InlineMaskResponse:
    """Mask a resume PDF handed to us directly — no Salesforce fetch or upload.

    For callers (e.g. Apex) that already have the source PDF bytes and want to
    write the masked result back themselves, rather than pointing us at a
    Salesforce record to fetch from/write to. This is what lets a caller own
    an arbitrary source/destination record shape (e.g. read from one object's
    Notes & Attachments, write to a different object's) without us needing to
    know its object/field API names.
    """
    try:
        pdf_bytes = base64.b64decode(req.resume_base64, validate=True)
    except (binascii.Error, ValueError):
        return InlineMaskResponse(status="error", detail="resume_base64 is not valid base64.")

    watermark_png = None
    if req.watermark_base64:
        try:
            watermark_png = base64.b64decode(req.watermark_base64, validate=True)
        except (binascii.Error, ValueError):
            return InlineMaskResponse(status="error", detail="watermark_base64 is not valid base64.")

    # Same pipeline as /mask: supplied strings are MERGED with detection, not
    # used instead of it -- this endpoint was the last one still replacing.
    try:
        result = _mask_document(pdf_bytes, list(req.mask_strings or []),
                                watermark_png, req.watermark_text)
    except MaskFailure as e:
        return InlineMaskResponse(status="error", detail=str(e))
    except Exception as e:
        return InlineMaskResponse(status="error", detail=f"Masking failed: {e}"[:300])

    stamped = result["watermark_stamped"]
    return InlineMaskResponse(
        status="ok",
        masked_pdf_base64=base64.b64encode(result["bytes"]).decode("ascii"),
        redacted_regions=result["hits"],
        watermark_used=("image:inline_base64" if watermark_png else "text") if stamped else "none",
        detail=result["detail"],
        review=result["review"],
        images_removed=result["images_removed"],
    )


@app.get("/admin/clients", response_model=ClientOrgListResponse,
        dependencies=[Depends(require_admin_api_key)])
def admin_list_clients() -> ClientOrgListResponse:
    return ClientOrgListResponse(status="ok", clients=[
        ClientOrgSummary(**c) for c in sf_client.list_registered_clients()
    ])


@app.put("/admin/clients/{client_key}", response_model=AdminActionResponse,
         dependencies=[Depends(require_admin_api_key)])
def admin_upsert_client(client_key: str, req: ClientOrgUpsertRequest) -> AdminActionResponse:
    """Register or update (rotate credentials for) a client org. Admin-key
    gated, so this is the route to use for credential rotation -- the
    self-service route below is deliberately create-only."""
    try:
        sf_client.register_client(client_key, req.client_id, req.client_secret,
                                  req.token_url, req.instance_url, allow_overwrite=True)
    except sf_client.InvalidIdError as e:
        return AdminActionResponse(status="error", detail=str(e))
    except sf_client.MissingCredentialsError as e:
        return AdminActionResponse(status="error", detail=str(e))
    except sf_client.PostgresNotConfiguredError as e:
        return AdminActionResponse(status="error", detail=str(e))
    except crypto_util.EncryptionKeyError as e:
        return AdminActionResponse(status="error", detail=str(e))
    return AdminActionResponse(status="ok", detail=f"Registered '{client_key}'.")


@app.delete("/admin/clients/{client_key}", response_model=AdminActionResponse,
           dependencies=[Depends(require_admin_api_key)])
def admin_delete_client(client_key: str) -> AdminActionResponse:
    try:
        deleted = sf_client.remove_client(client_key)
    except sf_client.PostgresNotConfiguredError as e:
        return AdminActionResponse(status="error", detail=str(e))
    if not deleted:
        return AdminActionResponse(
            status="error",
            detail=f"'{client_key}' is not DB-managed (not found, or only present in "
                    "SF_CLIENTS_JSON -- remove it from that env var instead).")
    return AdminActionResponse(status="ok", detail=f"Removed '{client_key}'.")


@app.post("/clients/self-register", response_model=AdminActionResponse,
         dependencies=[Depends(page_or_api_key)])
def self_register_client(req: SelfRegisterRequest) -> AdminActionResponse:
    """Client-facing registration: a Salesforce org submits its own Connected
    App credentials directly (e.g. from the /popup 'Connect your org' form),
    no admin round-trip needed. Gated by the same MASK_API_KEY already used
    by /mask -- not ADMIN_API_KEY, since this only ever runs inside a
    Salesforce-embedded page at that same trust boundary. Create-only
    (allow_overwrite=False): a resubmission can't clobber an already-working
    org's credentials, it just fails with a clear "already registered"
    message -- rotation goes through the admin-key-gated PUT route instead.
    """
    try:
        sf_client.register_client(req.client_key, req.client_id, req.client_secret,
                                  req.token_url, req.instance_url, allow_overwrite=False)
    except sf_client.ClientAlreadyRegisteredError:
        return AdminActionResponse(
            status="error",
            detail="This org is already registered. Contact us to rotate credentials.")
    except sf_client.InvalidIdError as e:
        return AdminActionResponse(status="error", detail=str(e))
    except sf_client.MissingCredentialsError as e:
        return AdminActionResponse(status="error", detail=str(e))
    except sf_client.PostgresNotConfiguredError as e:
        return AdminActionResponse(status="error", detail=str(e))
    except crypto_util.EncryptionKeyError as e:
        return AdminActionResponse(status="error", detail=str(e))
    return AdminActionResponse(status="ok", detail=f"Registered '{req.client_key}'.")


class WatermarkContextResponse(BaseModel):
    status: str
    account_id: str | None = Field(
        default=None, description="The Account the watermark applies to.")
    account_ids: list[str] = Field(
        default_factory=list,
        description="Every distinct Account resolved from the supplied Job Applicants. "
                    "More than one means the selection spans clients and the caller has "
                    "to choose which one the upload is for.")
    resolved_from: str = "none"
    configured: bool = False
    scope: str = "none"
    bytes: int = 0
    detail: str | None = None


def _accounts_for(ids: list[str], sf) -> list[str]:
    """Distinct client Accounts of up to 25 Job Applicants."""
    seen: list[str] = []
    for ja_id in ids[:25]:
        try:
            acct = sf_client.resolve_account_id(ja_id, sf=sf)
        except Exception:
            acct = None
        if acct and acct not in seen:
            seen.append(acct)
    return seen


def _page_accounts(claims: dict | None, sf) -> list[str] | None:
    """The Accounts a page token may touch: those of the records it was opened
    for. None means unrestricted (the API key, or a legacy no-selection page)."""
    if claims is None or not claims.get("ids"):
        return None
    return _accounts_for(claims["ids"], sf)


@app.get("/watermark/context", response_model=WatermarkContextResponse)
def watermark_context(job_applicant_ids: str = "", account_id: str = "",
                      client_key: str | None = None,
                      claims: dict | None = Depends(page_or_api_key)) -> WatermarkContextResponse:
    """Which client Account a watermark upload is for, plus its current status.

    The frontend should never make someone type an Account Id it can work out
    for itself: the page is already launched with the selected Job Applicants,
    and each one carries the client Account (SCSCHAMPS__Account__c) that
    /mask uses to pick the watermark. Resolving it here keeps the panel
    consistent with what masking will actually do -- a hand-typed Id could
    disagree with it.

    A selection spanning several clients returns all of them rather than
    silently picking one, because uploading a watermark to the wrong client's
    Account would put one client's branding on another's resumes.
    """
    try:
        sf = sf_client.connect(client_key=client_key)
    except (sf_client.MissingCredentialsError, sf_client.UnknownClientError,
            sf_client.SalesforceAuthenticationError) as e:
        return WatermarkContextResponse(status="error", detail=str(e))

    allowed = _page_accounts(claims, sf)
    resolved: list[str] = []
    resolved_from = "none"
    if account_id.strip():
        if allowed is not None and account_id.strip() not in allowed:
            return WatermarkContextResponse(
                status="error", detail="That Account is not one of the selected profiles' clients.")
        resolved = [account_id.strip()]
        resolved_from = "supplied"
    elif job_applicant_ids.strip():
        # Bounded: the panel only needs to know which client(s) are in play,
        # and a 200-record selection should not mean 200 SOQL round-trips.
        ids = [x for x in re.split(r"[\s,;]+", job_applicant_ids)
               if x and page_auth.allows(claims, x)][:25]
        resolved = _accounts_for(ids, sf)
        resolved_from = "job_applicant" if resolved else "unresolved"

    primary = resolved[0] if len(resolved) == 1 else None
    info = sf_client.watermark_configured(account_id=primary, sf=sf)
    return WatermarkContextResponse(
        status="ok",
        account_id=primary,
        account_ids=resolved,
        resolved_from=resolved_from,
        configured=info["configured"],
        scope=info["scope"],
        bytes=info["bytes"],
        detail=info.get("detail"),
    )


class WatermarkStatusResponse(BaseModel):
    status: str
    configured: bool = False
    scope: str = "none"
    bytes: int = 0
    detail: str | None = None


@app.get("/watermark/status", response_model=WatermarkStatusResponse,
         dependencies=[Depends(page_or_api_key)])
def watermark_status(account_id: str = "", client_key: str | None = None) -> WatermarkStatusResponse:
    """Is a watermark image configured, and at what scope?

    The frontend needs this to state plainly that a client has none, rather
    than leaving the impression one is being applied. Nothing is stamped when
    none is configured -- there is no stand-in text.
    """
    try:
        sf = sf_client.connect(client_key=client_key)
    except (sf_client.MissingCredentialsError, sf_client.UnknownClientError,
            sf_client.SalesforceAuthenticationError) as e:
        return WatermarkStatusResponse(status="error", detail=str(e))
    info = sf_client.watermark_configured(account_id=account_id or None, sf=sf)
    return WatermarkStatusResponse(
        status="ok", configured=info["configured"], scope=info["scope"],
        bytes=info["bytes"], detail=info.get("detail"))


#: Largest watermark upload accepted. A logo is tens of kilobytes; the cap is
#: there so a 40 MB photo cannot be stored and then decoded for every resume.
WATERMARK_MAX_BYTES = 5 * 1024 * 1024


@app.post("/watermark/upload", response_model=WatermarkUploadResponse)
async def watermark_upload(
    account_id: str = Form(..., description="Salesforce Account Id."),
    file: UploadFile = File(..., description="Watermark image (PNG/JPEG)."),
    client_key: str | None = Form(
        default=None,
        description="Which registered Salesforce client/org (SF_CLIENTS_JSON) owns this account."),
    claims: dict | None = Depends(page_or_api_key),
) -> WatermarkUploadResponse:
    """Upload a custom watermark image for a client account.

    The image is stored as a Salesforce File titled 'ResumeWatermark'
    on the Account record. Subsequent /mask calls for that account
    will automatically use this image.

    Supported formats: PNG, JPEG. Recommended max dimensions: 800x800px.
    """
    # Connect first (fail fast before touching the uploaded file). No
    # creds_configured() pre-check -- same reasoning as /mask: it swallowed
    # UnknownClientError into a generic "not configured" message instead of
    # the specific one connect() itself raises, caught below.
    try:
        sf = sf_client.connect(client_key=client_key)
    except (sf_client.MissingCredentialsError, sf_client.UnknownClientError,
            sf_client.SalesforceAuthenticationError) as e:
        return WatermarkUploadResponse(status="error", detail=str(e))

    # A page token may only change the watermark of a client whose profiles it
    # was opened for -- otherwise anyone holding one could brand any client.
    allowed = await asyncio.to_thread(_page_accounts, claims, sf)
    if allowed is not None and account_id.strip() not in allowed:
        return WatermarkUploadResponse(
            status="error", detail="That Account is not one of the selected profiles' clients.")

    contents = await file.read()
    if not contents:
        return WatermarkUploadResponse(status="error", detail="Empty file.")
    if len(contents) > WATERMARK_MAX_BYTES:
        return WatermarkUploadResponse(status="error", detail="Image is larger than 5 MB.")

    # Validate it's an image -- and one that will actually stamp. The magic
    # bytes alone let through a CMYK or otherwise odd file that decoded to
    # nothing at mask time, with the resume still reported as watermarked.
    if not contents.startswith(b"\x89PNG") and not contents.startswith(b"\xff\xd8"):
        return WatermarkUploadResponse(status="error", detail="Only PNG/JPEG images are supported.")
    if mask.prepare_watermark(contents) is None:
        return WatermarkUploadResponse(status="error", detail="The image could not be decoded.")

    filename = file.filename or "watermark.png"
    try:
        new_id = sf_client.upload_watermark_image(account_id, contents, filename, sf=sf)
        return WatermarkUploadResponse(
            status="ok",
            content_version_id=new_id,
            detail=f"Watermark uploaded for account {account_id}.",
        )
    except Exception as e:
        return WatermarkUploadResponse(status="error", detail=str(e)[:200])


#: A Salesforce record Id: 15 characters, or 18 with the case-safety suffix.
_SF_ID_RE = re.compile(r"^[a-zA-Z0-9]{15}(?:[a-zA-Z0-9]{3})?$")

#: Parameters that carry something else entirely. sfURL matters most: it ends
#: in the Organization Id, which is a perfectly well-formed record Id and is
#: not a Job Applicant.
_NOT_ID_PARAMS = frozenset({"uname", "sfurl", "orgurl", "username", "user"})


def _ids_from_any_param(request: Request) -> str:
    """Job Applicant Ids out of whatever the caller called them.

    The documented parameter is sfjobapplicantid, and when the page is opened
    with it everything works. When the page is opened WITHOUT it -- a changed
    Lightning component, a differently-built URL -- the page gets an empty
    selection, the button has nothing to send, and no request reaches the
    server at all. That failure is invisible from this end: the logs show the
    page being fetched and then nothing, which reads like the button being
    broken rather than like the selection never arriving.

    So rather than insist on one spelling, take the ids from any parameter
    whose NAME suggests it holds some, and ignore the ones known to hold
    something else. Names only -- scanning every value would harvest the
    Organization Id out of sfURL.
    """
    found: list[str] = []
    for name, value in request.query_params.multi_items():
        lowered = name.lower()
        if lowered in _NOT_ID_PARAMS:
            continue
        if not any(hint in lowered for hint in ("id", "applicant", "record", "profile")):
            continue
        for token in re.split(r"[\s,;]+", value or ""):
            token = token.strip()
            if token and _SF_ID_RE.match(token) and token not in found:
                found.append(token)
    return ";".join(found)


class LaunchTokenRequest(BaseModel):
    job_applicant_ids: list[str] | str = Field(
        ..., description="The Job Applicants the page is being opened for (list, or ';'-joined).")


class LaunchTokenResponse(BaseModel):
    status: str
    token: str | None = None
    expires_in: int = 0
    detail: str | None = None


@app.post("/page/launch-token", response_model=LaunchTokenResponse,
          dependencies=[Depends(require_api_key)])
def page_launch_token(req: LaunchTokenRequest) -> LaunchTokenResponse:
    """A page token for opening the masking page on these records.

    Called server-to-server by Salesforce (MassMaskingController, through the
    Named Credential that carries X-API-Key), which appends it to the page URL
    as `pt`. Only someone Salesforce let open the page then holds one -- see
    app/page_auth.py.
    """
    raw = req.job_applicant_ids
    ids = raw if isinstance(raw, list) else re.split(r"[\s,;]+", raw or "")
    ids = [i.strip() for i in ids if i and _SF_ID_RE.match(i.strip())]
    if not ids:
        return LaunchTokenResponse(status="error", detail="No valid Job Applicant Ids.")
    return LaunchTokenResponse(status="ok", token=page_auth.mint(ids, launched=True),
                               expires_in=page_auth.ttl_seconds())


_LAUNCH_REQUIRED_HTML = """<!DOCTYPE html><html lang="en"><head><meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>Open from Salesforce</title>
<style>body{font-family:system-ui,sans-serif;background:#f5f7fa;color:#1a1a2e;padding:40px}
.card{max-width:520px;margin:auto;background:#fff;border:1px solid #e2e6ef;border-radius:10px;padding:24px}</style>
</head><body><div class="card"><h2>Open this page from Salesforce</h2>
<p>This link has expired or was not issued by Salesforce. Select the profiles in
Salesforce and click the masking button again.</p></div></body></html>"""


def _page_token_for(request: Request, ids: list[str]) -> tuple[str | None, list[str] | None]:
    """(token, ids) for a page load, or (None, None) when the page must refuse.

    A valid launch token (`pt`) wins and its ids are the selection. Without
    one, a token is minted for the URL's own ids -- unless
    MASK_PAGE_REQUIRE_LAUNCH_TOKEN is on, in which case the page refuses.
    """
    claims = page_auth.verify(request.query_params.get("pt"))
    if claims is not None and claims.get("launch"):
        return request.query_params.get("pt"), claims["ids"]
    if page_auth.launch_token_required():
        return None, None
    return page_auth.mint(ids, launched=False), ids


@app.get("/candidate/MaskProfileIndex", response_class=HTMLResponse)
# The org's own consoles disagree about this path: two of the three Aura
# controllers that launch masking open /candidate/MaskMultipleProfileIndex
# instead, which was never a route here, so those buttons 404 even once their
# host is corrected. The page serves one selection or twenty identically, so
# answering both spellings costs nothing and removes a way to be broken.
@app.get("/candidate/MaskMultipleProfileIndex", response_class=HTMLResponse)
def candidate_mask_profile_index(request: Request, sfjobapplicantid: str = "", uname: str = "",
                                 sfURL: str = "", ids: str = "", orgUrl: str = "") -> HTMLResponse:
    """The Salesforce-embedded masking UI -- Jinja2 templates under
    app/templates/, static CSS/JS under app/static/, served from this same
    FastAPI service so Salesforce's button/Lightning Component can hit this
    exact path directly (no separate frontend deployment/URL to wire up).

    Launched by the massMasking LWC's handleMassMasking() (fetched directly
    from the live org via the Tooling API to confirm the real contract --
    MassMaskingController.generatemassmasking() itself makes no HTTP call,
    it just returns data for this LWC's JS to build the URL from):
      ?sfURL=<the org's SOAP endpoint URL, org id embedded at the end:
              .../services/Soap/c/59.0/{OrganizationId}>
      &uname=<UserInfo.getUserName() -- the Salesforce user viewing the page>
      &sfjobapplicantid=<Job Applicant Ids, SEMICOLON-separated (String.join(ids, ';'))>
    `ids`/`orgUrl` are kept as fallback aliases -- an earlier guess at these
    param names, before the real LWC source was available; harmless to keep
    accepting both shapes. Opened without any of these, the page falls back
    to manual Id entry and a blank Settings tab (see app/static/js/app.js).

    Templates render with the API key server-side (same trust-boundary
    reasoning as /popup: only Salesforce-authenticated users viewing this
    Lightning page reach this HTML at all) so app.js's fetch() calls to
    /mask/batch and /candidate/settings authenticate automatically.
    """
    # Settings persistence is server-side, not client-side: the password/
    # Consumer Secret are never sent back to the browser (write-only,
    # unchanged) -- but what's ALREADY saved (non-secret: is something
    # configured, and which host) is real, useful state the page should
    # show on load instead of a blank form implying nothing is set.
    prefill = (sfjobapplicantid or ids or "").strip() or _ids_from_any_param(request)
    token, token_ids = _page_token_for(
        request, [i for i in re.split(r"[\s,;]+", prefill) if i])
    if token_ids is None:
        return HTMLResponse(_LAUNCH_REQUIRED_HTML, status_code=403)
    if token_ids and request.query_params.get("pt"):
        prefill = ";".join(token_ids)          # a launch token's selection wins
    settings_status = sf_client.default_credentials_status()
    ctx = {
        "uname": uname.strip() or os.environ.get("SF_USERNAME", "").strip(),
        "prefill_ids": prefill,
        # What the page was actually opened with. Shown only when no ids were
        # found, so "nothing is selected" can be told apart from "the
        # selection arrived under a name nobody here expected" without
        # needing the server's logs, which do not record query strings.
        "received_params": ",".join(sorted(request.query_params.keys())),
        "org_url": sfURL or orgUrl,
        # Never the API key itself: this page is served to anyone who loads
        # the URL. A scoped, expiring token instead (app/page_auth.py).
        "page_token": token or "",
        "settings_configured": settings_status["configured"],
        "settings_login_host": settings_status["login_host"],
        "settings_has_client_credentials": settings_status["has_client_credentials"],
    }
    return templates.TemplateResponse(
        request, "candidate_mask_profile_index.html", {"ctx": ctx})


@app.get("/candidate/settings", response_model=CandidateSettingsStatusResponse,
        dependencies=[Depends(page_or_api_key)])
def candidate_settings_status() -> CandidateSettingsStatusResponse:
    """Non-destructive check for whether a Settings-tab save actually
    persisted -- never returns the password or Consumer Secret, only
    whether an override exists and (if so) its login_host. force=True on
    the underlying read so this always reflects the current DB state, not
    a stale up-to-30s-old in-process cache."""
    s = sf_client.default_credentials_status()
    return CandidateSettingsStatusResponse(
        status="ok", configured=s["configured"], login_host=s["login_host"],
        has_client_credentials=s["has_client_credentials"])


@app.post("/candidate/settings", response_model=CandidateSettingsResponse,
         dependencies=[Depends(page_or_api_key)])
def candidate_settings(req: CandidateSettingsRequest) -> CandidateSettingsResponse:
    """Save the default (no client_key) Salesforce connection's
    password/security-token and optional Connected App Consumer Key/Secret,
    submitted from /candidate/MaskProfileIndex's "User Settings" tab.

    SF_USERNAME itself is NOT settable here -- it stays a Railway env var
    (shown read-only on the form); this only overrides
    password/token/consumer-key/secret/domain, encrypted at rest in
    Postgres (same crypto_util pattern as the multi-org registry) so it
    survives without a redeploy. Always overwrites the single stored row --
    there's no per-org "already registered" concept here.
    """
    try:
        sf_client.register_default_credentials(
            req.password, req.client_key, req.client_secret, req.login_host)
    except sf_client.MissingCredentialsError as e:
        return CandidateSettingsResponse(status="error", detail=str(e))
    except sf_client.PostgresNotConfiguredError as e:
        return CandidateSettingsResponse(status="error", detail=str(e))
    except crypto_util.EncryptionKeyError as e:
        return CandidateSettingsResponse(status="error", detail=str(e))
    return CandidateSettingsResponse(status="ok", detail="Settings saved.")


@app.delete("/candidate/settings", response_model=CandidateSettingsResponse,
           dependencies=[Depends(page_or_api_key)])
def candidate_settings_delete() -> CandidateSettingsResponse:
    """Clear the default-connection override, reverting to the static SF_*
    env vars. The DB override always wins over env vars while it exists, so
    this is the only way back short of hand-deleting the Postgres row --
    needed the moment a bad Settings-tab save (wrong password, garbage
    Consumer Key/Secret) breaks the live connection until it's cleared. Same
    X-API-Key trust boundary as the POST above: whoever can break the
    connection via Settings can also revert it.
    """
    try:
        deleted = sf_client.remove_default_credentials()
    except sf_client.PostgresNotConfiguredError as e:
        return CandidateSettingsResponse(status="error", detail=str(e))
    if not deleted:
        return CandidateSettingsResponse(status="error", detail="No stored settings to clear.")
    return CandidateSettingsResponse(status="ok", detail="Settings cleared -- using env-configured credentials again.")


@app.get("/popup", response_class=HTMLResponse)
def popup_page(request: Request) -> HTMLResponse:
    """HTML popup page for Salesforce embed (Lightning Component / iframe).

    Shows: watermark upload form, job applicants table, Mask Profile button.
    Was returning a bare str, which FastAPI JSON-encodes by default (content-type
    application/json) -- the iframe would render escaped JSON text, not the page.

    It used to have MASK_API_KEY templated into it -- and it is served without
    authentication, so anyone loading the URL got the key. It now carries a
    page token (app/page_auth.py) like the masking page does.
    """
    token, _ = _page_token_for(request, [])
    if token is None and page_auth.launch_token_required():
        return HTMLResponse(_LAUNCH_REQUIRED_HTML, status_code=403)
    html = _POPUP_HTML.replace("__PAGE_TOKEN__", token or "")
    return HTMLResponse(content=html)


_POPUP_HTML = """<!DOCTYPE html>
<html lang="en">
<head><meta charset="UTF-8"><meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Mask Profile</title>
<style>
  * { box-sizing: border-box; margin: 0; padding: 0; }
  body { font-family: -apple-system, system-ui, sans-serif; background: #f5f7fa; color: #1a1a2e; padding: 24px; }
  h1 { font-size: 22px; margin-bottom: 16px; color: #1a1a2e; font-weight: 600; }

  .card { background: #fff; border: 1px solid #e2e6ef; border-radius: 10px; padding: 20px; margin-bottom: 16px; box-shadow: 0 1px 3px rgba(0,0,0,0.04); }
  .card-title { font-size: 14px; color: #6b7280; text-transform: uppercase; letter-spacing: 0.5px; margin-bottom: 12px; font-weight: 600; }

  .btn { display: inline-block; padding: 10px 24px; border-radius: 8px; border: none; cursor: pointer; font-size: 14px; font-weight: 600; text-align: center; width: 100%; }
  .btn-primary { background: #2563eb; color: white; }
  .btn-primary:hover { background: #1d4ed8; }
  .btn-primary:disabled { background: #93b4f5; cursor: not-allowed; }

  table { width: 100%; border-collapse: collapse; }
  th { padding: 10px 12px; text-align: left; font-size: 12px; color: #6b7280; text-transform: uppercase; letter-spacing: 0.5px; border-bottom: 2px solid #e2e6ef; font-weight: 600; }
  td { padding: 10px 12px; border-bottom: 1px solid #f0f2f5; font-size: 13px; color: #374151; }
  .empty { padding: 24px; text-align: center; color: #9ca3af; font-size: 13px; }

  .status { padding: 3px 10px; border-radius: 12px; font-size: 12px; font-weight: 500; display: inline-block; }
  .status-pending { background: #fef3c7; color: #92400e; }
  .status-done { background: #d1fae5; color: #065f46; }
  .status-failed { background: #fee2e2; color: #991b1b; }

  .file-upload { border: 2px dashed #d1d5db; border-radius: 8px; padding: 20px; text-align: center; cursor: pointer; margin-bottom: 12px; }
  .file-upload:hover { border-color: #2563eb; background: #f0f4ff; }

  #preview-img { max-width: 200px; max-height: 80px; margin: 8px auto; display: none; border: 1px solid #e2e6ef; border-radius: 4px; }
  .success { color: #065f46; background: #d1fae5; padding: 10px 14px; border-radius: 6px; margin-top: 10px; font-size: 13px; display: none; }
  .error { color: #991b1b; background: #fee2e2; padding: 10px 14px; border-radius: 6px; margin-top: 10px; font-size: 13px; display: none; }

  input, select { width: 100%; padding: 8px 12px; border: 1px solid #d1d5db; border-radius: 6px; font-size: 14px; margin-bottom: 10px; }
  input:focus { outline: none; border-color: #2563eb; box-shadow: 0 0 0 2px rgba(37,99,235,0.15); }
  label { display: block; font-size: 12px; color: #6b7280; margin-bottom: 4px; font-weight: 500; }
</style>
</head>
<body>

<h1>Mask Profile</h1>

<!-- Connect Your Org -->
<div class="card">
  <div class="card-title">Connect Your Org</div>
  <p style="font-size:13px;color:#6b7280;margin-bottom:12px;">
    One-time setup: register this org's Connected App so /mask calls know which
    Salesforce credentials to use. Skip this if your org is already connected.
  </p>
  <label for="connect-org-id">Organization Id</label>
  <input type="text" id="connect-org-id" placeholder="e.g. 00D5f000000ABCDEAU (Setup &gt; Company Information, or {!$Organization.Id} if embedded via Lightning/Visualforce)" />
  <label for="connect-client-id">Consumer Key</label>
  <input type="text" id="connect-client-id" placeholder="Connected App Consumer Key" />
  <label for="connect-client-secret">Consumer Secret</label>
  <input type="password" id="connect-client-secret" placeholder="Connected App Consumer Secret" />
  <label for="connect-token-url">Token URL</label>
  <input type="text" id="connect-token-url" placeholder="https://yourorg.my.salesforce.com/services/oauth2/token" />
  <label for="connect-instance-url">Instance URL</label>
  <input type="text" id="connect-instance-url" placeholder="https://yourorg.my.salesforce.com" />
  <button class="btn btn-primary" id="connect-org-btn">Connect Org</button>
  <div id="connect-org-success" class="success"></div>
  <div id="connect-org-error" class="error"></div>
</div>

<!-- Watermark Upload -->
<div class="card">
  <div class="card-title">Upload Watermark</div>
  <label for="account-id">Account ID</label>
  <input type="text" id="account-id" placeholder="Salesforce Account Id" />
  <div class="file-upload" id="upload-zone">
    <p style="color:#6b7280;font-size:14px;margin-bottom:4px;">Click to upload custom watermark</p>
    <p style="color:#9ca3af;font-size:12px;">PNG or JPEG — recommended 800x800px</p>
    <input type="file" id="file-input" accept="image/png,image/jpeg" style="display:none" />
  </div>
  <img id="preview-img" />
  <button class="btn btn-primary" id="upload-btn" disabled>Upload Watermark</button>
  <div id="upload-success" class="success"></div>
  <div id="upload-error" class="error"></div>
</div>

<!-- Job Applicants -->
<div class="card">
  <div class="card-title">Job Applicant</div>
  <table><thead><tr>
    <th>Job Applicant</th><th>Status</th>
  </tr></thead><tbody id="applicants-table">
    <tr><td colspan="2" class="empty">No status found!</td></tr>
  </tbody></table>
</div>

<!-- Mask Profile Button -->
<div class="card" style="text-align:center;">
  <p style="font-size:13px;color:#6b7280;margin-bottom:12px;">Click Below To Mask Candidate Profile:</p>
  <button class="btn btn-primary" id="mask-btn">Mask Profile</button>
  <div id="mask-success" class="success"></div>
  <div id="mask-error" class="error"></div>
</div>

<script>
const SF = window.location.origin;
const PAGE_TOKEN = "__PAGE_TOKEN__";  // server-templated, short-lived; never the API key
const authHeaders = PAGE_TOKEN ? {'X-Page-Token': PAGE_TOKEN} : {};

// Connect Your Org (self-service credential registration)
document.getElementById('connect-org-btn').addEventListener('click', async () => {
  const body = {
    client_key: document.getElementById('connect-org-id').value.trim(),
    client_id: document.getElementById('connect-client-id').value.trim(),
    client_secret: document.getElementById('connect-client-secret').value.trim(),
    token_url: document.getElementById('connect-token-url').value.trim(),
    instance_url: document.getElementById('connect-instance-url').value.trim(),
  };
  ['connect-org-success','connect-org-error'].forEach(id => document.getElementById(id).style.display = 'none');
  const btn = document.getElementById('connect-org-btn');
  btn.disabled = true; btn.textContent = 'Connecting...';
  try {
    const r = await fetch(SF + '/clients/self-register', {
      method: 'POST', headers: Object.assign({'Content-Type':'application/json'}, authHeaders),
      body: JSON.stringify(body),
    });
    const d = await r.json();
    if (d.status === 'ok') {
      document.getElementById('connect-org-success').textContent = '✅ Org connected!';
      document.getElementById('connect-org-success').style.display = 'block';
    } else {
      document.getElementById('connect-org-error').textContent = '❌ ' + (d.detail || 'Failed');
      document.getElementById('connect-org-error').style.display = 'block';
    }
  } catch(e) {
    document.getElementById('connect-org-error').textContent = '❌ ' + e.message;
    document.getElementById('connect-org-error').style.display = 'block';
  } finally {
    btn.disabled = false; btn.textContent = 'Connect Org';
  }
});

// File upload
const uploadZone = document.getElementById('upload-zone');
const fileInput = document.getElementById('file-input');
const previewImg = document.getElementById('preview-img');
const accountId = document.getElementById('account-id');
const uploadBtn = document.getElementById('upload-btn');

uploadZone.addEventListener('click', () => fileInput.click());
fileInput.addEventListener('change', () => {
  const f = fileInput.files[0];
  if (!f) return;
  const r = new FileReader();
  r.onload = e => { previewImg.src = e.target.result; previewImg.style.display = 'block'; };
  r.readAsDataURL(f);
  uploadBtn.disabled = !accountId.value.trim();
});
accountId.addEventListener('input', () => {
  uploadBtn.disabled = !(accountId.value.trim() && fileInput.files.length);
});

uploadBtn.addEventListener('click', async () => {
  const fd = new FormData();
  fd.append('account_id', accountId.value.trim());
  fd.append('file', fileInput.files[0]);
  ['upload-success','upload-error'].forEach(id => document.getElementById(id).style.display = 'none');
  uploadBtn.disabled = true; uploadBtn.textContent = 'Uploading...';
  try {
    const r = await fetch(SF + '/watermark/upload', {method:'POST', headers: authHeaders, body:fd});
    const d = await r.json();
    if (d.status === 'ok') {
      document.getElementById('upload-success').textContent = '✅ Watermark uploaded!';
      document.getElementById('upload-success').style.display = 'block';
    } else {
      document.getElementById('upload-error').textContent = '❌ ' + (d.detail || 'Failed');
      document.getElementById('upload-error').style.display = 'block';
    }
  } catch(e) {
    document.getElementById('upload-error').textContent = '❌ ' + e.message;
    document.getElementById('upload-error').style.display = 'block';
  } finally {
    uploadBtn.disabled = false; uploadBtn.textContent = 'Upload Watermark';
  }
});

// Mask Profile
document.getElementById('mask-btn').addEventListener('click', async () => {
  ['mask-success','mask-error'].forEach(id => document.getElementById(id).style.display = 'none');
  const btn = document.getElementById('mask-btn');
  btn.disabled = true; btn.textContent = 'Masking...';
  try {
    const r = await fetch(SF + '/mask', {
      method:'POST', headers: Object.assign({'Content-Type':'application/json'}, authHeaders),
      body: JSON.stringify({
        job_applicant_id: document.querySelector('#applicants-table td')?.textContent || 'demo_id',
        account_id: accountId.value.trim() || null,
      }),
    });
    const d = await r.json();
    if (d.status === 'ok') {
      document.getElementById('mask-success').textContent = '✅ Masked — ' + d.redacted_regions + ' regions, watermark: ' + d.watermark_used;
      document.getElementById('mask-success').style.display = 'block';
    } else {
      document.getElementById('mask-error').textContent = '❌ ' + (d.detail || 'Failed');
      document.getElementById('mask-error').style.display = 'block';
    }
  } catch(e) {
    document.getElementById('mask-error').textContent = '❌ ' + e.message;
    document.getElementById('mask-error').style.display = 'block';
  } finally {
    btn.disabled = false; btn.textContent = 'Mask Profile';
  }
});
</script>
</body>
</html>"""