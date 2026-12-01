"""Second pass -- sweep the already-redacted page for PII that got through.

The first pass (mask.py) removes the values it was *handed*: the Salesforce
Contact's phone/email, plus whatever server.detect_pii() recognised in
the resume text. That is a closed list, and three things routinely fall
outside it:

  * a second number the candidate typed into the resume and nowhere else --
    "Alternate Mobile", "Res.", a WhatsApp number in the footer;
  * a personal address alongside the work one, likewise resume-only;
  * a value the first pass *found* but could not *place*. Detection reads
    page.get_text(); placement uses page.search_for(), which is an exact
    substring match. When a PDF kerns an address into two word boxes, the
    text says "rahul.sharma@ gmail.com" and search_for("rahul.sharma@gmail.com")
    returns nothing, so the address is detected, reported, and left on the page.

This module closes all three. It runs against the page *after*
apply_redactions(), so it only ever sees what actually survived, and it works
off the word boxes rather than off a search string -- which is what fixes the
third case, since a rect can be assembled from several words.

Two non-text leaks are handled here as well, because they are the same defect
(PII still in the delivered file) and neither is visible on the page: a
mailto:/tel: link annotation, whose URI keeps the address verbatim after the
glyphs under it have been deleted, and a phone or email in the document
metadata.

Geometry stays in mask.py. This module reports where a hit is and which text
line it belongs to; the caller clips it to that line and absorbs the label in
front of it, exactly as it does for a first-pass hit.
"""
from __future__ import annotations

import pymupdf as fitz
from . import pii


def _line_layout(words: list) -> list[tuple[tuple[int, int], str, list]]:
    """Rebuild each text line as a string, keeping the word each span came from.

    Returns (line_key, line_text, [(start, end, word), ...]) per line, with
    words joined by a single space in reading order. Working line-by-line
    rather than over page.get_text() is what keeps a scan honest: a phone
    candidate can never form across two stacked lines of a two-column layout,
    and the text to a hit's left is genuinely the label in front of it.
    """
    lines: dict[tuple[int, int], list] = {}
    for w in words:
        lines.setdefault((w[5], w[6]), []).append(w)

    out = []
    for key, group in lines.items():
        group = sorted(group, key=lambda w: w[0])
        parts: list[str] = []
        spans: list[tuple[int, int, tuple]] = []
        pos = 0
        for w in group:
            if parts:
                parts.append(" ")
                pos += 1
            spans.append((pos, pos + len(w[4]), w))
            pos += len(w[4])
            parts.append(w[4])
        out.append((key, "".join(parts), spans))
    return out


def find_residual_rects(page: fitz.Page,
                        words: list | None = None) -> list[tuple[fitz.Rect, tuple[int, int]]]:
    """Every (rect, line_key) still holding a phone number or email address."""
    if words is None:
        words = page.get_text("words")

    out: list[tuple[fitz.Rect, tuple[int, int]]] = []
    for key, text, spans in _line_layout(words):
        for start, end, _kind in pii.scan_residual(text):
            hit = [w for s, e, w in spans if s < end and start < e]
            if not hit:
                continue
            out.append((fitz.Rect(min(w[0] for w in hit), min(w[1] for w in hit),
                                  max(w[2] for w in hit), max(w[3] for w in hit)), key))
    return out


#: URI schemes that are a contact detail in their own right. The glyphs under
#: such a link are redacted like any other text, but the annotation survives
#: apply_redactions() with the address still in its /A /URI entry -- readable
#: by anything that opens the file, invisible to anyone who looks at the page.
_CONTACT_SCHEMES = ("mailto:", "tel:", "callto:", "sms:", "fax:", "whatsapp:")


def _mentions_pii(text: str, wanted: list[str] | tuple = ()) -> bool:
    """Does `text` hold a phone number or email address -- one the scan
    recognises, or one of the values we were told to mask?"""
    if not text:
        return False
    if pii.scan_residual(text):
        return True
    low = text.lower()
    td = pii.digits(text)
    for v in wanted or ():
        kind = pii.classify(v)
        if kind == pii.EMAIL and v.strip().lower() in low:
            return True
        if kind == pii.PHONE:
            vd = pii.digits(v)
            if len(vd) >= pii.MIN_PHONE_DIGITS and vd[-pii.MIN_PHONE_DIGITS - 3:] in td:
                return True
    return False


def scrub_annotations(page: fitz.Page, wanted: list[str] | tuple = ()) -> int:
    """Delete form fields and comments that carry a phone number or email.

    Neither is page content: apply_redactions() never touches a form field's
    value or a sticky note's text, so a fillable resume kept the candidate's
    email in its "contact" field, and a reviewer's comment kept the phone.
    """
    removed = 0
    try:
        widgets = list(page.widgets())
    except Exception:
        widgets = []
    for w in widgets:
        if _mentions_pii(" ".join(str(x or "") for x in (w.field_value, w.field_label)), wanted):
            page.delete_widget(w)
            removed += 1
    for annot in list(page.annots()):
        if annot.type[0] in (fitz.PDF_ANNOT_LINK, fitz.PDF_ANNOT_WIDGET, fitz.PDF_ANNOT_REDACT):
            continue
        info = annot.info or {}
        if _mentions_pii(" ".join(str(info.get(k) or "") for k in ("content", "title", "subject")), wanted):
            page.delete_annot(annot)
            removed += 1
    return removed


def scrub_outline(doc: fitz.Document, wanted: list[str] | tuple = ()) -> int:
    """Blank bookmark titles that hold a phone number or email address."""
    try:
        toc = doc.get_toc(simple=False)
    except Exception:
        return 0
    changed = 0
    for entry in toc:
        if _mentions_pii(entry[1], wanted):
            entry[1] = "Contact"
            changed += 1
    if changed:
        doc.set_toc(toc)
    return changed


def scrub_links(page: fitz.Page) -> int:
    """Delete link annotations that carry a phone number or email address."""
    removed = 0
    for link in list(page.get_links()):
        uri = link.get("uri") or ""
        if not uri:
            continue
        if uri.lower().startswith(_CONTACT_SCHEMES) or pii.scan_residual(uri):
            page.delete_link(link)
            removed += 1
    return removed



#: Info-dictionary keys that can carry contact details. Word fills /title and
#: /author from the document properties and the original filename; /subject
#: and /keywords are free text. /producer and /creator name the software.
_PII_METADATA_KEYS = ("title", "author", "subject", "keywords")


def scrub_metadata(doc: fitz.Document) -> int:
    """Blank the metadata fields holding a phone number or email address.

    Only those: the candidate's name, which Word routinely writes into /title
    and /author from the filename, is no longer masked and is left alone.
    Returns the fields cleared (the XMP packet counts as one).
    """
    meta = doc.metadata or {}
    dirty = [k for k in _PII_METADATA_KEYS
             if meta.get(k) and pii.scan_residual(str(meta[k]))]
    if dirty:
        doc.set_metadata({**{k: v for k, v in meta.items()
                             if k not in ("format", "encryption")},
                          **{k: "" for k in dirty}})
    # XMP carries its own copy of these fields and more besides, and a reader
    # that finds both prefers XMP. It is dropped whenever it holds a phone or
    # email -- not only when the Info dictionary did: an address that lived
    # only in XMP (dc:creator) used to survive untouched.
    try:
        xmp = doc.get_xml_metadata() or ""
    except Exception:
        xmp = ""
    if dirty or (xmp and pii.scan_residual(xmp)):
        try:
            doc.del_xml_metadata()
            if xmp and not dirty:
                return 1
        except Exception:
            pass
    return len(dirty)
