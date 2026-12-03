"""Validate an uploaded file BEFORE any heavy library touches it.

Every check here exists because a hostile or broken upload otherwise reached
Pillow / PyMuPDF / python-pptx unguarded and surfaced as an unhandled 500 and a
Sentry error (GitHub issue #33, a scanner campaign on 2026-12-02):

- a 1,600,000,000-pixel image, stopped only by Pillow's own bomb guard
- truncated or zero-size PNG/PDF, an empty PDF, a zero-page PDF
- broken PPTX packages

All failures raise ``UserInputError`` with a message safe to show the user.
The web layer turns that into a 400 and logs it at WARNING, so the system
rejecting bad input never pages Sentry.
"""

from __future__ import annotations

import io
import logging
import zipfile
from pathlib import Path

from PIL import Image

from unwatermark.errors import UserInputError

logger = logging.getLogger(__name__)

# Largest image we will decode. Everything is downscaled to 2048px on the long
# side before processing (core/multipass.py MAX_IMAGE_DIMENSION), so a bigger
# source buys no quality, only memory: 50 MP as RGBA is ~200 MB decoded.
# 50 MP still admits a 48 MP phone photo.
MAX_IMAGE_PIXELS = 50_000_000

# Pillow raises DecompressionBombError at 2x this value and warns at 1x. We
# check the header ourselves before decoding, so this is the backstop for
# images we do not pre-check (e.g. a PPTX picture the header read skipped).
Image.MAX_IMAGE_PIXELS = MAX_IMAGE_PIXELS

# Hard page/slide cap, shared with handlers/pdf.py and handlers/pptx.py.
MAX_DOCUMENT_PAGES = 15

# PDF pages are rendered at this DPI by handlers/pdf.py and the /analyze preview.
PDF_RENDER_DPI = 150

# A PPTX is a zip. Its pictures are already compressed, so the unpacked size
# sits close to the upload size (max 100 MB). Anything far beyond is a zip bomb.
MAX_PPTX_UNCOMPRESSED_BYTES = 300 * 1024 * 1024

# Pillow format names we accept for standalone images. MPO is how Pillow
# reports many phone JPEGs.
ALLOWED_IMAGE_FORMATS = frozenset({"PNG", "JPEG", "MPO", "BMP", "TIFF", "WEBP"})

IMAGE_SUFFIXES = frozenset({".png", ".jpg", ".jpeg", ".bmp", ".tiff", ".webp"})
DOCUMENT_SUFFIXES = frozenset({".pdf", ".pptx"})
SUPPORTED_SUFFIXES = IMAGE_SUFFIXES | DOCUMENT_SUFFIXES

_MAX_MP = MAX_IMAGE_PIXELS // 1_000_000


def validate_upload(source: Path | bytes, suffix: str) -> None:
    """Raise ``UserInputError`` unless ``source`` is a processable file.

    ``source`` is a path on disk (/process streams the upload to a temp file)
    or the raw bytes (/analyze holds the upload in memory).
    """
    suffix = suffix.lower()
    if suffix in IMAGE_SUFFIXES:
        _validate_image(source)
    elif suffix == ".pdf":
        _validate_pdf(source)
    elif suffix == ".pptx":
        _validate_pptx(source)
    else:
        raise UserInputError(
            f"Unsupported file type: {suffix or '(none)'}. "
            "Supported: PNG, JPEG, BMP, TIFF, WebP, PDF and PPTX."
        )


def _open_binary(source: Path | bytes):
    """Return something Pillow and zipfile can both read."""
    return io.BytesIO(source) if isinstance(source, bytes) else source


def check_pixel_count(width: int, height: int, what: str = "Image") -> None:
    """Reject zero-area and over-cap dimensions."""
    if width <= 0 or height <= 0:
        raise UserInputError(f"{what} has no pixels ({width}x{height}).")
    if width * height > MAX_IMAGE_PIXELS:
        raise UserInputError(
            f"{what} is too large ({width}x{height}, "
            f"{width * height / 1_000_000:.0f} MP). The limit is {_MAX_MP} MP."
        )


def _validate_image(source: Path | bytes) -> None:
    unreadable = UserInputError(
        "This file could not be read as an image. It may be damaged, "
        "truncated, or not actually a PNG, JPEG, BMP, TIFF or WebP file."
    )
    try:
        # Image.open reads only the header; nothing is decoded until load().
        with Image.open(_open_binary(source)) as img:
            if img.format not in ALLOWED_IMAGE_FORMATS:
                raise UserInputError(
                    f"Unsupported image format ({img.format}). "
                    "Use PNG, JPEG, BMP, TIFF or WebP."
                )
            check_pixel_count(*img.size)
            # Full decode, now that the pixel count is known to be bounded:
            # catches truncated files here instead of mid-pipeline.
            img.load()
    except UserInputError:
        raise
    except MemoryError:
        raise
    except Image.DecompressionBombError as e:
        raise UserInputError(f"Image is too large. The limit is {_MAX_MP} MP.") from e
    except Exception as e:  # any decoder failure on user input is the input's fault
        logger.info("Image validation failed: %s: %s", type(e).__name__, str(e))
        raise unreadable from e


