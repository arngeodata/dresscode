"""
CV text extraction from PDF and Word-family files (.docx / .doc / .rtf).
Returns plain text suitable for passing to the Claude API.

Extraction strategy:
  - PDF            → pdftotext -layout, then pdfplumber, then pdfminer.
  - Word-family    → convert to PDF with headless LibreOffice, then the above.
                     This captures text that python-docx silently drops (Word
                     text boxes, drawings, legacy binary .doc) and de-duplicates
                     Word's AlternateContent (modern + legacy copies). Falls back
                     to python-docx if LibreOffice is unavailable or fails.

Note: the builder still writes the OUTPUT .docx exactly as designed — LibreOffice
is used ONLY to read messy INPUT files, never to rewrite our output.
"""

import base64
import io
import logging
import os
import shutil
import subprocess
import tempfile

logger = logging.getLogger(__name__)

# LibreOffice binary (installed via the Dockerfile as `libreoffice-writer`).
_SOFFICE = shutil.which("soffice") or shutil.which("libreoffice")
_LO_TIMEOUT_SECONDS = 90

# poppler-utils. Preferred PDF reader — see _extract_from_pdf for why.
_PDFTOTEXT = shutil.which("pdftotext")
_PDFTOTEXT_TIMEOUT_SECONDS = 60
_PDFINFO = shutil.which("pdfinfo")

# When a PDF's text layer is this thin, it is not a text layer worth having and
# OCR runs instead.
#
# WHY THIS IS A PER-PAGE TEST AND NOT A TOTAL
#
# Amed Mohebbi's CV, 2 Dec 2026: five pages, two columns, fully detailed, and
# exported from a design tool with the type CONVERTED TO OUTLINES. 2,600-3,900
# vector curves per page, and the only real text was seven job-title fragments.
# The candidate got a cover sheet with no name and a CV with no profile, no
# dates, no bullets, no education and no skills. It failed silently and looked
# plausible, which is the worst way to fail.
#
# The gate used to be `if text:` — plain truthiness — so any text at all
# counted as success and OCR never ran.
#
# A total-character threshold does not fix it either. pdftotext -layout, which
# is step 1 below and the one that actually runs, pulls 1,397 characters out of
# Amed's file. A 1,000-character floor would still have passed it. What makes
# that file wrong is 1,397 characters spread over FIVE pages:
#
#     Amed (outlined)  1,397 chars /  5 pages =   279 chars/page
#     Rona (normal)    6,432 chars /  2 pages = 3,216 chars/page
#
# An order of magnitude apart, and independent of how long the CV is. 800 is
# calibrated on those two measured files plus the implied text length of the
# other 32 CVs in the log at the time, whose thinnest was ~2,850 characters
# over 2-3 pages. It is a judgement, not a derived constant — retune it from
# the character counts now logged on every extraction.
MIN_CHARS_PER_PAGE = 800

# Floor for the single-page case, where the per-page test has little to bite on.
MIN_TEXT_CHARS = 600


def extract_text(content_b64: str, content_type: str, filename: str) -> str:
    """
    Extract plain text from a base64-encoded CV file.

    Args:
        content_b64: Base64-encoded file content from Postmark attachment
        content_type: MIME type from Postmark (e.g. 'application/pdf')
        filename: Original filename — used as fallback to determine type

    Returns:
        Plain text content of the CV

    Raises:
        ValueError: If file type is unsupported or extraction fails
    """
    file_bytes = base64.b64decode(content_b64)
    ct = content_type.lower()
    fn = filename.lower()

    if "pdf" in ct or fn.endswith(".pdf"):
        return _extract_from_pdf(file_bytes)
    elif (
        "word" in ct
        or "openxmlformats" in ct
        or "opendocument" in ct
        or "rtf" in ct
        or fn.endswith((".docx", ".doc", ".rtf", ".odt"))
    ):
        return _extract_from_word(file_bytes, fn)
    else:
        raise ValueError(f"Unsupported file type: {content_type} / {filename}")


