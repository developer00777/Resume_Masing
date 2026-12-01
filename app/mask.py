"""Resume masking core — TRUE-redact PII text, plus centered watermark
IMAGE overlay.

Only two things are ever redacted: phone number(s) and email address(es). The
candidate's name is no longer masked -- a name passed in is ignored. Which
strings those are is decided upstream (server.detect_pii + the Salesforce
Contact record); this module's job is to find each one on the page *without*
catching anything else, which needs a per-kind matching strategy rather than
one blind substring search:

    email  exact substring   — the shape is unique enough to trust as-is
    phone  digit-equivalence — formatting differs between Salesforce and the
                               resume, so match on digits, anchored at the end

Removing the value is only half the job. What the reader sees is the *row* it
sat in, and a row that still says

    Phone number:                    (Mobile)
    Email ID:

over white space has told them exactly what was taken out, which is the defect
clients keep reporting. So every hit is grown outwards along its row over the
label that introduces it and the annotation that trails it — see
_absorb_labels, which is the single place that decision is made, for both
passes and both kinds.

Redaction is a true redaction — `apply_redactions()` deletes the glyphs, so
the text is gone from the PDF, not merely covered. The fill is white
(REDACT_FILL) so the masked copy reads as clean whitespace rather than a page
of black bars.

Watermark is a client-specific PNG image (logo/brand) stored in Salesforce,
fetched at mask-time, stamped center-aligned on every page of the resume PDF.
"""
from __future__ import annotations

import hashlib
import re
import threading
from collections import OrderedDict

import pymupdf as fitz

try:
    import numpy as np
except ImportError:                     # the slow pure-Python paths still work
    np = None

from . import pii, residual

#: Redaction fill on a plain white page. Not black -- the redacted region should
#: read as blank space rather than a censor bar. On anything that is not white
#: the fill is sampled from the page instead (see _background_fill): a white
#: box punched into a navy header bar is as loud as a black one on white.
REDACT_FILL = (1.0, 1.0, 1.0)


class EncryptedPdfError(ValueError):
    """The resume needs a password to open, so it cannot be read or masked."""

def _digits(s: str) -> str:
    return pii.digits(s)


#: A mark covering this much of the page is a background panel or a full-page
#: frame, never a separator. Skipped so the coverage test below is never asked
#: about something a redaction could not meaningfully cover anyway.
_PAGE_MARK_RATIO = 0.25


def _mark_rects(page: fitz.Page) -> list[fitz.Rect]:
    """The page's vector art as bare rects, background panels dropped.

    Read once per page, like the word layout. Never fatal: a page whose
    content stream will not parse still has to be masked, and decoration is
    the least of what is at stake there.
    """
    try:
        drawings = page.get_drawings()
    except Exception:
        return []
    limit = page.rect.get_area() * _PAGE_MARK_RATIO
    rm = page.rotation_matrix
    return [d["rect"] * rm for d in drawings if d["rect"].get_area() < limit]


# --- orientation -------------------------------------------------------------
# Everything geometric in this module -- reading order, rows, "the label to
# the LEFT of the value", the line ABOVE it -- is meant in the orientation the
# reader sees. PyMuPDF reports words, search hits, drawings and images in the
# page's UNROTATED space, which on a page with /Rotate set is turned a quarter
# or half turn from that: on a 180-degree page "+91 98765 43210" sorted by x
# reads "43210 98765 +91" and was never matched. So the layout is built in
# visible space, and each redaction is turned back just before it is added.

def _visible_words(page: fitz.Page) -> list:
    words = page.get_text("words")
    if not page.rotation:
        return words
    rm = page.rotation_matrix
    out = []
    for w in words:
        r = fitz.Rect(w[:4]) * rm
        out.append((r.x0, r.y0, r.x1, r.y1) + tuple(w[4:]))
    return out


def _page_layout(page: fitz.Page, marks: bool = True) -> "_Layout":
    return _Layout(_visible_words(page), _mark_rects(page) if marks else None)


def _search(page: fitz.Page, s: str) -> list[fitz.Rect]:
    """page.search_for(), in visible space."""
    rm = page.rotation_matrix
    return [r * rm for r in page.search_for(s)]


# --- page layout ----------------------------------------------------------

class _Layout:
    """The word layout of one page, indexed the three ways masking needs it.

    Built once per page and passed down, rather than each helper re-deriving
    it: matching a dozen mask strings used to regroup every word into lines a
    dozen times over, and each label absorption then scanned the whole word
    list again, five times per hit. Every lookup below is against a
    precomputed index instead.

      * `lines`  — the PDF's own text lines, in reading order. What a phone
                   candidate may span, and what a name is matched within: a
                   run must never form across two stacked lines of a
                   two-column layout.
      * `rows`   — words grouped by where they sit VERTICALLY, which is not
                   the same thing. A label and its value routinely land in
                   different text lines while printing as one row ("Name" and
                   ":" on line 0, the value on line 1, on JA-26631), so label
                   absorption has to work off geometry, not off line numbers.
      * `marks`  — the page's vector art, as bare rects. Not everything on a
                   contact row is text: the bars in "Passport: … | Phone: …"
                   are drawn, and text extraction never sees them. See
                   _absorb_marks.
    """

    __slots__ = ("words", "lines", "rows", "_row_bounds", "marks")

    def __init__(self, words: list, marks: list | None = None):
        self.words = words
        self.marks = list(marks or ())

        lines: dict[tuple[int, int], list] = {}
        for w in words:
            lines.setdefault((w[5], w[6]), []).append(w)
        for group in lines.values():
            group.sort(key=lambda w: w[0])
        self.lines = lines

        # Rows, by vertical overlap. Sorted by top edge, so a word only ever
        # needs to be offered to the few rows opened most recently.
        rows: list[list] = []
        bounds: list[list[float]] = []
        for w in sorted(words, key=lambda w: (w[1], w[0])):
            cy = (w[1] + w[3]) / 2
            for i in range(len(rows) - 1, max(-1, len(rows) - 4), -1):
                y0, y1 = bounds[i]
                if y0 < cy < y1 or w[1] < (y0 + y1) / 2 < w[3]:
                    rows[i].append(w)
                    bounds[i] = [min(y0, w[1]), max(y1, w[3])]
                    break
            else:
                rows.append([w])
                bounds.append([w[1], w[3]])
        for row in rows:
            row.sort(key=lambda w: w[0])
        self.rows = rows
        # Kept from the pass above rather than re-derived: row_for() runs once
        # per hit, and measuring every row's extent each time walks the whole
        # page to answer a question already answered here.
        self._row_bounds = [tuple(b) for b in bounds]

    def row_for(self, rect: fitz.Rect) -> list:
        """The row `rect` sits in — the one its vertical span overlaps most."""
        best, best_overlap = [], 0.0
        for row, (y0, y1) in zip(self.rows, self._row_bounds):
            overlap = min(rect.y1, y1) - max(rect.y0, y0)
            if overlap > best_overlap:
                best, best_overlap = row, overlap
        return best

    def near(self, rect: fitz.Rect) -> list:
        """Words that could possibly intersect `rect`, by vertical span.

        Callers that only care about intersections (clipping, coverage) get a
        row's worth of words to test instead of the page's.
        """
        return [w for w in self.words if w[3] > rect.y0 and w[1] < rect.y1]

    def block_for(self, rect: fitz.Rect) -> int | None:
        """The text block `rect` mostly sits in, or None if it touches none."""
        best, best_area = None, 0.0
        for w in self.near(rect):
            area = (fitz.Rect(w[:4]) & rect).get_area()
            if area > best_area:
                best, best_area = w[5], area
        return best


