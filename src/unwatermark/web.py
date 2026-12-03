"""FastAPI web interface — upload, annotate, analyze, remove, compare."""

from __future__ import annotations

import asyncio
import io
import ipaddress
import json
import logging
import os
import re
import secrets
import sys
import tempfile
import threading
import uuid
from contextlib import asynccontextmanager
from pathlib import Path

import sentry_sdk
from fastapi import FastAPI, File, Form, Request, UploadFile
from fastapi.exceptions import HTTPException
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response, StreamingResponse
from PIL import Image
from slowapi import Limiter
from slowapi.errors import RateLimitExceeded
from starlette.middleware.base import BaseHTTPMiddleware

from unwatermark.cli import _get_handler
from unwatermark.config import load_config, validate_env
from unwatermark.core.detector import detect_watermark
from unwatermark.core.multipass import constrain_image_size
from unwatermark.core.replicate_helpers import ReplicateRateLimitExhausted
from unwatermark.core.upload_validation import (
    IMAGE_SUFFIXES,
    SUPPORTED_SUFFIXES,
    validate_upload,
)
from unwatermark.errors import UserInputError
from unwatermark.models.analysis import RemovalStrategy, WatermarkRegion
from unwatermark.models.annotation import UserAnnotation
from unwatermark.pages import (
    ABOUT_PAGE,
    APP_PAGE,
    CONTACT_PAGE,
    HELP_PAGE,
    LANDING_PAGE,
    NOT_FOUND_PAGE,
    PRIVACY_PAGE,
    TERMS_PAGE,
)

# ---------------------------------------------------------------------------
# Structured logging
# ---------------------------------------------------------------------------

def _configure_logging() -> None:
    """Configure JSON structured logging for production, human-readable for dev."""
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    handler = logging.StreamHandler(sys.stderr)
    if os.getenv("ENVIRONMENT", "production") == "development":
        fmt = logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
    else:
        fmt = logging.Formatter(
            '{"time":"%(asctime)s","level":"%(levelname)s","logger":"%(name)s","message":"%(message)s"}'
        )
    handler.setFormatter(fmt)
    root.handlers = [handler]


_configure_logging()
logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Env validation (fail fast on missing required vars)
# ---------------------------------------------------------------------------

validate_env()


# ---------------------------------------------------------------------------
# Sentry error monitoring
# ---------------------------------------------------------------------------

_sentry_dsn = os.getenv("SENTRY_DSN", "")
_sentry_env = os.getenv("ENVIRONMENT", "production")


def _sentry_before_send(event, hint):
    """Drop operational rate-limit events so they don't page on-call.

    Replicate throttling is a known-recoverable condition the user sees as a
    friendly 429; it isn't a bug. We still log it locally via stderr so it's
    visible in `docker logs`, just not in Sentry's alert stream.
    """
    exc_info = hint.get("exc_info") if hint else None
    if exc_info:
        exc = exc_info[1]
        if isinstance(exc, (ReplicateRateLimitExhausted, UserInputError)):
            return None
        msg = str(exc).lower()
        if "throttled" in msg and ("429" in msg or "rate limit" in msg):
            return None
    return event


# Only report to Sentry in production. Local dev runs share .env (and its DSN)
# with prod, so without this gate every local crash flushes events to the
# production project's alert stream.
if _sentry_dsn and _sentry_env == "production":
    sentry_sdk.init(
        dsn=_sentry_dsn,
        traces_sample_rate=0.1,
        environment=_sentry_env,
        before_send=_sentry_before_send,
    )
    logger.info("Sentry initialized")
elif _sentry_dsn:
    logger.info("Sentry skipped (ENVIRONMENT=%s, not production)", _sentry_env)
else:
    logger.warning("SENTRY_DSN not set — error reporting disabled")


# ---------------------------------------------------------------------------
# App init
# ---------------------------------------------------------------------------

