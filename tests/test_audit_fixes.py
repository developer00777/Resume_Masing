"""Regression tests for the masker/watermarker audit of 2026-12-01.

Each test pins one defect that was demonstrated on a synthetic PDF before the
fix, with the numbers it showed then in its docstring.
"""
import os
import sys
import time

import pymupdf as fitz
import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from app import mask, ocr, page_auth, pii, residual, server, sf_client  # noqa: E402
from tests.test_server import _install_mocks  # noqa: E402

PHONE = "+91 98765 43210"
EMAIL = "rahul.sharma@example.com"


def _pdf(lines, extra=None, pages=1):
    d = fitz.open()
    for i in range(pages):
        p = d.new_page(width=595, height=842)
        for x, y, s, *rest in (lines if i == 0 else []):
            p.insert_text((x, y), s, fontsize=rest[0] if rest else 11, fontname="helv")
    if extra:
        extra(d)
    return d.tobytes()


def _text(pdf):
    d = fitz.open(stream=pdf, filetype="pdf")
    return " / ".join(p.get_text().replace("\n", " / ") for p in d)


# --- label absorption --------------------------------------------------------

def test_label_above_does_not_take_the_line_above():
    """'Address: Bangalore, Karnataka' over an unlabelled email came out 'ka'."""
    b = _pdf([(72, 100, "Address: Bangalore, Karnataka"), (72, 114, EMAIL)])
    out = _text(mask.mask_pdf_bytes(b, [EMAIL])[0])
    assert "Address: Bangalore, Karnataka" in out
    assert "rahul" not in out


def test_a_real_label_above_still_goes():
    b = _pdf([(72, 100, "E-mail:"), (72, 114, EMAIL), (72, 140, "Skills: Python")])
    out = _text(mask.mask_pdf_bytes(b, [EMAIL])[0])
    assert "mail" not in out.lower() and "Skills: Python" in out


@pytest.mark.parametrize("line, kept", [
    (f"Email: {EMAIL}      Current Location: Pune", "Current Location: Pune"),
    (f"Email: {EMAIL}      Address: 12 MG Road, Pune", "Address: 12 MG Road, Pune"),
    (f"Mobile: {PHONE}      Permanent Address: Pune", "Permanent Address: Pune"),
])
def test_forward_walk_leaves_the_next_fields_label(line, kept):
    """Rightward absorption ate 'Current', 'Address:', 'Permanent Address:'."""
    out = _text(mask.mask_pdf_bytes(_pdf([(40, 100, line, 10)]), [PHONE, EMAIL])[0])
    assert kept in out
    assert "98765" not in out and "rahul" not in out
    assert "Email" not in out and "Mobile" not in out


def test_trailing_annotation_still_goes():
    out = _text(mask.mask_pdf_bytes(_pdf([(40, 100, f"Phone: {PHONE} (Mobile)", 10)]), [PHONE])[0])
    assert "Mobile" not in out and "Phone" not in out


# --- fill colour -------------------------------------------------------------

def _mean_rgb(pdf, clip):
    pm = fitz.open(stream=pdf, filetype="pdf")[0].get_pixmap(clip=clip, dpi=36)
    n = len(pm.samples) // 3
    return tuple(sum(pm.samples[i::3]) / n for i in range(3))


def test_redaction_on_a_coloured_header_keeps_the_header_colour():
    """White fill turned the navy row (31,56,99) into ~(201,207,218)."""
    d = fitz.open(); p = d.new_page(width=595, height=842)
    p.draw_rect(fitz.Rect(0, 0, 595, 120), color=None, fill=(0.12, 0.22, 0.39))
    p.insert_text((40, 90), f"Mobile: {PHONE}", fontsize=11, color=(1, 1, 1))
    out, hits = mask.mask_pdf_bytes(d.tobytes(), [PHONE])
    r, g, b = _mean_rgb(out, fitz.Rect(40, 80, 200, 94))
    assert hits and r < 60 and b < 130 and "98765" not in _text(out)