# --- phone ----------------------------------------------------------------

def _phone_rects(target: str, layout: _Layout) -> list[fitz.Rect]:
    """Locate a phone number by its digits, not its literal formatting.

    page.search_for() is an exact substring match, so it misses a phone number
    whenever mask_strings' formatting differs from what the PDF actually renders
    (e.g. the on-prem parser stores it normalized as E.164 "+919876543210" while
    the resume shows "+91 98765 43210" — the original client complaint about
    phone digits leaking through). This walks each line's words and matches on
    concatenated digits instead, tolerant of a missing/extra country code or
    trunk-prefix digit.

    Equivalence is decided by pii.phone_digits_equivalent(), which anchors on
    the END of the number. The looser "substring either way, +/-3 digits" rule
    this used to apply also matched digit runs that merely contained a piece of
    the phone number — an employee id or an order number sitting inside a
    longer run — which is exactly the over-masking this module must not do.
    """
    target_digits = _digits(target)
    if len(target_digits) < pii.MIN_PHONE_DIGITS:
        return []

    out: list[fitz.Rect] = []
    for key, line in layout.lines.items():
        n = len(line)
        for i in range(n):
            if not _digits(line[i][4]):
                continue  # only start a window on a word that itself has digits —
                          # otherwise a match can grow backwards into a label like "Phone:"
            if pii.is_id_context(" ".join(w[4] for w in line[:i])):
                continue  # "Order Reference 4319876543210" ends in the candidate's
                          # own ten digits; the label is the only thing that says
                          # it is an order reference and not a +43 number
            run = ""
            for j in range(i, min(i + 6, n)):
                run += _digits(line[j][4])
                if len(run) > len(target_digits) + 4:
                    break
                if pii.phone_digits_equivalent(run, target_digits):
                    out.append(_clip_to_line(fitz.Rect(
                        min(line[k][0] for k in range(i, j + 1)),
                        min(line[k][1] for k in range(i, j + 1)),
                        max(line[k][2] for k in range(i, j + 1)),
                        max(line[k][3] for k in range(i, j + 1)),
                    ), key, layout))
                    break
    return _dedupe_rects(out)


# --- geometry -------------------------------------------------------------

def _clip_literal(rect: fitz.Rect, layout: _Layout) -> fitz.Rect:
    """_clip_to_line for a search_for() hit, whose line has to be inferred
    from whichever line contributes most of the words the hit covers."""
    best, best_area = None, 0.0
    for w in layout.near(rect):
        area = (fitz.Rect(w[:4]) & rect).get_area()
        if area > best_area:
            best, best_area = (w[5], w[6]), area
    return rect if best is None else _clip_to_line(rect, best, layout)


def _clip_to_line(rect: fitz.Rect, line_key: tuple[int, int],
                  layout: _Layout) -> fitz.Rect:
    """Shrink `rect` vertically so it cannot reach text on neighbouring lines.

    A word box for a large heading font is far taller than its glyphs -- a
    candidate name on one live resume measured 37pt tall for two words -- and
    apply_redactions() deletes every character whose box merely INTERSECTS the
    annotation. So the tall heading rect silently wiped the tagline underneath
    it, leaving "Elec" and "nce" stranded either side of a white gap, which is
    the "white box covering info for no reason" that got reported.

    Trimming back is safe: the name's own characters still intersect the
    smaller rect, so they are still deleted. If the two genuinely overlap and
    no separating rect exists, the original is kept -- removing the PII wins
    over preserving the line.
    """
    near = layout.near(rect)
    own = [w for w in near
           if (w[5], w[6]) == line_key and not (fitz.Rect(w[:4]) & rect).is_empty]
    if not own:
        return rect

    mid = (rect.y0 + rect.y1) / 2
    top, bottom = rect.y0, rect.y1
    for w in near:
        if (w[5], w[6]) == line_key:
            continue
        wr = fitz.Rect(w[:4])
        overlap = wr & rect
        if wr.is_empty or overlap.is_empty or overlap.width <= 0:
            continue
        if (wr.y0 + wr.y1) / 2 >= mid:
            bottom = min(bottom, wr.y0)
        else:
            top = max(top, wr.y1)

    clipped = fitz.Rect(rect.x0, top, rect.x1, bottom)
    if clipped.height < 1:
        return rect
    # The clipped rect must still touch every word it was meant to remove.
    if any((fitz.Rect(w[:4]) & clipped).is_empty for w in own):
        return rect
    return clipped


#: Widest horizontal gap that a stranded separator may span, in points.
#: Comfortably wider than a slash or comma plus its spaces, narrower than the
#: gutter between two columns.
_BRIDGE_MAX_GAP = 24.0


def _bridge_separators(rects: list[fitz.Rect], layout: _Layout) -> list[fitz.Rect]:
    """Absorb a separator left stranded between two redactions.

    A Contact field holding "9876543210 / 9123456789" redacts both numbers and
    leaves the slash floating in the white gap between them; the same happens
    to the comma between two email addresses. Reported as "some slash and , is
    not covered".

    Two rects are merged only when they sit on the same line, are close
    together, and every word strictly between them is punctuation -- so this
    can never join two redactions across real content.
    """
    if len(rects) < 2:
        return rects

    merged = sorted(rects, key=lambda r: (round(r.y0, 1), r.x0))
    changed = True
    while changed:
        changed = False
        for i in range(len(merged) - 1):
            a, b = merged[i], merged[i + 1]
            if a.y1 <= b.y0 or b.y1 <= a.y0:
                continue                       # not on the same line
            gap = b.x0 - a.x1
            if gap < 0 or gap > _BRIDGE_MAX_GAP:
                continue
            between = [w for w in layout.words
                       if w[0] >= a.x1 - 0.5 and w[2] <= b.x0 + 0.5
                       and w[3] > min(a.y0, b.y0) and w[1] < max(a.y1, b.y1)]
            if any(any(c.isalnum() for c in w[4]) for w in between):
                continue                       # real content in the gap
            merged[i:i + 2] = [fitz.Rect(a.x0, min(a.y0, b.y0),
                                         b.x1, max(a.y1, b.y1))]
            changed = True
            break
    return merged


def _dedupe_rects(rects: list[fitz.Rect]) -> list[fitz.Rect]:
    """Drop rects fully contained in another one.

    The digit-window scan starts a window on every digit-bearing word, so a
    number written "+91 98765 43210" is found three times over (from "+91",
    from "98765", ...) as nested rects. Redacting all of them is harmless but
    inflates the redacted_regions count we report back to Salesforce, which is
    the only signal a caller has for "did this actually mask anything".
    """
    kept: list[fitz.Rect] = []
    for r in sorted(rects, key=lambda r: -r.get_area()):
        if not any(r in k for k in kept):
            kept.append(r)
    return kept


# --- labels ---------------------------------------------------------------
# A redaction that removes only the value leaves the row saying what it was.
# Clients report that as a defect in its own right ("the emailid tag is also
# not removed", "it still has the mobile number tag"), and they are right to:
# a blank space behind "Alternate Mobile No. :" is not anonymised, it is
# annotated.
#
# So a hit grows outwards along its row for as long as what it meets is only a
# label. That is one rule in one place, applied to both sides, because the
# label is not reliably on the left:
#
#     Phone number: (+91) 98765 43210 (Mobile)      <- trails the value
#     Email  :       rahul@example.com              <- leads it, tab-aligned
#     Email id:-rahul@example.com                   <- glued into the same word
#     + 91-9876543210                               <- a sign left by itself

#: The separators a label is written with, and which on their own are all that
#: is left of one.
_LABEL_SEPS = r"\s.:\-–—#|/+()\[\]"