@asynccontextmanager
async def _lifespan(_app: FastAPI):
    """Start the output sweeper on startup; stop it on shutdown."""
    task = asyncio.create_task(_sweep_loop())
    logger.info(
        "Output sweeper started (TTL=%ds, interval=%ds)",
        DOWNLOAD_TTL_SECONDS,
        SWEEP_INTERVAL_SECONDS,
    )
    try:
        yield
    finally:
        task.cancel()


app = FastAPI(
    title="Unwatermark", description="AI-powered watermark removal", lifespan=_lifespan
)


# ---------------------------------------------------------------------------
# Security headers middleware
# ---------------------------------------------------------------------------

class SecurityHeadersMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["X-DNS-Prefetch-Control"] = "off"
        response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
        response.headers["Permissions-Policy"] = (
            "camera=(), microphone=(), geolocation=(), interest-cohort=()"
        )
        if request.url.scheme == "https" or request.headers.get("x-forwarded-proto") == "https":
            response.headers["Strict-Transport-Security"] = "max-age=63072000; includeSubDomains"
        return response


app.add_middleware(SecurityHeadersMiddleware)


# ---------------------------------------------------------------------------
# Rate limiting
# ---------------------------------------------------------------------------

# Caddy is the primary per-IP limiter (see AGENTS.md); this is the second layer
# and the only place with per-hour caps. Caddy runs on the host and proxies to
# the container, so every request arrives from the Docker bridge gateway
# (172.18.0.1). Keying on that peer address made these limits one bucket shared
# by every user. The real client IP is in X-Forwarded-For.
#
# Why trusting X-Forwarded-For is safe here: the app port is bound to
# 127.0.0.1 on the host, so only a local process can be the peer, and Caddy
# (no trusted_proxies configured) discards any X-Forwarded-For the client sent
# and writes the real address. The header is honoured ONLY when the peer is a
# loopback/private address; a public peer is used as-is. The right-most entry
# is the one added by the nearest proxy.
#
# Storage is in-memory: correct for one container running one uvicorn worker.
# Counters reset on deploy; Caddy's do not.
PROCESS_RATE_LIMIT = "10/minute;60/hour"
ANALYZE_RATE_LIMIT = "20/minute;120/hour"


def _client_ip(request: Request) -> str:
    """Rate-limit key: the real client IP. Never raises."""
    peer = request.client.host if request.client else ""
    try:
        peer_ip = ipaddress.ip_address(peer)
    except ValueError:
        return peer or "unknown"
    if peer_ip.is_loopback or peer_ip.is_private:
        forwarded = request.headers.get("x-forwarded-for", "")
        candidate = forwarded.split(",")[-1].strip()
        if candidate:
            try:
                return str(ipaddress.ip_address(candidate))
            except ValueError:
                pass
    return str(peer_ip)


limiter = Limiter(key_func=_client_ip)
app.state.limiter = limiter


@app.exception_handler(RateLimitExceeded)
async def rate_limit_handler(request: Request, exc: RateLimitExceeded):
    # exc.detail is text like "10 per 1 minute"; Retry-After must be seconds.
    try:
        retry_after = int(exc.limit.limit.get_expiry())
    except Exception:
        retry_after = 60
    return JSONResponse(
        {"error": "Rate limit exceeded. Please wait and try again."},
        status_code=429,
        headers={"Retry-After": str(retry_after)},
    )

# Inline SVG favicon — eye-off icon matching the brand
FAVICON_SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32">'
    '<rect width="32" height="32" rx="6" fill="#2563eb"/>'
    '<g transform="translate(4,4)" stroke="#fff" stroke-width="1.8" '
    'stroke-linecap="round" fill="none">'
    '<path d="M2 12s3-7 10-7 10 7 10 7-3 7-10 7S2 12 2 12z"/>'
    '<circle cx="12" cy="12" r="3"/>'
    '<line x1="2" y1="2" x2="22" y2="22"/>'
    '</g></svg>'
)

