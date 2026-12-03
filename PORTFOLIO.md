---
# =============================================================================
# PORTFOLIO.MD — Unwatermark
# =============================================================================
portfolio_enabled: true
portfolio_priority: 9
portfolio_featured: false
portfolio_last_reviewed: "2026-09-13"

title: "Unwatermark"
tagline: "Remove baked-in watermarks from images, PDFs, and presentations with a layered AI detection pipeline and neural inpainting"
slug: "unwatermark"

category: "AI Automation"
target_audience: "Content creators, educators, and professionals who need clean exports from watermarked sources like NotebookLM, stock previews, and draft documents"
tags:
  - "python"
  - "ai-detection"
  - "neural-inpainting"
  - "watermark-removal"
  - "easyocr"
  - "claude-vision"
  - "fastapi"
  - "image-processing"
  - "pdf"
  - "pptx"

thumbnail: "/images/portfolio/unwatermark-thumb.webp"
hero_images:
  - src: "/images/portfolio/unwatermark-01.webp"
    alt_en: "Unwatermark intro screen presenting the AI tool for removing baked-in watermarks from images, PDFs, and presentations"
    alt_es: "Pantalla de introducción de Unwatermark que presenta la herramienta de IA para eliminar marcas de agua incrustadas en imágenes, PDF y presentaciones"
  - src: "/images/portfolio/unwatermark-02.webp"
    alt_en: "Drag-and-drop web interface where a watermarked file is uploaded for processing"
    alt_es: "Interfaz web de arrastrar y soltar donde se sube un archivo con marca de agua para procesarlo"
  - src: "/images/portfolio/unwatermark-03.webp"
    alt_en: "AI detection pipeline identifying the watermark and generating a pixel-perfect mask over the affected area"
    alt_es: "Flujo de detección con IA que identifica la marca de agua y genera una máscara de precisión sobre el área afectada"
  - src: "/images/portfolio/unwatermark-04.webp"
    alt_en: "Real-time streaming progress as each detect-and-remove pass completes"
    alt_es: "Progreso en tiempo real conforme se completa cada pasada de detección y eliminación"
  - src: "/images/portfolio/unwatermark-05.webp"
    alt_en: "Before-and-after comparison showing the watermark removed by neural inpainting with surrounding content preserved"
    alt_es: "Comparación de antes y después que muestra la marca de agua eliminada mediante inpainting neuronal con el contenido circundante intacto"
  - src: "/images/portfolio/unwatermark-06.webp"
    alt_en: "Clean exported result ready to download, free of watermarks"
    alt_es: "Resultado exportado limpio y listo para descargar, sin marcas de agua"
demo_video_url: "/images/portfolio/Unwatermark__The_Limits_of_AI.mp4"
demo_video_poster: "/images/portfolio/Unwatermark-The-Limits-of-AI-poster.webp"

live_url: "https://unwatermark.cushlabs.ai"
demo_url: ""
case_study_url: ""

problem_solved: |
  Exported slide decks and documents embed watermarks directly into raster images — there's no
  layer to delete. NotebookLM, stock photo sites, and draft PDFs all produce files where the
  watermark pixels replace original content. Manual Photoshop cleanup doesn't scale across
  dozens of slides. Unwatermark automates detection and removal using AI vision models and
  neural inpainting to produce clean, professional files in seconds.

solution: |
  A layered AI detection pipeline tries the cheapest method first and escalates only when needed:
  template matching catches known watermarks such as NotebookLM's for free, EasyOCR catches text
  watermarks on local installs, and Claude Vision handles everything else, with SAM turning each
  vision detection into a pixel-perfect mask. LaMa neural
  inpainting then reconstructs the content beneath the watermark instead of cloning or blurring,
  while up to three detect-remove passes catch any residual marks. Format-specific handlers
  process images, PDFs, and PPTX files through the same core pipeline.

key_outcomes:
  - "Layered detection pipeline: template matching → EasyOCR → Claude Vision + SAM masking → heuristic"
  - "LaMa neural inpainting produces artifact-free results that preserve surrounding content"
  - "Multi-pass removal catches residual watermarks across up to 3 detect-remove cycles"
  - "SAM pixel-perfect masking limits removal to actual watermark pixels, protecting nearby content"
  - "Processes 14-slide PPTX exports in under 60 seconds via Replicate API"
  - "Supports images, PDFs, and PPTX with format-specific handlers"
  - "Drag-and-drop web UI with real-time NDJSON streaming progress"

metrics:
  - "Clean PPTX, PDF, and image exports in under a minute"
  - "Neural inpainting output visually indistinguishable from unwatermarked originals"
  - "Orchestrates Claude Vision, SAM and LaMa with cost-aware fallback routing"
  - "Zero image-editing skill required — simple drag-and-drop web interface"

tech_stack:
  - "Python 3.10+"
  - "EasyOCR"
  - "Anthropic SDK (Claude Vision)"
  - "LaMa Inpainting (Replicate)"
  - "SAM (Replicate)"
  - "FastAPI + Uvicorn"
  - "Pillow + NumPy"
  - "PyMuPDF (fitz)"
  - "python-pptx"
  - "Click"
  - "Docker"
  - "Caddy"