#: The PARTS a contact label is built from -- not the labels themselves.
#:
#: Enumerating whole labels is how a list ends up missing "Contact No." because
#: nobody thought of it. Mining the resumes for what actually sits next to a
#: masked value turned up, among others: "Email ID:", "Mobile No. :", "Ph. No.",
#: "E_mail Id :-", "EmailID", "Father's Mobile No.". What those have in common
#: is not a phrase, it is a handful of parts in any order, joined by anything
#: or nothing at all.
#:
#: So a label is matched as a SEQUENCE of these (see _LABEL_PART below), which
#: gets "Contact Number", "ContactNo", "Mobile-No.", "E_mail Id" and every
#: other arrangement without any of them being written down.
_LABEL_WORDS = (
    # the contact channel
    r"e[-_\s]?mail|email|mail|phone|mobile|mob|cell(?:ular)?|"
    r"tel(?:ephone)?|contact|cont|whats?[\s-]?app|ph|landline|fax|skype|"
    r"linked[\s-]?in|telegram|"
    # the qualifier in front of it
    r"alt(?:\.|ernat(?:e|ive))?|second(?:ary)?|primary|personal|official|"
    r"office|work|home|res(?:idence|idential)?|permanent|current|present|"
    r"candidate|applicant|self|"
    # whose number it is: "Father's Mobile No.", "Parent Contact". (Name
    # labels and honorifics are gone: the name is no longer masked.)
    r"father|mother|husband|wife|spouse|guardian|parent|son|daughter|"
    # the trailing noun
    r"id|ids|i\.?d\.?|address|addr|detail(?:s)?|info(?:rmation)?|"
    r"no|nos|num(?:ber)?"
)

#: One part, optionally possessive. The curly apostrophe matters: real resumes
#: write "Father’s Name:" with U+2019, and matching only "'" left the label.
_LABEL_PART = rf"(?:{_LABEL_WORDS})(?:['’]s)?"

#: A label is up to five parts run together with anything or nothing between
#: them. Bounded rather than open-ended so the nesting cannot backtrack badly.
_LABEL_RUN = rf"{_LABEL_PART}(?:[\s._'’-]*{_LABEL_PART}){{0,4}}"

_CONTACT_LABEL_RE = re.compile(
    rf"^[{_LABEL_SEPS}]*(?:{_LABEL_RUN})[{_LABEL_SEPS}]*$"
    # A separator stranded on its own, either between two label words
    # ("E - Mail ID") or left behind by the value itself: a "+" typed as its
    # own word survived redaction of "+ 91-98765 43210" on JA-26631 and sat
    # alone on the masked page.
    rf"|^[{_LABEL_SEPS}]+$"
    # A lone "E", which is how "E - Mail ID :" breaks into word boxes. Only as
    # a whole word: as a PART it also completed "Res" + "id" + "e", and
    # "Reside" is not a label.
    rf"|^[{_LABEL_SEPS}]*e[{_LABEL_SEPS}]*$"
    # The bracketed annotation a contact block puts AFTER the number to say
    # which line it is: "(Mobile)", "(R)", "(O)". JA-26753 shipped with
    # "(Mobile)" alone on the row, which is the reported "mobile number tag".
    rf"|^\s*[(\[]\s*(?:{_LABEL_WORDS}|[mrowhp])\s*[)\]][{_LABEL_SEPS}]*$",
    re.I,
)

#: What may be taken to the RIGHT of a value: a separator left hanging, or the
#: bracketed annotation that says which line it is ("(Mobile)", "(R)"). Never a
#: word label -- one written after a value labels the NEXT field on the row:
#:
#:     Email: rahul@example.com     Current Location: Pune
#:
#: took "Current" off "Location", and "Address:" off "12 MG Road", while the
#: label grammar was applied in both directions.
_TRAILING_RE = re.compile(
    rf"^[{_LABEL_SEPS}]+$"
    rf"|^\s*[(\[]\s*(?:{_LABEL_WORDS}|[mrowhp])\s*[)\]][{_LABEL_SEPS}]*$",
    re.I,
)

#: A label written on the line ABOVE a value has to name a contact channel.
#: "Address:" alone is a postal-address label far more often than an email
#: one, and taking it took the address with it.
_CHANNEL_RE = re.compile(
    r"e[-_\s]*mail|mail|phone|mob|cell|tel|contact|whats?[\s-]?app|landline|fax|"
    r"(?:^|[^a-z])ph(?:[^a-z]|$)",
    re.I,
)

#: Words that hold a label together without being one ("NAME OF THE
#: CANDIDATE"). Absorbed only in the middle of a run -- a label never starts
#: or ends on one, and trailing ones are trimmed back off before committing.
_LABEL_CONNECTOR_RE = re.compile(
    rf"^[{_LABEL_SEPS}]*(?:of|the|for|and|to|my|our|&)[{_LABEL_SEPS}]*$", re.I)

#: A label printed inside the SAME word box as the value, which is how
#: "Email id:-someone@example.com" extracts on JA-26708 -- one word, with the
#: label glued to the front. search_for() matches only the address, so the
#: rect starts partway through the word and "id:-" stays on the masked page.
_GLUED_LABEL_RE = re.compile(
    r"^(?:e[-\s]?mail|email|mail|mob(?:ile)?|ph(?:one)?|tel|contact|whats?app|"
    r"id|no|alt|res)?"
    r"[\s.:\-–—#|()+]+",
    re.I,
)

#: Widest gap, in points, between a contact label and the value it labels when
#: the two sit in the same text block. Generous, because the guards that
#: matter here are structural rather than metric: the label has to be the
#: NEAREST word on that side, so everything between it and the value is
#: whitespace. The old 12pt assumed a label typed up against its value; on
#: real resumes the contact block is tab-aligned, and the reported labels sat
#: well outside it -- "Email" 20.5pt from its address on JA-26708, "Name :"
#: 38.8pt from its value on JA-26631, and a colon-less two-column table on
#: JA-26355 ("NAME", "GENDER", "DOB" down the left) 179pt from theirs -- so
#: all of them stayed on the masked page.
_LABEL_MAX_GAP = 200.0

#: Leaving the value's own text BLOCK needs more than proximity, because a
#: two-column table and a sidebar are indistinguishable by distance. Both put
#: the label in a block of its own:
#:
#:     NAME     :  PRAHLAD KUMAR     JA-26563, a table row -- take the label
#:     CONTACT     MR SANJAY PATEL   JA-26576, a margin heading -- leave it
#:
#: JA-26576 prints "CONTACT" in the left margin in the same style as
#: "OBJECTIVE" and "EDUCATION" below it, and taking it would strip a heading
#: off the address still standing underneath.
#:
#: What tells them apart is the separator. A field label is bound to its value
#: by the ":" or "-" facing it -- written as its own word box ("Name" ":"
#: value) or glued to the label ("MOBILE:-" on JA-26586, 22pt from its number
#: and a block away). A heading has no such tie: nothing separates "CONTACT"
#: from the name beside it but white space.

#: How many words a label may run to. "Alternate E - Mail ID :" is five, and
#: stopping short of the start of a label run is what leaves half of it on the
#: page.
_LABEL_MAX_WORDS = 6


def _absorb_glued_label(rect: fitz.Rect, layout: _Layout) -> fitz.Rect:
    """Extend `rect` left over a label printed inside the value's own word."""
    for w in layout.near(rect):
        if not (w[0] < rect.x0 - 0.5 < w[2] - 0.5):
            continue                      # rect does not start inside this word
        if _GLUED_LABEL_RE.match(w[4]):
            return fitz.Rect(w[0], rect.y0, rect.x1, rect.y1)
    return rect