# Download token store — persists to disk so tokens survive server reloads
_DOWNLOAD_DIR = Path(tempfile.gettempdir()) / "unwatermark_downloads"
_DOWNLOAD_DIR.mkdir(exist_ok=True)
_DOWNLOAD_DIR_RESOLVED = _DOWNLOAD_DIR.resolve()

# Download tokens are 128 random bits as 32 lowercase hex chars (_new_token).
# The token becomes part of a filesystem path, so it is matched against this
# exact shape BEFORE any path is built (GitHub issue #33: a scanner sent
# `..%2f..%2fetc%2fpasswd`, NUL bytes and extension-swapped tokens).
_TOKEN_RE = re.compile(r"[0-9a-f]{32}")


def _new_token() -> str:
    return secrets.token_hex(16)


def _token_meta_path(token: str) -> Path | None:
    """Return the metadata file for a well-formed token, or None.

    None means "treat as not found": the token is malformed or would resolve
    outside the download directory. Existence is not checked here.
    """
    if not _TOKEN_RE.fullmatch(token):
        return None
    path = (_DOWNLOAD_DIR / f"{token}.json").resolve()
    if path.parent != _DOWNLOAD_DIR_RESOLVED:
        return None
    return path


def _load_token_meta(token: str) -> dict | None:
    """Read a token's metadata, or None if malformed, missing or unreadable."""
    meta_file = _token_meta_path(token)
    if meta_file is None:
        logger.info("Rejected malformed download token (len=%d)", len(token))
        return None
    try:
        meta = json.loads(meta_file.read_text())
    except FileNotFoundError:
        # Expired (swept) or never issued. Normal; not a server fault.
        logger.info("Download token not found: %s", token)
        return None
    except (OSError, json.JSONDecodeError):
        logger.warning("Unreadable metadata for download token %s", token)
        return None
    return meta if isinstance(meta, dict) else None

# Serialize heavy processing — only one /process request at a time.
# The Hetzner box is shared with other services and the container has no
# memory limit, so two large jobs at once could starve its neighbours.
_processing_semaphore = asyncio.Semaphore(1)

# Max upload size: 100MB (prevents accidental huge uploads from eating RAM)
MAX_UPLOAD_BYTES = 100 * 1024 * 1024

# Output retention — cleaned files are deleted by the background sweeper after this.
# Long enough for the user to download, short enough that abandoned jobs don't pile up.
DOWNLOAD_TTL_SECONDS = int(os.getenv("DOWNLOAD_TTL_SECONDS", "3600"))  # 1 hour
SWEEP_INTERVAL_SECONDS = int(os.getenv("SWEEP_INTERVAL_SECONDS", "600"))  # 10 minutes


# ---------------------------------------------------------------------------
# Output cleanup sweeper
# ---------------------------------------------------------------------------

def _sweep_expired_outputs(ttl_seconds: int = DOWNLOAD_TTL_SECONDS) -> int:
    """Delete download tokens, output files, and preview dirs older than TTL.

    Iterates token JSON files (the source of truth) and follows pointers to
    the cleaned output file and preview directory. Returns the number of
    tokens swept.
    """
    import shutil
    import time

    cutoff = time.time() - ttl_seconds
    swept = 0
    for meta_file in _DOWNLOAD_DIR.glob("*.json"):
        try:
            if meta_file.stat().st_mtime > cutoff:
                continue
            try:
                meta = json.loads(meta_file.read_text())
            except (json.JSONDecodeError, OSError):
                meta = {}
            output_path = meta.get("path")
            if output_path:
                Path(output_path).unlink(missing_ok=True)
            preview_dir = meta.get("preview_dir")
            if preview_dir:
                shutil.rmtree(preview_dir, ignore_errors=True)
            meta_file.unlink(missing_ok=True)
            swept += 1
        except Exception:
            logger.exception("Sweeper failed on %s", meta_file)
    if swept:
        logger.info("Sweeper deleted %d expired download(s)", swept)
    return swept