def _extract_from_pdf(file_bytes: bytes) -> str:
    """
    Extract text from PDF, PRESERVING THE LAYOUT OF THE PAGE.

    WHY THIS IS NOT JUST pdfminer.extract_text ANYMORE
    --------------------------------------------------
    Plenty of CVs set their Education or Skills block out in columns, either as
    a table or with tab stops:

        2025 - current    Certificate in Sustainability    Institute of Sust...
                          and Environmental Management     and Env Professionals
        2023              Level 3 Award in Leadership      Institute of L&M

    pdfminer's default layout analysis groups a page into blocks and emits them
    block by block. On a layout like that it returns every DATE first, then the
    qualifications, then the institutions — the rows are destroyed, and nothing
    downstream can put them back together. Claude is then asked to re-pair three
    lists of different lengths and, reasonably enough, slips a row: the Nikki
    Dekker CV came back with three qualifications against the wrong institutions
    and a date range invented out of two different rows.

    pdftotext -layout reconstructs the page as it looks, so a row stays a row and
    a wrapped cell stays indented under its own column. Verified on that CV as
    word-for-word identical to the old output — 509 words either way, nothing
    gained or lost — with the rows intact.

    Order of preference:
      1. pdftotext -layout   (poppler-utils; best column separation)
      2. pdfplumber layout=True  (pure Python, same idea, tighter gaps)
      3. pdfminer            (last resort; loses columns, but never returns
                              nothing where the others would have)
      4. OCR                 (no text layer at all)
    """
    text = ""

    # ── 1. poppler ──────────────────────────────────────────────────────────
    if _PDFTOTEXT:
        try:
            text = _pdf_via_pdftotext(file_bytes)
        except Exception as e:  # noqa: BLE001
            logger.warning(f"pdftotext failed ({e}); trying pdfplumber.")
    else:
        logger.info("pdftotext not on PATH; trying pdfplumber.")

    # ── 2. pdfplumber ───────────────────────────────────────────────────────
    if not text:
        try:
            text = _pdf_via_pdfplumber(file_bytes)
        except ImportError:
            logger.info("pdfplumber not installed; falling back to pdfminer.")
        except Exception as e:  # noqa: BLE001
            logger.warning(f"pdfplumber failed ({e}); falling back to pdfminer.")

    # ── 3. pdfminer ─────────────────────────────────────────────────────────
    if not text:
        text = _pdf_via_pdfminer(file_bytes)

    pages = _pdf_page_count(file_bytes)
    per_page = len(text) / pages if pages else len(text)

    if len(text) >= MIN_TEXT_CHARS and per_page >= MIN_CHARS_PER_PAGE:
        logger.info(f"PDF text layer: {len(text)} chars over {pages} page(s) "
                    f"({per_page:.0f}/page).")
        return text

    # ── 4. Text layer unusable → scanned, or type converted to outlines ─────
    #
    # Reached for a PARTIAL text layer as well as an empty one. See
    # MIN_CHARS_PER_PAGE: a designed CV can carry a few hundred real characters
    # while every word that matters is a vector path.
    logger.warning(
        f"PDF text layer too thin: {len(text)} chars over {pages} page(s) "
        f"({per_page:.0f}/page, need {MIN_CHARS_PER_PAGE}/page); attempting OCR."
    )

    from app.config import get_settings
    if get_settings().ocr_enabled:
        ocr_text = _ocr_pdf(file_bytes)
        if len(ocr_text) > len(text):
            # Strictly better than the text layer. If OCR somehow returns less,
            # the original is kept rather than thrown away.
            logger.info(f"OCR recovered {len(ocr_text)} chars "
                        f"(text layer had {len(text)}).")
            return ocr_text
        logger.warning(f"OCR returned {len(ocr_text)} chars, no better than the "
                       f"text layer's {len(text)}; keeping the text layer.")
    else:
        logger.warning("OCR disabled (DRESSCODE_OCR_ENABLED); cannot recover this PDF.")

    if text:
        # Thin is still better than failing outright. It goes out looking
        # sparse, which is the signal to triage the file by hand.
        return text

    raise ValueError("PDF appears to be scanned/image-only — no extractable text found.")