#: Punctuation a value can trail off into inside its own word box.
_GLUED_TAIL = ".,;:|/\\-–—)]}>·•~*_"


def _absorb_glued_tail(rect: fitz.Rect, layout: _Layout) -> fitz.Rect:
    """Extend `rect` right over punctuation left inside the value's own word.

    "Email: rahul@example.com." is one word box ending in a full stop, and
    search_for() matches only the address -- so the redaction stops one
    character short and the masked page keeps a "." floating on its own
    (JA-26136). Guarded by width: the sliver left uncovered has to be no wider
    than the punctuation that trails the word, so a rect that genuinely stops
    mid-word is never stretched over real text.
    """
    for w in layout.near(rect):
        if not (w[0] + 0.5 < rect.x1 < w[2] - 0.5):
            continue                      # rect does not end inside this word
        trailing = len(w[4]) - len(w[4].rstrip(_GLUED_TAIL))
        if not trailing:
            continue
        per_char = (w[2] - w[0]) / max(1, len(w[4]))
        if w[2] - rect.x1 <= per_char * trailing + 1.0:
            return fitz.Rect(rect.x0, rect.y0, w[2], rect.y1)
    return rect


def _walk_labels(rect: fitz.Rect, row: list, block: int | None,
                 forward: bool) -> float | None:
    """How far `rect` may grow along `row` before it stops meeting labels.

    Returns the x to grow to, or None to grow no further.

    Two decisions, in order. How far it may REACH: out to _LABEL_MAX_GAP
    within the value's own text block, and into another block only where a
    separator ties a label to the value. And, once it stops, whether what it
    absorbed really was a label -- the tell there is what stopped it. A field
    label is bounded by the edge of its line, by another field's value, or by
    a gap; never by lowercase prose. That single test is what keeps

        In case of any problem, please contact at: help@example.org

    intact (stopped by "please") while still taking the whole of

        Nationality: Indian   Gender: Male   Phone number: (+91) 98765 43210

    (stopped by "Male", which is a value, not prose).
    """
    edge = rect.x1 if forward else rect.x0
    absorbed: list[tuple[list, bool]] = []
    tied = False                           # a ":" or "-" crossed so far
    for _ in range(_LABEL_MAX_WORDS):
        nearest = None
        for w in row:
            if forward and w[0] >= edge - 1.0:
                if nearest is None or w[0] < nearest[0]:
                    nearest = w
            elif not forward and w[2] <= edge + 1.0:
                if nearest is None or w[2] > nearest[2]:
                    nearest = w
        if nearest is None:
            break                          # the edge of the row: nothing to stop us
        gap = nearest[0] - edge if forward else edge - nearest[2]
        if gap > _LABEL_MAX_GAP:
            break                          # too far away to be this value's label
        text = nearest[4].strip()
        # The ":" or "-" that binds a field label to its value, on the face
        # this word turns towards it -- whether written as its own word box
        # ("Name" ":" value) or glued to the label ("MOBILE:-").
        facing = text[-1:] if not forward else text[:1]
        separator = bool(facing) and not facing.isalnum()
        if (block is not None and nearest[5] != block
                and not (tied or separator)):
            break                          # another column's word, with nothing
                                           # tying it to this value -- see above
        if forward:
            # Rightwards only the value's own trailing annotation goes -- see
            # _TRAILING_RE. Anything else belongs to the next field.
            if not _TRAILING_RE.match(text):
                break
            absorbed.append((nearest, False))
        elif _CONTACT_LABEL_RE.match(text):
            absorbed.append((nearest, False))
            tied = tied or separator
        elif absorbed and _LABEL_CONNECTOR_RE.match(text):
            absorbed.append((nearest, True))
        elif text[:1].islower() and not any(c.isdigit() for c in text):
            # Running prose, so the run just crossed was part of a sentence.
            # Digits rule that out: "Contact no:-9876543210" is the next FIELD
            # on the row, and reading it as prose threw away the "Contact"
            # label in front of it (JA-26214).
            return None
        else:
            break
        edge = nearest[2] if forward else nearest[0]

    while absorbed and absorbed[-1][1]:
        absorbed.pop()                     # a label never ends on a connector
    if not absorbed:
        return None
    outermost = absorbed[-1][0]
    return outermost[2] if forward else outermost[0]


#: How much of a vector mark must already lie inside a redaction before the
#: rest of it is taken too. High, because the point is to finish covering
#: something the redaction has all but swallowed -- not to reach for a
#: neighbour.
_MARK_COVERAGE = 0.7

#: And how far such a mark may stick out past the redaction: a separator and
#: its padding, never the width of the next field.
_MARK_OVERHANG = 24.0


def _mark_coverage(mark: fitz.Rect, rect: fitz.Rect) -> float:
    """How much of `mark` lies inside `rect`, 0..1, on its worse axis."""
    def frac(m0: float, m1: float, r0: float, r1: float) -> float:
        extent = m1 - m0
        if extent <= 0.01:                 # a hairline has no extent on this axis
            return 1.0 if r0 - 0.5 <= m0 <= r1 + 0.5 else 0.0
        return max(0.0, min(m1, r1) - max(m0, r0)) / extent
    return min(frac(mark.x0, mark.x1, rect.x0, rect.x1),
               frac(mark.y0, mark.y1, rect.y0, rect.y1))


def _absorb_marks(rect: fitz.Rect, layout: _Layout) -> fitz.Rect:
    """Finish covering a drawn mark the redaction has already all but covered.

    Not everything on a contact row is text. JA-26753 sets its header as

        Passport: U4531302 | Work permit: Burmese | Phone number: <value> |

    and paints those bars as vector art with no Unicode mapping, so
    page.get_text() never reports them and no amount of label absorption can
    reach one: absorption works on words, and to the extractor the bar is not
    a word. Redacting the phone left its trailing "|" hanging in the white
    space -- the reported "special character around the masked data".

    Each field's paint box runs from its text to just past its bar, so the
    redaction already covers nearly all of it; this takes the last few points.
    The email on the same page needed nothing, because its wider redaction had
    swallowed the box outright -- which is why only two of the four rows came
    out marked.

    Only a mark that is already mostly inside is taken, and only where it
    overhangs by less than a separator's width, so the NEXT field's bar, the
    rules between sections, the page's background panels and every table
    border elsewhere are left alone. Sideways only, for the same reason
    label absorption is: the vertical extent is what reaches the line below.
    """
    x0, x1 = rect.x0, rect.x1
    for mark in layout.marks:
        if mark.x0 < rect.x0 - _MARK_OVERHANG or mark.x1 > rect.x1 + _MARK_OVERHANG:
            continue
        if _mark_coverage(mark, rect) < _MARK_COVERAGE:
            continue
        x0, x1 = min(x0, mark.x0), max(x1, mark.x1)
    if (x0, x1) == (rect.x0, rect.x1):
        return rect
    return fitz.Rect(x0, rect.y0, x1, rect.y1)


#: How far above a value its label may sit, as a multiple of the value's own
#: height. One line, near enough: a label written above its value is the line
#: before it, and anything further up is a heading for the section.
_LABEL_ABOVE_LINES = 1.4