def test_redaction_on_white_is_still_white():
    out, _ = mask.mask_pdf_bytes(_pdf([(40, 90, f"Mobile: {PHONE}")]), [PHONE])
    assert min(_mean_rgb(out, fitz.Rect(40, 80, 200, 94))) > 250


# --- corner images -----------------------------------------------------------

def _png(value=90, size=120):
    pix = fitz.Pixmap(fitz.csRGB, fitz.IRect(0, 0, size, size), False)
    pix.clear_with(value)
    return pix.tobytes("png")


def test_top_right_image_on_page_two_is_left_alone():
    """A chart at the top-right of page 2 was blanked and counted as a hit."""
    chart = _png()

    def extra(d):
        d[1].insert_text((72, 300), "Certifications continue here.")
        d[1].insert_image(fitz.Rect(400, 60, 520, 180), stream=chart)
    report = {}
    out, hits = mask.mask_pdf_bytes(_pdf([(72, 100, "Page one")], extra, pages=2), [], report=report)
    pm = fitz.open(stream=out, filetype="pdf")[1].get_pixmap(clip=fitz.Rect(400, 60, 520, 180), dpi=36)
    assert sum(pm.samples) / len(pm.samples) < 120
    assert hits == 0 and report["images_removed"] == 0


def test_the_same_agency_logo_goes_from_every_page():
    logo = _png(60, 80)

    def extra(d):
        for p in d:
            p.insert_image(fitz.Rect(470, 30, 550, 110), stream=logo)
    report = {}
    out, hits = mask.mask_pdf_bytes(_pdf([(72, 300, "Body")], extra, pages=2), [], report=report)
    assert report["images_removed"] == 2 and hits == 0


# --- residual id labels -------------------------------------------------------

@pytest.mark.parametrize("line", ["Policy No: 9123456780", "Application No. 7123456789",
                                  "Bank A/c 9876543210", "PF No: 8123456789", "PNR 6123456789",
                                  "Membership No 9123456780"])
def test_ten_digit_ids_behind_id_labels_are_kept(line):
    assert not pii.scan_phones(line)


@pytest.mark.parametrize("line", ["Mobile No: 9876543210", "Contact Number: 9876543210",
                                  "Ph. No. 9876543210", "Alt. Mobile No 9876543210",
                                  "WhatsApp No: 9876543210", "reach me on my No: 9876543210",
                                  "Office No. 9876543210", "Father's No: 9876543210"])
def test_phone_labels_are_still_phones(line):
    assert pii.scan_phones(line)


# --- non-page PII -------------------------------------------------------------

def test_form_fields_comments_bookmarks_and_xmp_are_scrubbed():
    def extra(d):
        p = d[0]
        w = fitz.Widget(); w.field_type = fitz.PDF_WIDGET_TYPE_TEXT; w.field_name = "contact"
        w.field_value = EMAIL; w.rect = fitz.Rect(72, 200, 320, 220); p.add_widget(w)
        p.add_text_annot((400, 400), f"Reach me at {EMAIL}")
        d.set_toc([[1, f"Contact {EMAIL}", 1]])
        d.set_xml_metadata('<x:xmpmeta xmlns:x="adobe:ns:meta/"><rdf:RDF xmlns:rdf="http://www.w3.org/'
                           '1999/02/22-rdf-syntax-ns#"><rdf:Description xmlns:dc="http://purl.org/dc/'
                           f'elements/1.1/"><dc:creator>{EMAIL}</dc:creator></rdf:Description>'
                           '</rdf:RDF></x:xmpmeta>')
    out, _ = mask.mask_pdf_bytes(_pdf([(72, 100, f"Email: {EMAIL}")], extra), [EMAIL])
    d = fitz.open(stream=out, filetype="pdf")
    assert not [w for w in d[0].widgets() if EMAIL in (w.field_value or "")]
    assert not [a for a in d[0].annots() if EMAIL in (a.info.get("content") or "")]
    assert EMAIL not in str(d.get_toc())
    assert EMAIL not in (d.get_xml_metadata() or "")