async def _sweep_loop() -> None:
    """Background task: run the sweeper on an interval until shutdown."""
    while True:
        try:
            await asyncio.to_thread(_sweep_expired_outputs)
        except Exception:
            logger.exception("Sweep loop iteration failed")
        await asyncio.sleep(SWEEP_INTERVAL_SECONDS)


# ---------------------------------------------------------------------------
# Pages
# ---------------------------------------------------------------------------

# GET and HEAD: UptimeRobot's free tier probes with HEAD, and a GET-only route
# answers 405, which the monitor reports as DOWN (same fix as cushlabs-vitals).
@app.api_route("/", methods=["GET", "HEAD"], response_class=HTMLResponse)
async def index():
    return LANDING_PAGE


@app.get("/app", response_class=HTMLResponse)
async def app_page():
    return APP_PAGE


@app.get("/help", response_class=HTMLResponse)
async def help_page():
    return HELP_PAGE


@app.get("/about", response_class=HTMLResponse)
async def about_page():
    return ABOUT_PAGE


@app.get("/contact", response_class=HTMLResponse)
async def contact_page():
    return CONTACT_PAGE


@app.get("/terms", response_class=HTMLResponse)
async def terms_page():
    return TERMS_PAGE


@app.get("/privacy", response_class=HTMLResponse)
async def privacy_page():
    return PRIVACY_PAGE


@app.get("/favicon.ico")
async def favicon():
    return Response(content=FAVICON_SVG, media_type="image/svg+xml")


@app.get("/og-image.png")
async def og_image():
    """Generate a branded Open Graph image (1200x630) on the fly."""
    img = Image.new("RGB", (1200, 630), color=(37, 99, 235))
    # Dark gradient band at bottom
    from PIL import ImageDraw
    draw = ImageDraw.Draw(img)
    draw.rectangle([(0, 420), (1200, 630)], fill=(15, 23, 42))
    # Title text
    draw.text((80, 180), "Unwatermark", fill=(255, 255, 255))
    draw.text((80, 260), "AI-Powered Watermark Removal", fill=(200, 220, 255))
    draw.text((80, 470), "Images  |  PDFs  |  Presentations", fill=(148, 163, 184))
    draw.text((80, 530), "cushlabs.ai", fill=(96, 165, 250))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    buf.seek(0)
    return Response(content=buf.getvalue(), media_type="image/png")


@app.api_route("/healthz", methods=["GET", "HEAD"])
async def healthz():
    """Health check endpoint — used by external ping services to keep the server warm."""
    return JSONResponse({"status": "ok"})


# ---------------------------------------------------------------------------
# SEO — robots.txt and sitemap.xml
# ---------------------------------------------------------------------------

_SITE_URL = "https://unwatermark.cushlabs.ai"

_ROBOTS_TXT = f"""User-agent: *
Allow: /
Disallow: /analyze
Disallow: /process
Disallow: /download/

Sitemap: {_SITE_URL}/sitemap.xml
"""

_SITEMAP_XML = f"""<?xml version="1.0" encoding="UTF-8"?>
<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
  <url><loc>{_SITE_URL}/</loc><priority>1.0</priority><changefreq>weekly</changefreq></url>
  <url><loc>{_SITE_URL}/app</loc><priority>0.9</priority><changefreq>weekly</changefreq></url>
  <url><loc>{_SITE_URL}/help</loc><priority>0.7</priority><changefreq>monthly</changefreq></url>
  <url><loc>{_SITE_URL}/about</loc><priority>0.6</priority><changefreq>monthly</changefreq></url>
  <url><loc>{_SITE_URL}/contact</loc><priority>0.5</priority><changefreq>monthly</changefreq></url>
  <url><loc>{_SITE_URL}/terms</loc><priority>0.3</priority><changefreq>yearly</changefreq></url>
  <url><loc>{_SITE_URL}/privacy</loc><priority>0.3</priority><changefreq>yearly</changefreq></url>
</urlset>
"""