def _pdf_page_count(file_bytes: bytes) -> int:
    """
    Page count via poppler's pdfinfo, which is already a hard dependency on the
    main extraction path. Returns 1 on any failure, which makes the per-page
    test collapse to the plain MIN_TEXT_CHARS floor rather than misfiring.
    """
    if not _PDFINFO:
        return 1
    try:
        with tempfile.TemporaryDirectory() as tmp:
            src = os.path.join(tmp, "input.pdf")
            with open(src, "wb") as fh:
                fh.write(file_bytes)
            proc = subprocess.run([_PDFINFO, src], capture_output=True, timeout=20)
        for line in proc.stdout.decode("utf-8", "ignore").splitlines():
            if line.startswith("Pages:"):
                return max(1, int(line.split()[1]))
    except Exception as e:  # noqa: BLE001
        logger.warning(f"pdfinfo page count failed ({e}); assuming 1 page.")
    return 1


def _pdf_via_pdftotext(file_bytes: bytes) -> str:
    """poppler's pdftotext with -layout. Reads from a temp file, not stdin, so a
    malformed PDF fails cleanly rather than hanging on a pipe."""
    with tempfile.TemporaryDirectory() as tmp:
        src = os.path.join(tmp, "input.pdf")
        with open(src, "wb") as fh:
            fh.write(file_bytes)
        proc = subprocess.run(
            [_PDFTOTEXT, "-layout", "-enc", "UTF-8", src, "-"],
            capture_output=True,
            timeout=_PDFTOTEXT_TIMEOUT_SECONDS,
        )
    if proc.returncode != 0:
        raise ValueError(proc.stderr.decode("utf-8", "ignore")[:200] or "pdftotext failed")
    return proc.stdout.decode("utf-8", "ignore").strip()


def _pdf_via_pdfplumber(file_bytes: bytes) -> str:
    """Pure-Python layout mode. Same idea as pdftotext -layout, and the fallback
    when poppler is not installed on the host."""
    import pdfplumber

    pages = []
    with pdfplumber.open(io.BytesIO(file_bytes)) as pdf:
        for page in pdf.pages:
            pages.append(page.extract_text(layout=True) or "")
    return "\n".join(pages).strip()


def _pdf_via_pdfminer(file_bytes: bytes) -> str:
    """The original path. Kept as a last resort: it loses column structure, but
    it has read every CV we have ever processed, so it never comes out worse
    than nothing."""
    try:
        from pdfminer.high_level import extract_text_to_fp
        from pdfminer.layout import LAParams

        output = io.StringIO()
        extract_text_to_fp(
            io.BytesIO(file_bytes),
            output,
            laparams=LAParams(),
            output_type="text",
            codec="utf-8",
        )
        return output.getvalue().strip()
    except ImportError:
        raise RuntimeError("pdfminer.six is not installed. Run: pip install pdfminer.six")
    except Exception as e:
        logger.error(f"PDF extraction failed: {e}")
        raise ValueError(f"Could not extract text from PDF: {e}") from e


def _ocr_pdf(file_bytes: bytes) -> str:
    """
    OCR fallback for PDFs with no text layer (scanned / photographed / image-only).
    Rasterises each page with pdf2image (poppler) and runs Tesseract via
    pytesseract. Bounded by ocr_max_pages so a huge file can't stall the worker.
    Returns extracted text, or "" if OCR is unavailable or finds nothing.
    """
    try:
        import pytesseract
        from pdf2image import convert_from_bytes
    except ImportError:
        logger.warning("OCR libraries not installed (pytesseract / pdf2image); skipping OCR.")
        return ""

    from app.config import get_settings
    settings = get_settings()

    try:
        # ocr_max_pages = 0 means no cap. A CV that needs OCR is already an
        # exception, and truncating it to the first N pages loses exactly the
        # career history that makes it worth formatting.
        max_pages = settings.ocr_max_pages or None
        images = convert_from_bytes(
            file_bytes,
            dpi=settings.ocr_dpi,
            fmt="png",
            last_page=max_pages,
        )
    except Exception as e:
        logger.error(f"OCR rasterisation failed: {e}")
        return ""

    pages = []
    for i, img in enumerate(images):
        try:
            pages.append(pytesseract.image_to_string(img, lang="eng"))
        except Exception as e:
            logger.error(f"OCR failed on page {i + 1}: {e}")

    return "\n".join(pages).strip()