def _absorb_label_above(rect: fitz.Rect, layout: _Layout) -> fitz.Rect | None:
    """Grow `rect` upwards over a label written ABOVE the value, not beside it.

    A sidebar stacks its contact block rather than tabulating it:

        E-mail:                     <- the label, its own line
        someone@example.com         <- the value, the line below
        Mobile:
        +91 98765 43210

    Nothing horizontal reaches that, so JA-26736 masked both values and kept
    both labels. Roughly one label position in six across the sampled resumes
    is written this way.

    Three things have to hold before a line above counts as this value's
    label, and together they are what separates it from a section heading:

      * the same text block, so a margin heading in its own block -- the
        "CONTACT" of JA-26576 -- is never a candidate;
      * one line up, not several, so "PERSONAL DETAILS:" further above a
        contact block is out of reach;
      * and it ends in a separator. "Mobile:" is bound to what follows it;
        "PERSONAL INFO" is not bound to anything, and stays.

    Two more keep it off a neighbouring field. The line has to be NOTHING but
    the label -- "Address: Bangalore" above an unlabelled email is the
    address's own label and value, not the email's label -- and the label has
    to name a contact channel (_CHANNEL_RE).

    Returns the label's own rect, or None. It is redacted as a rect of its
    own: growing the value's rect up over it covered everything on the line
    above across the value's whole width, which is how "Address: Bangalore,
    Karnataka" came out as "ka".
    """
    block = layout.block_for(rect)
    if block is None:
        return None
    height = max(1.0, rect.y1 - rect.y0)
    above = [w for w in layout.words
             if w[5] == block and w[3] <= rect.y0 + 0.5
             and rect.y0 - w[3] < height * _LABEL_ABOVE_LINES]
    if not above:
        return None

    baseline = max(w[3] for w in above)
    line = sorted((w for w in above if w[3] > baseline - 2.0), key=lambda w: w[0])
    if not all(_CONTACT_LABEL_RE.match(w[4].strip()) for w in line):
        return None                        # the line carries a value of its own
    if not _CHANNEL_RE.search(" ".join(w[4] for w in line)):
        return None

    # Bound to the value below it, and standing over it rather than off to one
    # side. Overlap rather than a shared left edge: the two are set as a pair
    # but not to the same pixel -- JA-26736 indents its address 4pt left of
    # the "E-mail:" above it, and requiring alignment left the label behind.
    tail = line[-1][4].strip()
    if not tail or tail[-1].isalnum():
        return None
    if line[-1][2] < rect.x0 - 1.0 or line[0][0] > rect.x1 + 1.0:
        return None
    return fitz.Rect(line[0][0], min(w[1] for w in line),
                     line[-1][2], min(max(w[3] for w in line), rect.y0))


def _grow_hit(rect: fitz.Rect, layout: _Layout) -> list[fitz.Rect]:
    """Grow `rect` over the label that introduces the value and the annotation
    that trails it, so the masked row says nothing about what was removed.

    Sideways only. Taking a label's vertical extent as well is how a tall
    label box reached the line underneath, and it buys nothing:
    apply_redactions() deletes every glyph whose box merely INTERSECTS the
    annotation, so covering the label's row is enough to remove it.

    Returns the grown value rect, plus a separate rect for a label written on
    the line above it when there is one.
    """
    grown = _absorb_glued_tail(_absorb_glued_label(rect, layout), layout)
    row = layout.row_for(grown)
    if row:
        block = layout.block_for(grown)
        x0 = _walk_labels(grown, row, block, forward=False)
        x1 = _walk_labels(grown, row, block, forward=True)
        if x0 is not None or x1 is not None:
            grown = fitz.Rect(grown.x0 if x0 is None else x0, grown.y0,
                              grown.x1 if x1 is None else x1, grown.y1)
    # Only when nothing was found beside it. A value with its label already on
    # the row is not also labelled by the line above, and reaching for one
    # would start taking the row before a tabulated contact block.
    above = _absorb_label_above(grown, layout) if grown == rect else None
    # Last, so a mark is measured against the whole of what is being removed:
    # the label's own paint box is part of the field's, and covering only the
    # value leaves the rest of it behind.
    out = [_absorb_marks(grown, layout)]
    if above is not None:
        out.append(above)
    return out


def _absorb_labels(rect: fitz.Rect, layout: _Layout) -> fitz.Rect:
    """The grown value rect alone (see _grow_hit, which also returns a label
    written on the line above as a rect of its own)."""
    return _grow_hit(rect, layout)[0]


def _rects_for(page: fitz.Page, s: str, layout: _Layout) -> list[fitz.Rect]:
    """Every region of `page` that should be redacted for the PII string `s`,
    using the matching strategy its kind calls for.

    Only phones and emails are masked. Anything else -- a candidate's name,
    which callers such as the Salesforce button may still send -- is left on
    the page: the name is no longer masked.
    """
    kind = pii.classify(s)
    if kind == pii.PHONE:
        found = _phone_rects(s, layout)
    elif kind == pii.EMAIL:
        found = [_clip_literal(r, layout) for r in _search(page, s)]
    else:
        return []
    # The label goes with the value: an "Email ID:" left standing over white
    # space is the defect, not the fix.
    return [g for r in found for g in _grow_hit(r, layout)]


#: The corner a resume's own branding sits in -- a consultancy's watermark or
#: the candidate's photograph. Measured, not guessed: across the corpus every
#: such image starts at or right of 0.65 of the page width and ends by 0.26 of
#: its height, so these bounds clear the furthest of them with a little room.
#:
#: This used to be one 0.5 fraction on both axes, which is not a corner but a
#: QUARTER OF THE PAGE -- and the top-right quarter of a resume is where the
#: education table goes. JA-26703 covers stale table values with small white
#: images and prints the corrected ones over them; the old bound called those
#: branding, and redacting one took every year and percentage touching it. The
#: reported "masking dates for no reason" was this.
_CORNER_MARK_LEFT = 0.6

#: How far down the page such an image may reach. The bound that matters: it
#: is what separates the header from the first section's content.
_CORNER_MARK_BOTTOM = 0.3

#: And how big such an image may be before it is content rather than
#: decoration. A scanned resume is one page-sized image and must survive; a
#: logo or a passport photo is a small fraction of the page.
_CORNER_MARK_MAX_AREA = 0.2


#: A word counts as written ON an image only when at least this much of it
#: lies inside the image's box. A word merely brushing the edge of a logo's
#: box -- its transparent margin, typically -- is beside the logo, not on it.
_WORD_ON_IMAGE = 0.5


def _words_over(box: fitz.Rect, layout: _Layout) -> bool:
    """Is anything written on top of `box`?"""
    for w in layout.words:
        wr = fitz.Rect(w[:4])
        area = wr.get_area()
        if area and (wr & box).get_area() >= _WORD_ON_IMAGE * area:
            return True
    return False