def test_password_protected_pdf_is_a_clear_error():
    d = fitz.open(stream=_pdf([(72, 100, f"Mobile: {PHONE}")]), filetype="pdf")
    locked = d.tobytes(encryption=fitz.PDF_ENCRYPT_AES_256, user_pw="u", owner_pw="o")
    with pytest.raises(mask.EncryptedPdfError):
        mask.mask_pdf_bytes(locked, [PHONE])


# --- watermark image ------------------------------------------------------------

def _logo(cs, alpha, bg, fg, fmt):
    p = fitz.Pixmap(cs, fitz.IRect(0, 0, 400, 200), alpha)
    p.set_rect(p.irect, bg)               # not clear_with(): it fills K/alpha too
    p.set_rect(fitz.IRect(100, 50, 300, 150), fg)
    return p.tobytes(fmt)


def _painted(pix):
    a = pix.samples[pix.n - 1::pix.n]
    return sum(1 for v in a if v) / len(a), max(a)


def test_cmyk_logo_is_converted_and_faded():
    """A CMYK source came back n=5, alpha 255 everywhere: an opaque block."""
    src = _logo(fitz.csCMYK, False, (0, 0, 0, 0), (255, 120, 0, 40), "pam")
    pix = mask.prepare_watermark(src)
    assert pix is not None and pix.n == 4
    painted, max_alpha = _painted(pix)
    assert painted < 0.5 and max_alpha <= 45


def test_rgba_logo_with_opaque_white_background_is_knocked_out():
    """Painted 100% of the rectangle instead of the 25% that is logo."""
    src = _logo(fitz.csRGB, True, (255, 255, 255, 255), (20, 74, 138, 255), "png")
    painted, _ = _painted(mask.prepare_watermark(src))
    assert 0.2 < painted < 0.3


def test_real_transparency_is_still_trusted():
    p = fitz.Pixmap(fitz.csRGB, fitz.IRect(0, 0, 100, 100), True)
    p.set_rect(p.irect, (0, 0, 0, 0))
    p.set_rect(fitz.IRect(20, 20, 80, 80), (250, 250, 250, 255))   # a white logo on clear
    painted, _ = _painted(mask.prepare_watermark(p.tobytes("png")))
    assert 0.3 < painted < 0.4


def test_large_logo_is_shrunk_and_cached():
    big = fitz.Pixmap(fitz.csRGB, fitz.IRect(0, 0, 2400, 2400), False)
    big.clear_with(255)
    big.set_rect(fitz.IRect(600, 600, 1800, 1800), (20, 74, 138))
    src = big.tobytes("png")
    t = time.perf_counter(); pix = mask.prepare_watermark(src, 0.2); first = time.perf_counter() - t
    t = time.perf_counter(); mask.prepare_watermark(src, 0.2); second = time.perf_counter() - t
    assert max(pix.width, pix.height) <= mask.WATERMARK_MAX_SIDE
    assert second < first


def test_undecodable_watermark_is_reported_as_not_stamped():
    report = {}
    mask.mask_pdf_bytes(_pdf([(72, 100, "x")]), [], watermark_png=b"<svg/>", report=report)
    assert report["watermark_stamped"] is False


# --- global watermark never another client's ----------------------------------

class _FakeSF:
    sf_instance = "test.my.salesforce.com"

    def __init__(self, versions, links):
        self.versions, self.links = versions, links

    def query(self, soql):
        if "FROM ContentDocumentLink" in soql and "LinkedEntityId =" in soql:
            acct = soql.split("LinkedEntityId = '")[1].split("'")[0]
            return {"records": [{"ContentDocumentId": d} for d, e in self.links if e == acct]}
        if "FROM ContentDocumentLink" in soql:
            return {"records": [{"ContentDocumentId": d, "LinkedEntityId": e} for d, e in self.links]}
        if "ContentDocumentId IN" in soql:
            ids = soql.split("IN (")[1].split(")")[0]
            return {"records": [v for v in self.versions if f"'{v['ContentDocumentId']}'" in ids]}
        return {"records": list(self.versions)}