@app.get("/robots.txt")
async def robots_txt():
    return Response(content=_ROBOTS_TXT.strip(), media_type="text/plain")


@app.get("/sitemap.xml")
async def sitemap_xml():
    return Response(content=_SITEMAP_XML.strip(), media_type="application/xml")


# ---------------------------------------------------------------------------
# API endpoints
# ---------------------------------------------------------------------------

@app.post("/analyze")
@limiter.limit(ANALYZE_RATE_LIMIT)
async def analyze_file(
    request: Request,
    file: UploadFile = File(...),
    description: str = Form(""),
    location: str = Form(""),
    region_x: int = Form(-1),
    region_y: int = Form(-1),
    region_w: int = Form(-1),
    region_h: int = Form(-1),
):
    """Analyze an uploaded file for watermarks."""
    content = await file.read()
    if len(content) > MAX_UPLOAD_BYTES:
        return JSONResponse(
            {"error": f"File too large (max {MAX_UPLOAD_BYTES // (1024*1024)}MB)."},
            status_code=400,
        )
    suffix = Path(file.filename).suffix.lower() if file.filename else ""
    is_image = suffix in IMAGE_SUFFIXES

    try:
        await asyncio.to_thread(validate_upload, content, suffix)
    except UserInputError as e:
        logger.warning("Rejected /analyze upload from %s: %s", _client_ip(request), e)
        return JSONResponse({"error": str(e)}, status_code=400)

    # Combine description + location into a single annotation string
    combined_desc = _combine_description(description, location)

    annotation = _build_annotation(
        combined_desc, region_x, region_y, region_w, region_h
    )
    config = load_config()

    if not is_image:
        # Extract first page/slide as an image and run real AI analysis on it
        preview_image = _extract_preview(content, suffix)
        if preview_image is not None:
            try:
                analysis = detect_watermark(preview_image, config, annotation)
                return JSONResponse({
                    "watermark_found": analysis.watermark_found,
                    "region": {
                        "x": analysis.region.x,
                        "y": analysis.region.y,
                        "width": analysis.region.width,
                        "height": analysis.region.height,
                    },
                    "description": analysis.description,
                    "background_type": analysis.background_type.value,
                    "strategy": analysis.strategy.value,
                    "confidence": analysis.confidence,
                    "reasoning": (
                        f"{analysis.reasoning} "
                        "Each page will be analyzed independently during processing."
                    ),
                })
            except Exception as e:
                logger.warning(f"Preview analysis failed, using fallback: {e}")

        # Fallback if preview extraction fails
        return JSONResponse({
            "watermark_found": True,
            "region": {"x": 0, "y": 0, "width": 0, "height": 0},
            "description": combined_desc or "Watermark",
            "background_type": "mixed",
            "strategy": "clone_stamp",
            "confidence": 0.5,
            "reasoning": (
                "Could not preview this document type. "
                "Each page will be analyzed during processing. "
                "Click Remove Watermark to proceed."
            ),
        })

    try:
        image = Image.open(io.BytesIO(content))
        image = constrain_image_size(image)
    except Exception:
        return JSONResponse(
            {"error": "Could not open file as an image. Check the file format."},
            status_code=400,
        )

    try:
        analysis = detect_watermark(image, config, annotation)
    except ReplicateRateLimitExhausted as e:
        logger.warning("Analysis throttled by Replicate: %s", e)
        return JSONResponse(
            {"error": _friendly_error(e)}, status_code=429,
            headers={"Retry-After": "60"},
        )
    except Exception as e:
        logger.exception("Analysis failed")
        return JSONResponse(
            {"error": _friendly_error(e)}, status_code=500
        )

    return JSONResponse({
        "watermark_found": analysis.watermark_found,
        "region": {
            "x": analysis.region.x,
            "y": analysis.region.y,
            "width": analysis.region.width,
            "height": analysis.region.height,
        },
        "description": analysis.description,
        "background_type": analysis.background_type.value,
        "strategy": analysis.strategy.value,
        "confidence": analysis.confidence,
        "reasoning": analysis.reasoning,
    })