def _corner_image_rects(page: fitz.Page,
                        layout: _Layout | None = None,
                        first_page_marks: set | None = None) -> list[fitz.Rect]:
    """Branding sitting in the page's top-right corner.

    A resume that arrives with an agency's watermark stamped over its top
    corner carries that branding into the masked copy, where it is both wrong
    -- it is not this client's mark -- and identifying, since the same corner
    is where photographs go. Neither belongs in an anonymised resume.

    The corner bounds describe a page HEADER, so they are applied as-is only
    to the first page. On a later page the top of the page is body content --
    a chart or a certification badge in the top-right of page two was being
    blanked as "branding". An agency that stamps every page stamps the SAME
    image, though, so on later pages an image is removed only when it is one
    of the images already removed from page one (`first_page_marks`, image
    digests, filled in by this call on page one).

    Three things keep this off content. The corner bounds above, which is the
    main one. Size, so a scanned resume -- one page-sized image, and the whole
    document -- survives untouched. And clear space: an image with words
    printed over it is not standalone branding. Such an image is left exactly
    as it is: removing it is worse, not better, since a resume that whites out
    a stale value with one would have the old text underneath revealed. Words
    that only brush the image's edge do not count (see _words_over), and this
    runs after both redaction passes, so neither does PII that sat under the
    logo -- JA-9669 kept its agency logo because the candidate's own phone
    number ran under its corner.

    These rects are removed pixels-only (_remove_images), never through the
    normal redaction, which deletes every glyph that merely TOUCHES the
    annotation and would take the heading beside the logo with it.
    """
    rect = page.rect
    if rect.is_empty:
        return []
    cx = rect.x0 + rect.width * _CORNER_MARK_LEFT
    cy = rect.y0 + rect.height * _CORNER_MARK_BOTTOM
    limit = rect.get_area() * _CORNER_MARK_MAX_AREA
    try:
        infos = page.get_image_info(hashes=True)
    except Exception:
        return []
    first_page = page.number == 0
    rm = page.rotation_matrix
    out: list[fitz.Rect] = []
    for info in infos:
        raw = fitz.Rect(info["bbox"])           # unrotated: what removal needs
        box = raw * rm                          # visible: what "top-right" means
        if box.is_empty or box.get_area() > limit:
            continue
        if box.x0 < cx or box.y1 > cy:
            continue
        digest = info.get("digest")
        if not first_page and (first_page_marks is None or digest not in first_page_marks):
            continue
        if layout is not None and _words_over(box, layout):
            continue
        if first_page and first_page_marks is not None and digest:
            first_page_marks.add(digest)
        out.append(raw)
    return out


def _remove_images(page: fitz.Page, rects: list[fitz.Rect]) -> None:
    """Blank the image pixels under `rects` and nothing else: text and vector
    art stay, and no fill is painted over them."""
    if not rects:
        return
    for r in rects:
        page.add_redact_annot(r, fill=False)
    page.apply_redactions(images=fitz.PDF_REDACT_IMAGE_PIXELS,
                          graphics=fitz.PDF_REDACT_LINE_ART_NONE,
                          text=fitz.PDF_REDACT_TEXT_NONE)


#: A sampled fill this close to white is written as pure white, so ordinary
#: white pages are filled exactly as they always were.
_FILL_SNAP_TO_WHITE = 0.03

#: How far outside a redaction the background is sampled, in points.
_FILL_RING = 2.0


def _render_rgb(page: fitz.Page):
    """The page as an RGB array at 1 px/pt, for sampling fill colours, or None."""
    if np is None:
        return None
    try:
        pix = page.get_pixmap(colorspace=fitz.csRGB, alpha=False)
    except Exception:
        return None
    arr = np.frombuffer(pix.samples, np.uint8).reshape(pix.height, pix.stride)
    return arr[:, :pix.width * 3].reshape(pix.height, pix.width, 3)


def _background_fill(rgb, rect: fitz.Rect, page_rect: fitz.Rect) -> tuple:
    """The colour the page is around `rect`, to fill the redaction with.

    A white fill reads as blank paper only on white paper. Resumes put their
    contact block in a coloured header or sidebar more often than anywhere
    else, and there the white fill left a white box in the middle of the bar.
    Sampling a thin ring just outside the redaction and taking its median
    fills with the bar's own colour; the median ignores the odd glyph from a
    neighbouring word that the ring catches.
    """
    if rgb is None:
        return REDACT_FILL
    h, w = rgb.shape[:2]
    sx, sy = w / max(1.0, page_rect.width), h / max(1.0, page_rect.height)
    x0 = max(0, int((rect.x0 - _FILL_RING) * sx)); x1 = min(w, int((rect.x1 + _FILL_RING) * sx) + 1)
    y0 = max(0, int((rect.y0 - _FILL_RING) * sy)); y1 = min(h, int((rect.y1 + _FILL_RING) * sy) + 1)
    ix0 = max(x0, int(rect.x0 * sx)); ix1 = min(x1, int(rect.x1 * sx) + 1)
    iy0 = max(y0, int(rect.y0 * sy)); iy1 = min(y1, int(rect.y1 * sy) + 1)
    if x1 <= x0 or y1 <= y0:
        return REDACT_FILL
    box = rgb[y0:y1, x0:x1].reshape(-1, 3)
    keep = np.ones((y1 - y0, x1 - x0), bool)
    keep[iy0 - y0:iy1 - y0, ix0 - x0:ix1 - x0] = False
    ring = box[keep.reshape(-1)]
    if not len(ring):
        return REDACT_FILL
    colour = tuple(float(v) / 255 for v in np.median(ring, axis=0))
    if min(colour) >= 1 - _FILL_SNAP_TO_WHITE:
        return REDACT_FILL
    return colour


def _redact(page: fitz.Page, rects: list[fitz.Rect]) -> int:
    """Add a redaction per rect, filled with the page's own colour there, and
    apply them. Returns how many were added."""
    if not rects:
        return 0
    rgb = _render_rgb(page)
    derot = page.derotation_matrix
    for rect in rects:
        page.add_redact_annot(rect * derot, fill=_background_fill(rgb, rect, page.rect))
    page.apply_redactions()
    return len(rects)


def find_known(doc: fitz.Document, values: list[str]) -> tuple[list[str], set[str]]:
    """Which of the phone/email `values` are on the pages as text.

    Returns (looked_for, found): `looked_for` is `values` expanded and cut down
    to the phones and emails mask_pdf_bytes() would act on; `found` is those it
    can locate, by the same matching the redaction uses. A value in
    `looked_for` but not in `found` is either not in the resume at all, or in
    it somewhere text extraction cannot see -- an image, outlined text.
    """
    wanted = [v for v in pii.expand([str(s) for s in values or ()])
              if pii.classify(v) in (pii.PHONE, pii.EMAIL)]
    found: set[str] = set()
    for page in doc:
        if len(found) == len(wanted):
            break
        layout = _page_layout(page, marks=False)
        for v in wanted:
            if v in found:
                continue
            if pii.classify(v) == pii.PHONE:
                hit = _phone_rects(v, layout)
            else:
                hit = _search(page, v)
            if hit:
                found.add(v)
    return wanted, found