def test_client_without_a_watermark_never_gets_another_clients(monkeypatch):
    """The 'global' fallback was the newest ResumeWatermark of ANY Account."""
    sf_client.invalidate_watermark_cache()
    sf = _FakeSF(versions=[{"Id": "v1", "VersionData": "/acme", "ContentDocumentId": "069A"}],
                 links=[("069A", "001ACMEACMEACME")])
    monkeypatch.setattr(sf_client, "_download_version_data", lambda sf, path: path.encode())
    assert sf_client.fetch_watermark(account_id="001OTHEROTHEROT", sf=sf) is None
    sf_client.invalidate_watermark_cache()
    assert sf_client.fetch_watermark(account_id="001ACMEACMEACME", sf=sf) == (b"/acme", "account")


def test_a_watermark_on_no_account_is_the_global_one(monkeypatch):
    sf_client.invalidate_watermark_cache()
    sf = _FakeSF(versions=[{"Id": "v1", "VersionData": "/acme", "ContentDocumentId": "069A"},
                           {"Id": "v2", "VersionData": "/house", "ContentDocumentId": "069B"}],
                 links=[("069A", "001ACMEACMEACME"), ("069B", "005USERUSERUSER")])
    monkeypatch.setattr(sf_client, "_download_version_data", lambda sf, path: path.encode())
    assert sf_client.fetch_watermark(account_id="001OTHEROTHEROT", sf=sf) == (b"/house", "global")


# --- server pipeline -------------------------------------------------------------

def test_watermark_used_is_none_when_the_image_did_not_stamp(monkeypatch):
    _install_mocks(monkeypatch)
    monkeypatch.setattr(server.sf_client, "fetch_watermark",
                        lambda account_id=None, sf=None: (b"<svg/>", "account"))
    body = TestClient(server.app).post("/mask", json={
        "job_applicant_id": "a0X000000000001", "mask_strings": [EMAIL]}).json()
    assert body["status"] == "ok" and body["watermark_used"] == "none"
    assert "watermark" in (body["detail"] or "")


def test_watermark_read_failure_fails_the_resume(monkeypatch):
    captured = _install_mocks(monkeypatch)

    def boom(account_id=None, sf=None):
        raise RuntimeError("INVALID_FIELD: something permanent")
    monkeypatch.setattr(server.sf_client, "fetch_watermark", boom)
    body = TestClient(server.app).post("/mask", json={
        "job_applicant_id": "a0X000000000001", "mask_strings": [EMAIL]}).json()
    assert body["status"] == "error" and "watermark" in body["detail"]
    assert "pdf_bytes" not in captured


def test_contact_value_missing_from_resume_is_flagged_for_review(monkeypatch):
    _install_mocks(monkeypatch)
    body = TestClient(server.app).post("/mask", json={
        "job_applicant_id": "a0X000000000001",
        "mask_strings": ["nobody.here@example.org"]}).json()
    assert body["status"] == "ok" and body["review"] == ["email"]


def test_post_mask_leak_guard_refuses_to_upload(monkeypatch):
    captured = _install_mocks(monkeypatch)
    monkeypatch.setattr(server.mask, "mask_pdf_bytes",
                        lambda pdf, strings, **kw: (pdf, 0))   # a masker that removes nothing
    body = TestClient(server.app).post("/mask", json={
        "job_applicant_id": "a0X000000000001", "mask_strings": [EMAIL]}).json()
    assert body["status"] == "error" and "not saved" in body["detail"]
    assert "pdf_bytes" not in captured


def test_inline_merges_supplied_strings_with_detection():
    """/mask/inline used the supplied strings INSTEAD of detection."""
    import base64
    b = _pdf([(72, 100, f"Email: {EMAIL}"), (72, 120, "Alt email: second.one@example.org")])
    body = TestClient(server.app).post("/mask/inline", json={
        "resume_base64": base64.b64encode(b).decode(), "mask_strings": [EMAIL]}).json()
    out = _text(base64.b64decode(body["masked_pdf_base64"]))
    assert "second.one" not in out and "rahul" not in out


# --- page tokens -----------------------------------------------------------------