@app.post("/process")
@limiter.limit(PROCESS_RATE_LIMIT)
async def process_file(
    request: Request,
    file: UploadFile = File(...),
    description: str = Form(""),
    location: str = Form(""),
    strategy: str = Form(""),
    region_x: int = Form(-1),
    region_y: int = Form(-1),
    region_w: int = Form(-1),
    region_h: int = Form(-1),
):
    """Process with streaming progress — returns newline-delimited JSON events.

    Each line is a JSON object:
      {"type": "progress", "message": "...", "pct": 50}
      {"type": "complete", "download_token": "abc123"}
      {"type": "error", "message": "..."}
    """
    suffix = Path(file.filename).suffix.lower() if file.filename else ""
    handler = _get_handler(suffix) if suffix in SUPPORTED_SUFFIXES else None
    if handler is None:
        return JSONResponse(
            {"error": f"Unsupported file type: {suffix or '(none)'}"},
            status_code=400,
        )

    # The UI never sends a strategy; only API callers do. Validate it here so an
    # unknown value is a 422, not a ValueError deep in the pipeline.
    if strategy and strategy not in {s.value for s in RemovalStrategy}:
        return JSONResponse(
            {
                "error": f"Unknown strategy: {strategy!r}. "
                f"Use one of: {', '.join(s.value for s in RemovalStrategy)}."
            },
            status_code=422,
        )

    # Stream upload to disk in chunks instead of buffering entire file in RAM
    with tempfile.NamedTemporaryFile(suffix=suffix, delete=False) as tmp_in:
        total_bytes = 0
        while chunk := await file.read(64 * 1024):  # 64KB chunks
            total_bytes += len(chunk)
            if total_bytes > MAX_UPLOAD_BYTES:
                Path(tmp_in.name).unlink(missing_ok=True)
                return JSONResponse(
                    {"error": f"File too large (max {MAX_UPLOAD_BYTES // (1024*1024)}MB)."},
                    status_code=400,
                )
            tmp_in.write(chunk)
        tmp_in.flush()
        input_path = Path(tmp_in.name)

    # Check type, pixel count, page count etc. before any library processes it.
    # A rejected file is a clean 400 with a message the UI shows, never a 500.
    rejection: str | None = None
    try:
        await asyncio.to_thread(validate_upload, input_path, suffix)
    except UserInputError as e:
        rejection = str(e)
    if rejection is not None:
        # Unlinked outside the except block so no exception traceback is still
        # pinning a library's open handle on the file.
        input_path.unlink(missing_ok=True)
        logger.warning("Rejected /process upload from %s: %s", _client_ip(request), rejection)
        return JSONResponse({"error": rejection}, status_code=400)

    combined_desc = _combine_description(description, location)
    annotation = _build_annotation(
        combined_desc, region_x, region_y, region_w, region_h
    )
    config = load_config()
    force_strategy = strategy if strategy else None

    # Reset the SAM circuit breaker for each new upload. Previously only the
    # (disabled) Florence-2 flag was reset, so one SAM failure turned off
    # pixel-precise masks for every later job until the container restarted.
    import unwatermark.core.detector as _det
    _det._sam_disabled = False
    output_path = input_path.with_stem(input_path.stem + "_clean")
    original_filename = file.filename or "file"
    is_document = suffix in (".pdf", ".pptx")

    # For documents, create a preview directory for before/after comparison images
    preview_dir: Path | None = None
    if is_document:
        preview_dir = _DOWNLOAD_DIR / f"previews_{uuid.uuid4().hex[:8]}"
        preview_dir.mkdir(exist_ok=True)

    # Progress state shared between the processing thread and the generator
    progress_events: list[dict] = []
    done_event = threading.Event()
    error_holder: list[str] = []

    def on_progress(message: str, pct: int) -> None:
        progress_events.append({"type": "progress", "message": message, "pct": pct})

    def run_handler() -> None:
        try:
            logger.info(
                f"Starting handler: input={input_path}, output={output_path}, "
                f"suffix={suffix}, strategy={force_strategy}"
            )
            handler(
                input_path, output_path, config, annotation, force_strategy,
                on_progress=on_progress,
                **({"preview_dir": preview_dir} if preview_dir else {}),
            )
            logger.info(f"Handler completed. Output exists: {output_path.exists()}")
        except UserInputError as e:
            # Input rejected by a guard (page count, etc.) — not a bug, don't page Sentry.
            logger.warning("Rejected upload: %s", e)
            error_holder.append(str(e))
        except ReplicateRateLimitExhausted as e:
            # Replicate throttle exhausted — operational, not a bug.
            # Sentry's before_send filter drops this; log as warning, not error.
            logger.warning("Replicate rate limit exhausted: %s", e)
            error_holder.append(_friendly_error(e))
        except Exception as e:
            logger.exception("Processing failed")
            error_holder.append(_friendly_error(e))
        finally:
            # Clean up input temp file — output is kept for download
            input_path.unlink(missing_ok=True)
            done_event.set()

    # Serialize processing — only one heavy job at a time (512MB RAM limit)
    acquired = _processing_semaphore.locked()
    if acquired:
        on_progress("Waiting for previous job to finish...", 0)

    async def guarded_stream():
        async with _processing_semaphore:
            # Run the handler in a thread so we can stream progress
            thread = threading.Thread(target=run_handler, daemon=True)
            thread.start()

            sent = 0
            while not done_event.is_set():
                done_event.wait(timeout=0.3)
                while sent < len(progress_events):
                    yield json.dumps(progress_events[sent]) + "\n"
                    sent += 1

            # Flush remaining
            while sent < len(progress_events):
                yield json.dumps(progress_events[sent]) + "\n"
                sent += 1

            if error_holder:
                yield json.dumps({"type": "error", "message": error_holder[0]}) + "\n"
            else:
                token = _new_token()
                # Persist token mapping to disk so it survives server reloads
                meta = {"path": str(output_path), "name": f"clean_{original_filename}"}
                # Include preview info for document comparison UI
                if preview_dir is not None:
                    meta["preview_dir"] = str(preview_dir)
                    # Count how many pages were processed
                    page_count = len(list(preview_dir.glob("before_*.jpg")))
                    meta["page_count"] = page_count
                (_DOWNLOAD_DIR / f"{token}.json").write_text(json.dumps(meta))
                logger.info(f"Download ready: token={token}, path={output_path}")
                complete_evt: dict = {"type": "complete", "download_token": token}
                if preview_dir is not None:
                    complete_evt["page_count"] = meta.get("page_count", 0)
                yield json.dumps(complete_evt) + "\n"

    return StreamingResponse(guarded_stream(), media_type="application/x-ndjson")