def mask_pdf_bytes(pdf_bytes: bytes, mask_strings: list[str],
                   watermark_png: bytes | None = None,
                   watermark_text: str = "",
                   residual_sweep: bool = True,
                   report: dict | None = None) -> tuple[bytes, int]:
    """True-redact PII strings, then overlay watermark.

    Two passes, in this order and for a reason. The first removes the values
    it was handed -- the Contact record's phone/email. The second
    (app/residual.py) then reads the page as it now stands and removes the
    phone numbers and addresses still on it: the alternate mobile that only
    ever existed in the resume body, and the address whose PDF word boxes
    search_for() could not match. Running it second rather than merging the
    two means it scores only what genuinely survived, so it cannot re-redact
    a region the first pass already cleared.

    Args:
        pdf_bytes: Raw resume PDF bytes.
        mask_strings: Phones and emails to redact. Anything else (a name) is ignored.
        watermark_png: Client watermark image bytes (PNG/JPEG). Centered on every page.
        watermark_text: Fallback text watermark if no image provided.
        residual_sweep: Run the second pass. Off only for measuring what the
            first pass does on its own.
        report: Optional dict, filled in with what was actually done:
            ``redactions`` (PII regions removed), ``images_removed`` (corner
            branding/photos blanked), ``watermark_stamped`` (True only if a
            watermark really went onto the pages -- an image that cannot be
            decoded stamps nothing), and ``scrubbed`` (non-page places
            cleared: links, form fields, comments, bookmarks, metadata).

    Returns:
        (masked_pdf_bytes, redacted_region_count) -- the count is PII
        redactions only; removed corner images are reported separately.

    Raises:
        EncryptedPdfError: the PDF needs a password to open.
    """
    doc = fitz.open(stream=pdf_bytes, filetype="pdf")
    if doc.needs_pass:
        doc.close()
        raise EncryptedPdfError(
            "This resume is a password-protected PDF, so it could not be read or masked.")
    hits = 0
    images_removed = 0
    scrubbed = 0
    stamped = False
    first_page_marks: set = set()
    # One prepared pixmap per opacity the document turns out to need (and
    # prepare_watermark() caches across documents too).
    watermarks: dict[float, fitz.Pixmap | None] = {}
    # expand() splits a Contact field holding several phone numbers into one
    # entry per number. Left whole, such a value is too long to classify as a
    # phone and gets searched as a single literal that appears in no resume --
    # so the candidate's phone goes unmasked. Done once, not per page.
    wanted = pii.expand([str(s) for s in mask_strings])

    for page in doc:
        # Index the page once -- every mask string is matched against this, and
        # reading the page is the expensive part of this loop.
        layout = _page_layout(page)

        page_rects: list[fitz.Rect] = []
        for s in wanted:
            page_rects.extend(_rects_for(page, s, layout))

        hits += _redact(page, _bridge_separators(_dedupe_rects(page_rects), layout))

        # --- second pass --------------------------------------------------
        # Re-read the page: the layout above describes the page before
        # redaction, and every rect from here has to be measured against
        # what is actually left. Clipping and label absorption are the same
        # ones the first pass uses, so a residual hit is redacted exactly
        # like a Contact-record hit, label and all.
        if residual_sweep:
            left = _page_layout(page)
            found = [g for rect, key in residual.find_residual_rects(page, left.words)
                     for g in _grow_hit(_clip_to_line(rect, key, left), left)]
            if found:
                hits += _redact(page, _bridge_separators(_dedupe_rects(found), left))
            # The glyphs under a mailto: link are gone by now; the link's own
            # URI still holds the address until this runs. Form fields and
            # comments are not page content either, so redaction never saw them.
            scrubbed += residual.scrub_links(page)
            scrubbed += residual.scrub_annotations(page, wanted)

        # Whatever branding or photograph the resume already carries in its
        # top corner goes too -- see _corner_image_rects. Last, against the
        # page as it now stands, so PII that ran under the logo (already
        # redacted) no longer shields it.
        corner = _corner_image_rects(
            page, _page_layout(page), first_page_marks)
        _remove_images(page, corner)
        images_removed += len(corner)

        # Watermark only when the client actually has one. No stand-in text:
        # a "CONFIDENTIAL" default was being stamped on every masked resume
        # for clients who had never configured a watermark at all.
        #
        # Measured here rather than once for the document, because the page
        # this reads is the page as delivered -- redactions applied, so the
        # tone is what the recruiter will actually see behind the stamp.
        if watermark_png:
            opacity = round(watermark_opacity_for(page), 2)
            if opacity not in watermarks:
                watermarks[opacity] = prepare_watermark(watermark_png, opacity)
            if watermarks[opacity] is not None:
                _watermark_image(page, watermarks[opacity])
                stamped = True
        elif watermark_text:
            _watermark_text(page, watermark_text)
            stamped = True

    # A phone or email in the document metadata or a bookmark survives
    # redaction untouched -- it is not on any page.
    if residual_sweep:
        scrubbed += residual.scrub_metadata(doc)
        scrubbed += residual.scrub_outline(doc, wanted)

    out = doc.tobytes(garbage=4, deflate=True)
    doc.close()
    if report is not None:
        report.update(redactions=hits, images_removed=images_removed,
                      watermark_stamped=stamped, scrubbed=scrubbed)
    return out, hits

#: Watermark width as a fraction of the page width. The old value effectively
#: filled a 50%-by-50% box, which on A4 is a ~300pt block across the middle of
#: the resume.
WATERMARK_WIDTH_RATIO = 0.28

#: How much of the watermark's own opacity survives on an ordinary white
#: page. A logo has to read as a stamp over the content, not as a panel.
WATERMARK_OPACITY = 0.16

#: The most ink the stamp may use, however dark the page under it. A fade
#: tuned for white disappears on a dark template, and one heavy enough for a
#: dark template is a blotch on white -- measured across page colours, the
#: same logo changed the rendered page nearly four times as much on white as
#: on dark navy. This is the ceiling on correcting for that.
WATERMARK_MAX_OPACITY = 0.34

#: A page at least this light needs no correction at all.
WATERMARK_LIGHT_TONE = 0.85

#: And below this a page counts as fully dark, so the correction cannot divide
#: by something near zero and ask for an opaque stamp.
WATERMARK_DARK_TONE = 0.30

#: A pixel at least this bright in every channel counts as background and is
#: knocked out completely -- but only for a source with no alpha channel of its
#: own. The client logo on the live org is a 554x554 RGB PNG with alpha=0: a
#: solid white square with the logo painted on it. Fading that uniformly would
#: leave a pale grey box over the text; the white has to become transparent.
WATERMARK_WHITE_CUTOFF = 240


def _page_tone(page: fitz.Page) -> float:
    """Mean lightness of the middle of `page`, 0 (black) to 1 (white).

    Sampled where the stamp is about to go, at a tiny scale -- the answer is
    an average, so a handful of pixels is as good as a million and costs
    nothing. Never fatal: a page that will not render is treated as white,
    which is the no-correction case.
    """
    r = page.rect
    box = fitz.Rect(r.width * 0.35, r.height * 0.40,
                    r.width * 0.65, r.height * 0.60)
    try:
        pix = page.get_pixmap(clip=box, matrix=fitz.Matrix(0.08, 0.08),
                              colorspace=fitz.csGRAY)
    except Exception:
        return 1.0
    samples = pix.samples
    if not samples:
        return 1.0
    return sum(samples) / (len(samples) * 255.0)


def watermark_opacity_for(page: fitz.Page) -> float:
    """How much ink this page's stamp needs to read as a stamp.

    A watermark is a fixed fraction of ink laid over whatever the resume is
    printed on, so how much of it you can see depends on that background. The
    client's blue logo changes a white page by four times as much as it
    changes a dark one, which is the other half of "the watermark shows on
    some resumes and not others" -- the first half being that it used to be
    painted underneath the page's own background and buried outright.

    Light pages are left exactly as they were.
    """
    tone = _page_tone(page)
    if tone >= WATERMARK_LIGHT_TONE:
        return WATERMARK_OPACITY
    return min(WATERMARK_MAX_OPACITY,
               WATERMARK_OPACITY / max(WATERMARK_DARK_TONE, tone))


#: Longest side a logo is prepared at. The stamp is 28% of the page wide --
#: about 170pt, ~700px at 300 dpi -- so anything larger only costs time: a
#: 2000px logo took 2.6s to prepare, per resume.
WATERMARK_MAX_SIDE = 1000

#: Prepared logos kept across documents, keyed by (image hash, opacity). A
#: batch for one client stamps the same logo on every resume; preparing it
#: once per resume was most of the watermark's cost. Raw samples are cached,
#: not Pixmap objects, so no MuPDF object is ever shared between the threads
#: that mask a batch concurrently.
_PREPARED: "OrderedDict[tuple[str, float], tuple[int, int, bytes] | None]" = OrderedDict()
_PREPARED_MAX = 32
_PREPARED_LOCK = threading.Lock()