complexity: "Production"

# === REPO HEALTH STATUS ===
# Last audited: 2026-04-05
# Standards defined in: operating-system/delivery/repo-health-baseline.md
health_status:
  sentry: "Y"
  testing: "Y"
  ci_cd: "Y"
  health_endpoint: "-"
  security_headers: "-"
  rate_limiting: "-"
  env_validation: "-"
  analytics: "DEFERRED"
  structured_logging: "-"
  dependabot: "Y"
  secret_scanning: "Y"
  db_backup: "-"
---

## Overview

Unwatermark is an AI-powered tool that detects and removes baked-in watermarks from images, PDF documents, and PowerPoint presentations. It was built to solve a specific, recurring problem: exported slide decks from tools like NotebookLM embed watermarks directly into slide images, making them impossible to remove through normal editing.

Rather than relying on a single detection method, Unwatermark uses a layered pipeline — template matching for known watermarks such as NotebookLM's, EasyOCR for text-based watermarks, and Claude Vision for everything else, with SAM producing pixel-perfect masks from each vision detection. Removal is handled by LaMa neural inpainting, which reconstructs the area beneath the watermark rather than cloning or blurring over it.

The tool runs as a production web application at [unwatermark.cushlabs.ai](https://unwatermark.cushlabs.ai) and is also available as a CLI for batch processing.

## The Challenge

- **Baked-in watermarks** — the watermark pixels replace the original content, so there's no layer to delete and no metadata to strip
- **Detection diversity** — watermarks range from small text labels (NotebookLM, DRAFT) to semi-transparent logos (Shutterstock, Getty) to rotated diagonal overlays, each requiring different detection approaches
- **Content preservation** — aggressive removal destroys the surrounding content; conservative removal leaves visible remnants
- **Scale** — manually cleaning 14+ slides in Photoshop is tedious and error-prone, especially when each slide needs the same treatment
- **Format diversity** — watermarks appear in PNGs, PDFs, and PPTX files, each requiring different extraction and reassembly logic

## The Solution

**Layered AI detection pipeline:**
Detection starts with template matching, which recognizes known watermarks such as NotebookLM's for free and produces an exact mask. EasyOCR (free, deterministic, local) catches text-based watermarks on local installs. Everything else goes to Claude Vision, and its detections are refined through SAM to produce pixel-perfect binary masks. A heuristic fallback covers the remaining edge cases.

**Neural inpainting with LaMa:**
Instead of cloning or blurring, LaMa (Large Mask Inpainting) reconstructs the area beneath the watermark by predicting what the original content looked like. Combined with SAM's pixel-precise masks, this limits removal to actual watermark pixels — surrounding content stays untouched.

**Multi-pass removal:**
Each image goes through up to 3 detect-remove cycles to catch residual watermarks that the first pass exposed. Re-scans ignore the position-based heuristic, so a later pass only removes something a detector actually found.

**Format-specific handlers:**
Images are processed directly. PPTX files have their image blobs replaced in-place inside the PowerPoint package. PDFs are rendered to high-resolution images, cleaned, and reassembled. Each handler shares the same multi-pass core pipeline.

## Technical Highlights

- **Layered detection architecture** — template matching → OCR → Claude Vision → heuristic, with each tier adding cost only when cheaper methods fail
- **SAM pixel-perfect masking** — binary masks isolate exactly the watermark pixels, preventing collateral damage to adjacent content
- **LaMa neural inpainting** — state-of-the-art inpainting model that reconstructs texture and content rather than cloning or blurring
- **Multi-pass pipeline** — up to 3 detect-remove cycles to catch watermarks that are only visible after the first pass
- **PPTX baseline reuse** — first successful detection on any slide is cached and applied to subsequent slides with the same watermark position
- **Provider-agnostic ML inference** — LaMa and SAM run via Replicate API in production; LaMa can swap to local or Modal backends via config
- **NDJSON streaming progress** — real-time progress updates to the web UI as each detection/removal pass completes
- **Stateless Docker deployment** — runs on a Hetzner VPS behind Caddy with HTTPS, no database required

## Results

**For the End User:**

- Clean PPTX, PDF, and image exports from NotebookLM and other watermarked sources in under a minute
- Professional-quality output — neural inpainting produces results that are visually indistinguishable from unwatermarked originals
- Simple drag-and-drop web interface with real-time progress — zero image editing knowledge required

**Technical Demonstration:**

- Production AI pipeline orchestrating Claude Vision, SAM and LaMa, plus EasyOCR on local installs, with cost-aware fallback routing
- Practical exploration of AI precision limits — pixel-perfect removal is achievable for corner watermarks but breaks down for large overlays
- Clean architecture with pluggable detection tiers, technique strategies, and format-specific handlers
- Full deployment pipeline: Docker → Hetzner VPS → Caddy reverse proxy → HTTPS