@app.get("/download/{token}")
async def download_file(token: str):
    """Download a processed file by token."""
    not_found = JSONResponse({"error": "Download expired or not found."}, status_code=404)
    meta = _load_token_meta(token)
    if meta is None or not meta.get("path"):
        return not_found

    path = Path(meta["path"])
    name = meta.get("name", "clean_file")

    if not path.is_file():
        # Metadata outlived its output (e.g. container restart wiped /tmp
        # partially). Not a code fault; drop the stale token.
        logger.warning("Output file missing for token %s: %s", token, path)
        meta_file = _token_meta_path(token)
        if meta_file is not None:
            meta_file.unlink(missing_ok=True)
        return not_found

    logger.info(f"Serving download: {path} ({path.stat().st_size} bytes) as {name}")
    return FileResponse(
        path=str(path), filename=name, media_type="application/octet-stream"
    )


@app.get("/preview/{token}/{side}/{page}")
async def preview_page(token: str, side: str, page: int):
    """Serve a before/after preview image for a processed document page."""
    if side not in ("before", "after"):
        return JSONResponse({"error": "Invalid side, use 'before' or 'after'."}, status_code=400)

    meta = _load_token_meta(token)
    if meta is None:
        return JSONResponse({"error": "Preview expired or not found."}, status_code=404)

    preview_dir = meta.get("preview_dir")
    if not preview_dir:
        return JSONResponse({"error": "No previews available."}, status_code=404)

    if page < 0:
        return JSONResponse({"error": f"Page {page} not found."}, status_code=404)
    image_path = Path(preview_dir) / f"{side}_{page}.jpg"
    if not image_path.is_file():
        return JSONResponse({"error": f"Page {page} not found."}, status_code=404)

    return FileResponse(path=str(image_path), media_type="image/jpeg")