def _prepare_samples(image_bytes: bytes, opacity: float) -> tuple[int, int, bytes] | None:
    """(width, height, premultiplied RGBA samples) for the stamp, or None if
    `image_bytes` is not an image MuPDF can decode (SVG, WebP, a corrupt file)."""
    try:
        pix = fitz.Pixmap(image_bytes)
    except Exception:
        return None
    if pix.colorspace is None:
        return None                                 # a bare mask, not a logo
    # Every colourspace that is not already RGB is converted -- CMYK included.
    # Only greyscale used to be: a CMYK JPEG (what print/brand teams export)
    # then failed the 4-channel layout check below and was returned untouched,
    # i.e. fully opaque, and blotted out the middle of every page.
    if pix.colorspace.n != 3:
        pix = fitz.Pixmap(fitz.csRGB, pix)
    while max(pix.width, pix.height) > WATERMARK_MAX_SIDE:
        pix.shrink(1)
    had_alpha = bool(pix.alpha)
    if not had_alpha:
        pix = fitz.Pixmap(pix, 1)                   # add a fully opaque alpha
    w, h = pix.width, pix.height
    samples = pix.samples
    if pix.n != 4 or len(samples) < w * h * 4:
        return None
    cutoff = WATERMARK_WHITE_CUTOFF

    if np is not None:
        a = np.frombuffer(samples, np.uint8)[:w * h * 4].reshape(h, w, 4).copy()
        # An alpha channel that is opaque everywhere says nothing about which
        # pixels are background: it is an RGB logo saved as RGBA (most design
        # tools do this), and trusting it stamped the whole white rectangle.
        if had_alpha and a[..., 3].min() == 255:
            had_alpha = False
        if not had_alpha:
            bg = (a[..., 0] >= cutoff) & (a[..., 1] >= cutoff) & (a[..., 2] >= cutoff)
            a[bg] = 0                               # background -> transparent
        visible = a[..., 3] > 0
        # Premultiplied: scale colour and alpha by the same factor (see below).
        scaled = (a.astype(np.float32) * opacity).astype(np.uint8)
        alpha = scaled[..., 3]
        alpha[visible & (alpha == 0)] = 1
        a = np.where(visible[..., None], scaled, a)
        return w, h, a.tobytes()

    data = bytearray(samples[:w * h * 4])
    if had_alpha and all(data[i] == 255 for i in range(3, len(data), 4)):
        had_alpha = False
    for i in range(0, len(data), 4):
        if not had_alpha and (data[i] >= cutoff and data[i + 1] >= cutoff
                              and data[i + 2] >= cutoff):
            data[i] = data[i + 1] = data[i + 2] = data[i + 3] = 0
            continue                                # background -> transparent
        if not data[i + 3]:
            continue                                # already transparent
        # PyMuPDF pixmap alpha is PREMULTIPLIED, so the colour channels
        # have to be scaled by the same factor as alpha. Writing straight
        # RGBA here turned the client's blue logo into a green smear:
        # (20,74,138,40) rendered as (218,247,216) instead of the correct
        # (218,227,237). Scaling all four channels keeps premultiplied
        # samples premultiplied, which is also right for a source that
        # already carried alpha.
        data[i] = int(data[i] * opacity)
        data[i + 1] = int(data[i + 1] * opacity)
        data[i + 2] = int(data[i + 2] * opacity)
        data[i + 3] = max(1, int(data[i + 3] * opacity))
    return w, h, bytes(data)


def prepare_watermark(image_bytes: bytes,
                      opacity: float = WATERMARK_OPACITY) -> fitz.Pixmap | None:
    """Turn an uploaded logo into something safe to stamp over a resume.

    Corrections, all driven by what clients actually upload:

      * any colourspace is brought to RGB (CMYK JPEGs included);
      * an opaque background is made transparent, so the logo does not arrive
        as a filled rectangle sitting on top of the text -- including an RGBA
        file whose alpha is opaque everywhere;
      * what remains is faded to WATERMARK_OPACITY, so the text underneath
        stays readable;
      * an oversized logo is shrunk to WATERMARK_MAX_SIDE first.

    A source with real transparency is trusted about which pixels are
    background -- its transparency is scaled, not second-guessed.

    Returns None when the bytes are not a decodable image; callers must then
    report that no watermark was stamped. Cached across documents.
    """
    if not image_bytes:
        return None
    key = (hashlib.sha256(image_bytes).hexdigest(), round(float(opacity), 4))
    with _PREPARED_LOCK:
        hit = key in _PREPARED
        prepared = _PREPARED.get(key)
        if hit:
            _PREPARED.move_to_end(key)
    if not hit:
        try:
            prepared = _prepare_samples(image_bytes, opacity)
        except Exception:
            prepared = None
        with _PREPARED_LOCK:
            _PREPARED[key] = prepared
            while len(_PREPARED) > _PREPARED_MAX:
                _PREPARED.popitem(last=False)
    if prepared is None:
        return None
    w, h, data = prepared
    return fitz.Pixmap(fitz.csRGB, w, h, data, True)


def _watermark_image(page: fitz.Page, pixmap: fitz.Pixmap) -> None:
    """Stamp the prepared watermark, centred on both axes.

    Sized from WATERMARK_WIDTH_RATIO with the aspect ratio preserved, so a
    wide logo does not get blown up to fill a square box the way the previous
    50%-by-50% target did.
    """
    page_rect = page.rect
    width = page_rect.width * WATERMARK_WIDTH_RATIO
    height = width * (pixmap.height / pixmap.width) if pixmap.width else width
    # Never taller than a third of the page, however tall the source is.
    max_height = page_rect.height / 3
    if height > max_height:
        width *= max_height / height
        height = max_height

    cx, cy = page_rect.width / 2, page_rect.height / 2
    page.insert_image(
        fitz.Rect(cx - width / 2, cy - height / 2, cx + width / 2, cy + height / 2),
        pixmap=pixmap,
        # ON TOP. This used to be overlay=False -- the image first in the
        # content stream, every glyph painted over it -- which reads better
        # right up until the resume paints a background of its own. A template
        # that lays down a full-page rectangle buries the watermark entirely,
        # and measured across sampled resumes two in eight did exactly that:
        # the stamp was applied, reported in watermark_used, and changed not a
        # single pixel of the rendered page. That is the "some resumes have
        # the watermark and some don't" report, and no amount of tuning the
        # fade could fix it, because the watermark was underneath an opaque
        # rectangle.
        #
        # Painting last is the only placement that does not depend on what the
        # resume itself draws. What keeps it a watermark rather than something
        # spilled on the page is WATERMARK_OPACITY, which prepare_watermark()
        # has already baked into the alpha channel.
        overlay=True,
        keep_proportion=True,
    )


def _watermark_text(page: fitz.Page, text: str) -> None:
    """Fallback: horizontal, semi-transparent watermark text, used only when
    the caller passes watermark_text and no image.

    Sized to a modest fraction of the page width (measured via real font
    metrics, not a length-based guess) so it reads as a watermark stamp
    rather than a banner that drowns out the resume content underneath.
    """
    rect = page.rect
    font = fitz.Font("helv")
    max_width = rect.width * 0.6

    font_size = 36.0
    while font_size > 8 and font.text_length(text, fontsize=font_size) > max_width:
        font_size -= 2

    # insert_textbox aligns horizontally but starts at the TOP of the box, so
    # passing the whole page put the "centered" watermark across the header.
    # A box one line tall, centred vertically, actually centres it.
    band = font_size * 1.6
    box = fitz.Rect(rect.x0, rect.height / 2 - band / 2,
                    rect.x1, rect.height / 2 + band / 2)

    page.insert_textbox(
        box,
        text,
        fontsize=font_size,
        color=(0.4, 0.4, 0.4),
        fill_opacity=0.25,
        overlay=True,
        align=fitz.TEXT_ALIGN_CENTER,
    )