def test_page_token_is_scoped_to_its_records(monkeypatch):
    _install_mocks(monkeypatch)
    token = page_auth.mint(["a0X000000000001"], launched=True)
    c = TestClient(server.app, headers={"X-API-Key": ""})
    ok = c.post("/mask", json={"job_applicant_id": "a0X000000000001", "mask_strings": [EMAIL]},
                headers={"X-Page-Token": token}).json()
    assert ok["status"] == "ok"
    other = c.post("/mask", json={"job_applicant_id": "a0X000000000002", "mask_strings": [EMAIL]},
                   headers={"X-Page-Token": token}).json()
    assert other["status"] == "error" and "not opened for" in other["detail"]
    batch = c.post("/mask/batch", json={"items": [{"job_applicant_id": "a0X000000000002"}]},
                   headers={"X-Page-Token": token}).json()
    assert batch["status"] == "error"


def test_page_token_cannot_reach_api_key_only_routes():
    token = page_auth.mint(["a0X000000000001"], launched=True)
    c = TestClient(server.app, headers={"X-API-Key": ""})
    r = c.post("/mask/inline", json={"resume_base64": "AA=="}, headers={"X-Page-Token": token})
    assert r.status_code == 401
    r = c.post("/page/launch-token", json={"job_applicant_ids": ["a0X000000000001"]},
               headers={"X-Page-Token": token})
    assert r.status_code == 401


def test_forged_or_expired_tokens_are_refused(monkeypatch):
    c = TestClient(server.app, headers={"X-API-Key": ""})
    good = page_auth.mint(["a0X000000000001"], launched=True)
    forged = good[:-2] + ("AA" if not good.endswith("AA") else "BB")
    expired = page_auth.mint(["a0X000000000001"], launched=True, ttl=-10)
    for t in (forged, expired, "garbage"):
        assert c.get("/watermark/status", headers={"X-Page-Token": t}).status_code == 401


def test_launch_token_endpoint_and_required_mode(monkeypatch):
    c = TestClient(server.app)
    body = c.post("/page/launch-token", json={"job_applicant_ids": "a0X000000000001;a0X000000000002"}).json()
    assert body["status"] == "ok" and page_auth.verify(body["token"])["ids"] == [
        "a0X000000000001", "a0X000000000002"]

    monkeypatch.setenv("MASK_PAGE_REQUIRE_LAUNCH_TOKEN", "1")
    assert c.get("/candidate/MaskProfileIndex?sfjobapplicantid=a0X000000000001").status_code == 403
    page = c.get(f"/candidate/MaskProfileIndex?pt={body['token']}")
    assert page.status_code == 200 and "a0X000000000001;a0X000000000002" in page.text
    assert c.get("/popup").status_code == 403


def test_watermark_upload_with_a_page_token_is_limited_to_its_clients(monkeypatch):
    _install_mocks(monkeypatch)
    monkeypatch.setattr(server.sf_client, "resolve_account_id", lambda jaid, sf=None: "001AAAAAAAAAAAA")
    monkeypatch.setattr(server.sf_client, "upload_watermark_image",
                        lambda acct, data, name, sf=None: "068000000000001AAA")
    token = page_auth.mint(["a0X000000000001"], launched=True)
    c = TestClient(server.app, headers={"X-API-Key": ""})
    png = _png(30, 40)
    other = c.post("/watermark/upload", data={"account_id": "001BBBBBBBBBBBB"},
                   files={"file": ("w.png", png, "image/png")}, headers={"X-Page-Token": token}).json()
    assert other["status"] == "error"
    mine = c.post("/watermark/upload", data={"account_id": "001AAAAAAAAAAAA"},
                  files={"file": ("w.png", png, "image/png")}, headers={"X-Page-Token": token}).json()
    assert mine["status"] == "ok"


# --- OCR -----------------------------------------------------------------------

needs_tesseract = pytest.mark.skipif(not ocr.available(), reason="tesseract not installed")


def _render_png(text_lines, w=360, h=70):
    d = fitz.open(); p = d.new_page(width=w, height=h)
    for i, t in enumerate(text_lines):
        p.insert_text((10, 25 + 24 * i), t, fontsize=14)
    return p.get_pixmap(dpi=200).tobytes("png")


