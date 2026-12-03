# Unwatermark — agent instructions

## Project Overview

AI-powered watermark removal tool for images, PDFs, and PPTX files. Layered detection pipeline: EasyOCR (deterministic, local) → Claude Vision AI (fallback for logos) → heuristic. Removal via LaMa neural inpainting with multi-pass support. FastAPI web UI with NDJSON streaming progress.

## Tech Stack

- Python 3.10+
- EasyOCR — primary watermark detection (deterministic, local, free)
- Anthropic SDK — Claude vision analysis (fallback for non-text watermarks)
- simple-lama-inpainting — neural inpainting for watermark removal
- Pillow + NumPy — image processing
- python-pptx — PowerPoint file manipulation
- PyMuPDF (fitz) — PDF rendering and assembly
- FastAPI + Uvicorn — web interface
- Click — CLI framework
- Optional: replicate SDK, openai SDK

## Project Structure

```
src/unwatermark/
├── __init__.py
├── cli.py                  # Click CLI (--annotate, --strategy, --no-ai, --model)
├── web.py                  # FastAPI web UI (NDJSON streaming, file-based download tokens)
├── config.py               # API keys, provider/backend selection from .env
├── core/
│   ├── analyzer.py         # Vision LLM integration (Claude/OpenAI)
│   ├── template_detector.py # Template match for known watermarks (NotebookLM) — layer 0
│   ├── ocr_detector.py     # EasyOCR-based detection (local installs only)
│   ├── detector.py         # Layered routing: template → OCR → Vision AI + SAM → heuristic
│   ├── sam_detector.py     # SAM mask refinement via Replicate
│   ├── florence_detector.py # DISABLED — Florence-2 detection, kept but not called
│   ├── multipass.py        # Multi-pass detect-remove loop (up to 3 passes)
│   ├── remover.py          # Strategy router → technique dispatch
│   ├── strategies.py       # Strategy selection (always prefers LaMa)
│   ├── upload_validation.py # Type/pixel/page/zip checks BEFORE any library opens an upload (issue #33)
│   └── techniques/
│       ├── base.py         # Abstract RemovalTechnique interface
│       ├── registry.py     # Strategy → technique mapping
│       ├── solid_fill.py   # Solid color and gradient fill
│       ├── clone_stamp.py  # Mirror/clone from adjacent area
│       └── lama_inpaint.py # LaMa inpainting (local/replicate/modal backends)
├── handlers/
│   ├── image.py            # Standalone image processing (multi-pass)
│   ├── pdf.py              # PDF page render → clean → reassemble (multi-pass)
│   └── pptx.py             # PPTX image blob replacement (multi-pass + baseline)
├── models/
│   ├── analysis.py         # WatermarkAnalysis, WatermarkRegion, enums
│   └── annotation.py       # UserAnnotation dataclass
└── pages/
    └── app.py              # Inline HTML/JS for the web UI
```

## Detection Architecture (what actually runs — verified against `core/detector.py` 2026-12-02)

```
Image → Template match (known watermarks, currently NotebookLM — free, deterministic)
           ↓ matched? → pixel mask from the template's own glyphs → use it
           ↓ no match?
        OCR (EasyOCR) — LOCAL INSTALLS ONLY; the production image omits it
           ↓ found text watermark? → use it
           ↓ nothing found?
        Claude Vision (claude-sonnet-4-6 by default)
           ↓ unsure (<0.85) and OPENAI_API_KEY set? → GPT-4o second opinion
           ↓ found? → clamp bbox for known watermarks → SAM refinement → use it
           ↓ nothing found?
        Heuristic fallback (bottom-right guess)
```

**Production** has no EasyOCR and no `OPENAI_API_KEY` (checked 2026-12-02), so
it runs template match → Claude Vision → SAM → heuristic.

Florence-2 and standalone Grounded SAM detection are **disabled** (NOTE in
`detect_watermark`). `florence_detector.py` and `detect_watermark_sam` remain in
the tree but nothing calls them.

### SAM pixel-perfect masking

Vision AI detections are refined with SAM (Replicate) into a binary mask
(white=watermark, black=keep) that feeds LaMa, so removal is limited to the
watermark's own pixels. Falls back to a rectangular mask if SAM fails. After one
SAM failure the `_sam_disabled` breaker skips SAM for the rest of that upload;
`web.py` resets it at the start of every upload.

### Multi-pass removal

Each image gets up to 3 detect-remove cycles; stops when nothing more is found.
A template-match removal ends after pass 1. Re-scans always reject heuristic
guesses. With EasyOCR, pass 2+ runs OCR and then the stack without Vision AI.
**Without EasyOCR (production), pass 2+ re-runs the full stack, Claude Vision
included** — each extra pass is another paid Vision call. A targeted NotebookLM
check runs at the end if the main loop removed something else.

### PPTX baseline reuse

First successful detection on any slide is saved as baseline. If detection fails on a later slide, the baseline is reused (common case: same watermark, same position on every slide).

## Development Commands

```powershell
# Activate venv
.venv\Scripts\Activate.ps1

# Install with all extras
pip install -e ".[all,dev]"

# Run web server
uvicorn unwatermark.web:app --reload

# Restart dev server (kills stale processes)
bash scripts/restart_dev.sh

# Run CLI
unwatermark image.png
unwatermark presentation.pptx --annotate "NotebookLM watermark bottom-right"

# Lint (CI blocks on this)
ruff check .

# Tests
pytest
```

## Key Patterns & Conventions

- Layered detection: template match → OCR (local only) → Vision AI + SAM → heuristic
- Every upload passes `core/upload_validation.py` before any decoder touches it; a
  rejection raises `UserInputError` → 400, logged at WARNING, never sent to Sentry