def _extract_from_word(file_bytes: bytes, filename: str) -> str:
    """
    Word-family (.docx / .doc / .rtf): LibreOffice → PDF → pdfminer, with a
    python-docx fallback so the pipeline keeps working if LibreOffice is missing.
    """
    if _SOFFICE:
        try:
            text = _extract_via_libreoffice(file_bytes, filename)
            if text:
                return text
            logger.warning("LibreOffice produced no text; falling back to python-docx.")
        except Exception as e:
            logger.warning(f"LibreOffice extraction failed ({e}); falling back to python-docx.")
    else:
        logger.warning("LibreOffice (soffice) not found on PATH; using python-docx fallback.")

    return _extract_from_docx_pythondocx(file_bytes)


def _extract_via_libreoffice(file_bytes: bytes, filename: str) -> str:
    """
    Convert a Word-family file to PDF with headless LibreOffice, then run the
    existing pdfminer extractor. Uses a throwaway temp dir + per-run user profile
    so it is safe in a container, and enforces a timeout so a hung conversion
    can't stall the worker.
    """
    ext = os.path.splitext(filename)[1].lower()
    if ext not in (".docx", ".doc", ".rtf", ".odt"):
        ext = ".docx"

    with tempfile.TemporaryDirectory() as tmp:
        src = os.path.join(tmp, "input" + ext)
        with open(src, "wb") as fh:
            fh.write(file_bytes)

        profile = os.path.join(tmp, "lo_profile")
        cmd = [
            _SOFFICE,
            "--headless",
            "--norestore",
            "--nolockcheck",
            "--nodefault",
            f"-env:UserInstallation=file://{profile}",
            "--convert-to",
            "pdf",
            "--outdir",
            tmp,
            src,
        ]
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                timeout=_LO_TIMEOUT_SECONDS,
                env={**os.environ, "HOME": tmp},
            )
        except subprocess.TimeoutExpired as e:
            raise ValueError(
                f"LibreOffice conversion timed out after {_LO_TIMEOUT_SECONDS}s"
            ) from e

        pdf_path = os.path.join(tmp, "input.pdf")
        if proc.returncode != 0 or not os.path.exists(pdf_path):
            stderr = proc.stderr.decode("utf-8", "ignore")[:300]
            raise ValueError(
                f"LibreOffice conversion failed (rc={proc.returncode}): {stderr}"
            )

        with open(pdf_path, "rb") as fh:
            pdf_bytes = fh.read()

    return _extract_from_pdf(pdf_bytes)


def _extract_from_docx_pythondocx(file_bytes: bytes) -> str:
    """Fallback: extract text from DOCX using python-docx (paragraphs + tables).

    Note: python-docx does NOT read Word text boxes/drawings, so this is a
    best-effort fallback only — the LibreOffice path above is preferred.
    """
    try:
        from docx import Document

        doc = Document(io.BytesIO(file_bytes))
        paragraphs = []

        for para in doc.paragraphs:
            text = para.text.strip()
            if text:
                paragraphs.append(text)

        # Also extract text from tables
        for table in doc.tables:
            for row in table.rows:
                row_texts = [cell.text.strip() for cell in row.cells if cell.text.strip()]
                if row_texts:
                    paragraphs.append(" | ".join(row_texts))

        text = "\n".join(paragraphs).strip()

        if not text:
            raise ValueError(
                "DOCX appears to be empty — no extractable text found "
                "(content may be in text boxes that require LibreOffice)."
            )

        return text

    except ImportError:
        raise RuntimeError("python-docx is not installed. Run: pip install python-docx")
    except Exception as e:
        logger.error(f"DOCX (python-docx) extraction failed: {e}")
        raise ValueError(f"Could not extract text from DOCX: {e}") from e