def _validate_pdf(source: Path | bytes) -> None:
    import pymupdf as fitz  # PyMuPDF; the `fitz` alias is deprecated

    try:
        if isinstance(source, bytes):
            doc = fitz.open(stream=source, filetype="pdf")
        else:
            doc = fitz.open(str(source), filetype="pdf")
    except Exception as e:
        logger.info("PDF open failed: %s: %s", type(e).__name__, str(e))
        failed = True
    else:
        failed = False
    if failed:
        # Raised outside the except block and unchained on purpose: the fitz
        # exception's traceback pins the half-opened document, which keeps the
        # file handle open (Windows then cannot delete the upload).
        raise UserInputError(
            "This file could not be read as a PDF. It may be damaged or truncated."
        )

    try:
        if doc.needs_pass:
            raise UserInputError("This PDF is password-protected. Remove the password first.")
        page_count = doc.page_count
        if page_count == 0:
            raise UserInputError("This PDF has no pages.")
        if page_count > MAX_DOCUMENT_PAGES:
            raise UserInputError(
                f"PDF has {page_count} pages (max {MAX_DOCUMENT_PAGES}). "
                "Split the file or use the CLI for larger documents."
            )
        # Pages are rasterized at PDF_RENDER_DPI. A page declared as 200 inches
        # square renders to ~900 MP, so the page box is a bomb vector too.
        zoom = PDF_RENDER_DPI / 72.0
        for i in range(page_count):
            rect = doc[i].rect
            check_pixel_count(
                int(rect.width * zoom), int(rect.height * zoom), what=f"PDF page {i + 1}"
            )
    except UserInputError:
        raise
    except Exception as e:
        logger.info("PDF inspection failed: %s: %s", type(e).__name__, str(e))
        raise UserInputError(
            "This file could not be read as a PDF. It may be damaged or truncated."
        ) from e
    finally:
        doc.close()


def _validate_pptx(source: Path | bytes) -> None:
    unreadable = UserInputError(
        "This file could not be read as a PowerPoint (.pptx) file. "
        "It may be damaged, truncated, or an older .ppt file renamed."
    )

    try:
        with zipfile.ZipFile(_open_binary(source)) as zf:
            names = set(zf.namelist())
            if "[Content_Types].xml" not in names:
                raise unreadable
            unpacked = sum(info.file_size for info in zf.infolist())
            if unpacked > MAX_PPTX_UNCOMPRESSED_BYTES:
                raise UserInputError(
                    "This PowerPoint file unpacks to more than "
                    f"{MAX_PPTX_UNCOMPRESSED_BYTES // (1024 * 1024)} MB and was rejected."
                )
    except UserInputError:
        raise
    except Exception as e:  # BadZipFile, truncated central directory, etc.
        logger.info("PPTX zip check failed: %s: %s", type(e).__name__, str(e))
        raise unreadable from e

    from pptx import Presentation

    try:
        prs = Presentation(_open_binary(source))
        slide_count = len(prs.slides)
    except Exception as e:
        logger.info("PPTX parse failed: %s: %s", type(e).__name__, str(e))
        raise unreadable from e

    if slide_count == 0:
        raise UserInputError("This PowerPoint file has no slides.")
    if slide_count > MAX_DOCUMENT_PAGES:
        raise UserInputError(
            f"PPTX has {slide_count} slides (max {MAX_DOCUMENT_PAGES}). "
            "Split the file or use the CLI for larger presentations."
        )

    # Header-only size check on every embedded picture. Pictures that will not
    # open at all are skipped here and by the handler, not rejected.
    for slide_num, slide in enumerate(prs.slides, start=1):
        for shape in slide.shapes:
            try:
                blob = shape.image.blob
            except (AttributeError, ValueError, KeyError):
                continue  # not a picture, or a linked (not embedded) picture
            try:
                with Image.open(io.BytesIO(blob)) as img:
                    size = img.size
            except Image.DecompressionBombError as e:
                raise UserInputError(
                    f"Picture on slide {slide_num} is too large. The limit is {_MAX_MP} MP."
                ) from e
            except Exception:
                continue
            check_pixel_count(*size, what=f"Picture on slide {slide_num}")