- Multi-pass cleaning via `clean_image()` in `core/multipass.py`
- Technique plugin pattern: all techniques implement `RemovalTechnique.remove(image, region, analysis)`
- Handlers share signature: `process_X(input_path, output_path, config, annotation, force_strategy, on_progress)`
- Strategy selection always prefers LaMa inpainting when available
- Inpaint backend is provider-agnostic: local/replicate/modal swap via config
- PPTX blob replacement: must use `slide.part.related_part(rId)` not `shape.image._blob`
- Download tokens persisted to disk (survives server reloads during long processing)
- Config loads from .env via python-dotenv
- EasyOCR reader is lazy-loaded singleton (heavy init, ~2s first call)

## Environment Variables

See `.env.example`. Required: `ANTHROPIC_API_KEY`. Optional: `OPENAI_API_KEY`, `REPLICATE_API_TOKEN`, backend overrides.

## Known Issues & Limitations

- OCR can't detect rotated/diagonal watermarks or pure image/logo watermarks (Claude Vision handles these)
- SAM pixel masks dramatically reduce content damage, but overlapping watermarks still have some artifacts
- PDF round-trip rasterizes vector content
- LaMa + EasyOCR + PyTorch use significant memory (~2-3GB) on local installs
- The production image (`.[deploy]` extras) has no PyTorch; all ML runs on Replicate
- First OCR call takes ~2s for model initialization (local only)
- Replicate models have cold-start latency (10-30s on first call of session)

## OCR Pattern Matching

`ocr_detector.py` scores detected text against known watermark patterns (NotebookLM, Shutterstock, Getty, DRAFT, etc.). Key rules:

- All generic patterns use word boundaries (`\b`) to avoid matching inside words
- Max 5-word filter prevents content sentences from matching
- Pattern match scores +5.0 (dominant signal), non-pattern text needs score ≥ 4.5
- Bounding box expands 50% leftward to capture icons/logos beside text

## Scope & Expectations

Optimized for **corner watermarks** (NotebookLM, copyright text, small logos).
Not designed for: stock photo tiled patterns, large diagonal overlays, or
watermarks that cover >25% of the image. The UI should set these expectations.

## Production Deployment — Hetzner VPS

- **Hosted on:** Hetzner VPS (cushlabs-prod-01) via Docker
- **Host:** `178.156.192.117`
- **SSH:** `ssh deploy@178.156.192.117`
- **URL:** https://unwatermark.cushlabs.ai
- **VPS path:** none — the box holds no checkout of this repo (removed 2026-10-26); it runs the GHCR image only
- **Orchestration:** `~/apps/cushlabs-prod-server/docker-compose.yml`
- **Domain:** `unwatermark.cushlabs.ai` (HTTPS via Caddy/Let's Encrypt)
- **Internal port:** 8000 (behind Caddy reverse proxy, bound to `127.0.0.1`)
- **Database:** None (stateless)
- **Health check:** `GET /healthz`
- **ML inference:** Replicate API (pay per prediction, no local model hosting)

### Deploy

The box never builds. Merging to `main` runs `build-image.yml`, which pushes `ghcr.io/rcushmaniii/cushlabs-ai-unwatermark:latest`; wait for that run to finish, then:

```bash
ssh deploy@178.156.192.117 'cd ~/apps/cushlabs-prod-server && bash scripts/deploy-service.sh unwatermark'
```

`deploy-service.sh` records the running image, pulls, recreates, waits up to 90 s for healthy and rolls back on failure. Never pass `--build`. Config-only changes (env vars in `~/apps/cushlabs-prod-server/.env.unwatermark`) just need `docker compose up -d unwatermark` in that directory.

### Logs

```bash
ssh deploy@178.156.192.117 'docker logs -f unwatermark'
```

### Vitals

Add to HTML pages:

```html
<script
  src="https://vitals.cushlabs.ai/tracker.js"
  data-site="unwatermark"
  defer
></script>
```

### Rate limiting

Two layers, both keyed on the real client IP:

| Endpoint | Caddy edge (primary) | App, slowapi (second layer) |
| --- | --- | --- |
| `POST /process` | 10/minute | 10/minute **and 60/hour** |
| `POST /analyze` | 20/minute | 20/minute **and 120/hour** |

Caddy runs on the host and proxies to `localhost:8000`, so the app always sees
the Docker gateway (`172.18.0.1`) as the peer. `_client_ip()` in `web.py` reads
the right-most `X-Forwarded-For` entry, and only when the peer is a
loopback/private address. Caddy has no `trusted_proxies`, so it overwrites any
client-sent `X-Forwarded-For` with the real address. Before 2026-12-02 the app
keyed on the peer, which made its limits one bucket shared by every user. The
per-hour caps exist only in the app; Caddy has per-minute caps only. App
counters are in-memory (one container, one worker) and reset on deploy.
App limits live in `PROCESS_RATE_LIMIT` / `ANALYZE_RATE_LIMIT` in `web.py`.

Architecture, install, Caddyfile syntax, and ops are documented in the prod-server repo: see [`docs/caddy-rate-limiting.md`](https://github.com/RCushmaniii/cushlabs-prod-server/blob/main/docs/caddy-rate-limiting.md). To change the limits, edit the `Caddyfile` in `cushlabs-prod-server`, PR it, then run `bash scripts/sync-caddy.sh` on the VPS.

### Post-deploy health check

`scripts/post-deploy-healthcheck.sh` hits every public vhost on the VPS, asserts 2xx, then runs a synthetic 11x POST to `/process` to confirm the 11th gets a 429. Run after any deploy or Caddy change:

```bash
bash scripts/post-deploy-healthcheck.sh
```

Expected output ends with `ALL CHECKS PASSED`.