# ---------------------------------------------------------------------------
# 404 catch-all
# ---------------------------------------------------------------------------

@app.exception_handler(404)
async def not_found_handler(request: Request, exc: HTTPException):
    return HTMLResponse(NOT_FOUND_PAGE, status_code=404)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _combine_description(description: str, location: str) -> str:
    """Merge 'what it looks like' and 'where it is' into a single string."""
    parts = []
    if description.strip():
        parts.append(description.strip())
    if location.strip():
        parts.append(location.strip())
    return ", ".join(parts)


def _build_annotation(
    description: str,
    region_x: int,
    region_y: int,
    region_w: int,
    region_h: int,
) -> UserAnnotation | None:
    """Build a UserAnnotation from form fields, or None if empty."""
    if not description and region_x < 0:
        return None
    region = None
    if region_x >= 0 and region_w > 0:
        region = WatermarkRegion(
            x=region_x, y=region_y, width=region_w, height=region_h
        )
    return UserAnnotation(description=description, region=region)


def _extract_preview(content: bytes, suffix: str) -> Image.Image | None:
    """Extract the first page/slide from a document as a PIL Image for analysis."""
    try:
        if suffix == ".pptx":
            from pptx import Presentation

            prs = Presentation(io.BytesIO(content))
            if not prs.slides:
                return None
            # Find the first image in the first slide
            slide = prs.slides[0]
            for shape in slide.shapes:
                # Not hasattr(): a linked picture raises ValueError (issue #30).
                try:
                    return Image.open(io.BytesIO(shape.image.blob))
                except Exception:
                    continue
            return None

        elif suffix == ".pdf":
            import pymupdf as fitz

            doc = fitz.open(stream=content, filetype="pdf")
            if len(doc) == 0:
                doc.close()
                return None
            page = doc[0]
            # Render at 150 DPI for a quick preview
            zoom = 150 / 72.0
            pix = page.get_pixmap(matrix=fitz.Matrix(zoom, zoom))
            image = Image.frombytes("RGB", (pix.width, pix.height), pix.samples)
            doc.close()
            return image

    except Exception as e:
        logger.warning(f"Failed to extract preview from {suffix}: {e}")
    return None


def _friendly_error(exc: Exception) -> str:
    """Convert exceptions into user-friendly error messages."""
    if isinstance(exc, ReplicateRateLimitExhausted):
        return (
            "Our image-processing service is busy right now. "
            "Please wait about a minute and try again."
        )
    msg = str(exc).lower()
    if "api_key" in msg or "authentication" in msg or "401" in msg:
        return "API key is missing or invalid. Check your .env file."
    if "timeout" in msg or "timed out" in msg:
        return (
            "The AI service took too long to respond. Please try again."
        )
    if "throttled" in msg or ("rate" in msg and "limit" in msg):
        return (
            "Our image-processing service is busy right now. "
            "Please wait about a minute and try again."
        )
    if "connection" in msg:
        return (
            "Could not connect to the AI service. Check your internet "
            "connection and try again."
        )
    return f"Something went wrong: {exc}"