@needs_tesseract
def test_contact_details_inside_an_image_are_found_and_removed(monkeypatch):
    """A header image carrying the phone/email on an ordinary text page:
    needs_ocr() said no, nothing was redacted, and it shipped as ok."""
    captured = _install_mocks(monkeypatch)
    img = _render_png([f"Mob: {PHONE}", EMAIL])
    body = [(72, 160 + 14 * i, "Managed a team of five engineers delivering payment features.")
            for i in range(10)]

    def extra(d):
        d[0].insert_image(fitz.Rect(40, 40, 400, 110), stream=img)
    pdf = _pdf(body, extra)
    monkeypatch.setattr(server.sf_client, "fetch_resume_pdf", lambda jaid, sf=None: (pdf, "pdf"))
    resp = TestClient(server.app).post("/mask", json={
        "job_applicant_id": "a0X000000000001", "mask_strings": [PHONE, EMAIL]}).json()
    assert resp["status"] == "ok", resp
    assert resp["review"] == [] and resp["redacted_regions"] >= 2
    # The pixels are gone: OCR of the delivered page no longer finds them.
    out = fitz.open(stream=captured["pdf_bytes"], filetype="pdf")
    wanted, found = mask.find_known(out, [PHONE, EMAIL])
    assert not found
    check, _, _ = ocr.ensure_text_layer(captured["pdf_bytes"], [], force=[0])
    _, found = mask.find_known(fitz.open(stream=check, filetype="pdf"), [PHONE, EMAIL])
    assert not found


@needs_tesseract
@pytest.mark.parametrize("rotation", [90, 180, 270])
def test_rotated_scan_is_read_and_masked(rotation):
    """Rotated scans were never OCR'd and always failed as unreadable."""
    d = fitz.open(); p = d.new_page(width=595, height=842)
    p.insert_text((72, 100), f"Mobile: {PHONE}", fontsize=14)
    p.insert_text((72, 130), f"Email: {EMAIL}", fontsize=14)
    p.insert_text((72, 160), "Experience: Senior Engineer, 2019 - 2023", fontsize=14)
    img = p.get_pixmap(dpi=200).tobytes("png")
    # How a rotated scan arrives: the picture stored turned the other way in
    # the page's own space, and /Rotate turning it back upright for display.
    w, h = (842, 595) if rotation in (90, 270) else (595, 842)
    scan = fitz.open(); sp = scan.new_page(width=w, height=h)
    sp.insert_image(sp.rect, stream=img, rotate=rotation)
    sp.set_rotation(rotation)
    pdf, needed, done = ocr.ensure_text_layer(scan.tobytes(), [PHONE, EMAIL])
    assert (needed, done) == (1, 1)
    out, hits = mask.mask_pdf_bytes(pdf, [PHONE, EMAIL])
    assert hits >= 2
    _, found = mask.find_known(fitz.open(stream=out, filetype="pdf"), [PHONE, EMAIL])
    assert not found


@pytest.mark.parametrize("rotation", [90, 180, 270])
def test_rotated_born_digital_page_is_masked(rotation):
    """Words were ordered in UNROTATED space, so on a rotated page the phone's
    digit groups came out reversed and never matched."""
    d = fitz.open(); p = d.new_page(width=595, height=842)
    p.set_rotation(rotation)
    rm, derot = p.rotation_matrix, p.derotation_matrix
    turn = fitz.Matrix(rm.a, rm.b, rm.c, rm.d, 0, 0)
    for y, s in ((100, f"Mobile: {PHONE}"), (130, f"Email: {EMAIL}"), (160, "Experience 2019 - 2023")):
        o = fitz.Point(72, y) * derot
        p.insert_text(o, s, fontsize=12, morph=(o, turn))
    out, hits = mask.mask_pdf_bytes(d.tobytes(), [PHONE, EMAIL])
    text = _text(out)
    assert hits >= 2 and "98765" not in text and "rahul" not in text
    assert "2019 - 2023" in text and "Mobile" not in text