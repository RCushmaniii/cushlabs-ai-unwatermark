"""Multi-pass watermark removal — detect and remove until clean.

After removing a watermark, re-scans the image for additional watermarks.
Handles cases like images with multiple overlapping watermarks (e.g., a
stock photo with both a tiled "Shutterstock" pattern and a corner logo).

Pass 1 uses the full detection stack (OCR → Florence-2 → SAM → AI → heuristic).
Pass 2+ uses OCR + Florence-2/SAM (cheap, deterministic) but skips Claude/GPT-4o
Vision to avoid expensive non-deterministic calls on re-scans.
Caps at MAX_PASSES to prevent infinite loops.
"""

from __future__ import annotations

import gc
import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING

from PIL import Image, ImageFilter

from unwatermark.config import Config
from unwatermark.core.detector import detect_watermark
from unwatermark.core.remover import remove_watermark
from unwatermark.models.analysis import WatermarkAnalysis
from unwatermark.models.annotation import UserAnnotation

if TYPE_CHECKING:
    from typing import Callable

# EasyOCR is optional — not available on lightweight deployments
try:
    from unwatermark.core.ocr_detector import detect_watermark_ocr

    _HAS_EASYOCR = True
except ImportError:
    _HAS_EASYOCR = False

logger = logging.getLogger(__name__)

MAX_PASSES = 3

# Cap image dimensions to limit memory usage on constrained deployments.
# A 2048px image is ~12MB uncompressed vs ~35MB at 4000px — 3x savings that
# compound across multi-pass detection (base64 encoding, API uploads, masks).
MAX_IMAGE_DIMENSION = 2048


def constrain_image_size(image: Image.Image, max_dim: int = MAX_IMAGE_DIMENSION) -> Image.Image:
    """Downscale an image so its longest side is at most max_dim pixels.

    Returns the original image unchanged if already within bounds.
    Uses LANCZOS resampling for high-quality downscaling.
    """
    w, h = image.size
    if w <= max_dim and h <= max_dim:
        return image
    scale = max_dim / max(w, h)
    new_w = int(w * scale)
    new_h = int(h * scale)
    logger.info(f"Downscaling image from {w}x{h} to {new_w}x{new_h} (memory optimization)")
    return image.resize((new_w, new_h), Image.LANCZOS)


@dataclass
class CleanResult:
    """Result of multi-pass cleaning."""

    image: Image.Image
    removed: int
    first_analysis: WatermarkAnalysis | None  # for use as baseline on other slides


def _emit(on_progress: Callable[[str, int], None] | None, msg: str, pct: int) -> None:
    """Safely emit a progress callback if one is provided."""
    if on_progress:
        on_progress(msg, pct)


def clean_image(
    image: Image.Image,
    config: Config,
    annotation: UserAnnotation | None = None,
    force_strategy: str | None = None,
    baseline: WatermarkAnalysis | None = None,
    on_progress: Callable[[str, int], None] | None = None,
) -> CleanResult:
    """Remove all detectable watermarks from an image using multiple passes.

    Args:
        image: Source PIL Image.
        config: Runtime configuration.
        annotation: Optional user hints about the watermark.
        force_strategy: Override the AI's strategy recommendation.
        baseline: Optional baseline analysis to use when detection fails
                  (e.g., from a previous slide in a presentation).
        on_progress: Optional callback(message, percent) for progress updates.

    Returns:
        CleanResult with cleaned image, count of removals, and first analysis.
    """
    current = constrain_image_size(image)
    removed = 0
    first_analysis: WatermarkAnalysis | None = None

    # Extract known_text hint for OCR from annotation
    known_text = None
    if annotation and annotation.has_description:
        known_text = annotation.description

    for pass_num in range(1, MAX_PASSES + 1):
        # Scale progress percentage based on pass number:
        # Pass 1: 10-40, Pass 2: 40-65, Pass 3: 65-80
        pass_base_pct = 10 + (pass_num - 1) * 25

        if pass_num == 1:
            # Full detection stack: OCR → AI → heuristic
            _emit(on_progress, "Scanning for text watermarks...", pass_base_pct)
            analysis = detect_watermark(current, config, annotation)

            # Determine which layer detected the watermark for progress reporting
            if analysis.watermark_found:
                desc = analysis.description or ""
                if desc.startswith("Text watermark:"):
                    _emit(on_progress, f"Found: '{desc}'", pass_base_pct + 5)
                elif desc.startswith("Florence-2:") or "florence" in desc.lower():
                    _emit(on_progress, f"Found: '{desc}'", pass_base_pct + 5)
                else:
                    # AI vision or heuristic result
                    _emit(on_progress, f"Found: '{desc}'", pass_base_pct + 10)
        else:
            # Subsequent passes. With EasyOCR: OCR, then the stack without
            # Vision AI. Without EasyOCR (the production image): the full stack
            # again, Vision AI included. Heuristic guesses are always rejected.
            _emit(on_progress, "Re-scanning for additional watermarks...", pass_base_pct)
            if _HAS_EASYOCR:
                ocr_result = detect_watermark_ocr(current, known_text=known_text)
                if ocr_result is not None:
                    analysis = ocr_result
                    _emit(
                        on_progress, f"Found: '{analysis.description}'", pass_base_pct + 5
                    )
                else:
                    logger.info(f"Pass {pass_num}: OCR found nothing on re-scan")
                    # On re-scan passes, only trust real detections (template,
                    # OCR). Do NOT fall through to the
                    # heuristic — it always "finds" something and causes
                    # unnecessary inpainting of clean areas.
                    if config.has_replicate_token:
                        analysis = detect_watermark(
                            current, config, annotation, skip_vision_ai=True
                        )
                        # Reject heuristic guesses on re-scans
                        desc = (analysis.description or "").lower()
                        if not analysis.watermark_found or "heuristic" in desc:
                            logger.info(f"Pass {pass_num}: no more watermarks found — done")
                            break
                        _emit(
                            on_progress, f"Found: '{analysis.description}'", pass_base_pct + 5
                        )
                    else:
                        logger.info(f"Pass {pass_num}: no Replicate token for a re-scan — done")
                        break
            else:
                # Lightweight deploy without EasyOCR: re-scan with full stack
                # but reject heuristic guesses to prevent blind inpainting.
                analysis = detect_watermark(current, config, annotation)
                desc = (analysis.description or "").lower()
                if not analysis.watermark_found or "heuristic" in desc:
                    logger.info(f"Pass {pass_num}: no more watermarks found — done")
                    break
                _emit(
                    on_progress, f"Found: '{analysis.description}'", pass_base_pct + 5
                )

        if not analysis.watermark_found:
            # Baseline is only useful for SAME watermark in SAME position across
            # slides (e.g., NotebookLM watermark at bottom-right on every slide).
            # Only apply if the baseline covers a small region (<10% of image) —
            # large baselines (diagonal overlays, tiled patterns) are too
            # slide-specific to reuse.
            if pass_num == 1 and baseline is not None:
                br = baseline.region
                img_area = current.width * current.height
                baseline_coverage = (br.width * br.height) / img_area if img_area > 0 else 1.0
                if baseline_coverage < 0.10:
                    logger.info(
                        f"Pass {pass_num}: no watermark found, using baseline "
                        f"(coverage={baseline_coverage:.1%})"
                    )
                    analysis = baseline
                    _emit(
                        on_progress,
                        f"Using baseline: '{analysis.description}'",
                        pass_base_pct + 5,
                    )
                else:
                    logger.info(
                        f"Pass {pass_num}: no watermark found, baseline too large "
                        f"to reuse (coverage={baseline_coverage:.1%})"
                    )
                    break
            else:
                logger.info(f"Pass {pass_num}: no more watermarks found — done")
                break

        # Save the first detection for use as baseline on other slides
        if first_analysis is None:
            first_analysis = analysis

        r = analysis.region
        logger.info(
            f"Pass {pass_num}: removing '{analysis.description}' "
            f"at ({r.x},{r.y},{r.width}x{r.height})"
        )

        # Determine technique name for progress message
        technique_name = "inpainting"  # LaMa is the default/preferred technique
        removal_pct = pass_base_pct + 10
        _emit(on_progress, f"Removing watermark with {technique_name}...", removal_pct)

        old_current = current
        result = remove_watermark(current, analysis, config, force_strategy)

        if result is None:
            # Removal was skipped (region too large for safe inpainting).
            # Don't re-scan — Vision AI will just find the same thing again.
            logger.info(
                f"Pass {pass_num}: removal skipped (region too large), "
                f"stopping multi-pass for this watermark"
            )
            break

        current = result
        # Explicitly free the pre-removal image so gc.collect() can reclaim it
        if old_current is not current:
            del old_current
        removed += 1

        # Free memory between passes — LaMa and OCR are memory-hungry
        gc.collect()

        # Stop after a confirmed template match. Template detection targets
        # known fixed watermarks (currently NotebookLM) which always appear
        # exactly once per slide — additional passes only produce false
        # positives on body text (OCR) or content regions (Vision AI) that
        # get inpainted and damage the slide. Generic watermarks detected
        # via OCR/Vision still benefit from multi-pass re-scanning, so this
        # short-circuit is scoped to template matches only.
        if pass_num == 1 and "template match" in (analysis.description or "").lower():
            logger.info(
                f"Pass {pass_num}: template-match removal is complete; "
                f"skipping re-scans to avoid false-positive damage"
            )
            break

    # Targeted NotebookLM check: if the main loop found a different (larger)
    # watermark and never specifically found NotebookLM, do one targeted pass.
    # Skip if NotebookLM was already found and removed in the main loop.
    already_found_nbm = first_analysis is not None and "notebooklm" in (
        first_analysis.description or ""
    ).lower()

    if _HAS_EASYOCR:
        nbm_check = detect_watermark_ocr(current, known_text="NotebookLM")
    else:
        # Without OCR, use a fixed bottom-right region for NotebookLM.
        # NotebookLM watermarks are ALWAYS in the same position: a small
        # icon + "NotebookLM" text in the bottom-right corner. OCR found
        # it at (93.5%, 97.3%) with size ~82x14px on 1376x768 slides.
        # Using a percentage-based region avoids Claude Vision's imprecise
        # bounding boxes that include nearby content text.
        from unwatermark.models.analysis import (
            BackgroundType,
            RemovalStrategy,
            WatermarkRegion,
        )
        w, h = current.width, current.height
        nbm_region = WatermarkRegion(
            x=int(w * 0.85),       # start at 85% from left
            y=int(h * 0.955),      # start at 95.5% from top — bottom strip only
            width=int(w * 0.15),   # 15% width (to right edge)
            height=int(h * 0.045), # 4.5% height (to bottom edge)
        )
        nbm_check = WatermarkAnalysis(
            watermark_found=True,
            region=nbm_region,
            description="NotebookLM watermark (fixed bottom-right region)",
            background_type=BackgroundType.MIXED,
            strategy=RemovalStrategy.INPAINT,
            confidence=0.8,
        )

    if not already_found_nbm and nbm_check is not None and nbm_check.watermark_found:
        r = nbm_check.region
        logger.warning(
            f"Targeted NotebookLM pass: removing at "
            f"({r.x},{r.y},{r.width}x{r.height})"
        )
        _emit(on_progress, "Removing NotebookLM watermark...", 90)
        result = remove_watermark(current, nbm_check, config, force_strategy)
        if result is not None:
            current = result
            removed += 1
            if first_analysis is None:
                first_analysis = nbm_check
            gc.collect()

    if removed > 1:
        logger.info(f"Multi-pass complete: removed {removed} watermarks")

    # Final polish: apply a light Gaussian blur to the watermark region to
    # smudge out any faint remnants that inpainting didn't fully eliminate.
    # Skip when the detection came from a pixel-perfect mask (template match
    # or SAM refinement) — LaMa already inpainted only the exact glyph pixels,
    # so blurring a padded rectangle around the region only introduces a
    # visible soft-rectangle artifact that's worse than the residue it tries
    # to hide.
    if (
        removed > 0
        and first_analysis is not None
        and first_analysis.mask is None
    ):
        r = first_analysis.region
        # Expand the blur region slightly (10% padding) to catch edge artifacts
        pad_x = int(r.width * 0.10)
        pad_y = int(r.height * 0.10)
        x1 = max(0, r.x - pad_x)
        y1 = max(0, r.y - pad_y)
        x2 = min(current.width, r.x + r.width + pad_x)
        y2 = min(current.height, r.y + r.height + pad_y)

        # Guard against regions that landed fully outside the image bounds —
        # produces an inverted crop box (x2<x1 or y2<y1) which PIL rejects.
        if x2 > x1 and y2 > y1:
            region_crop = current.crop((x1, y1, x2, y2))
            blurred = region_crop.filter(ImageFilter.GaussianBlur(radius=2))
            current.paste(blurred, (x1, y1))
            logger.info(
                f"Applied blur polish to region ({x1},{y1})-({x2},{y2})"
            )
        else:
            logger.warning(
                f"Skipping blur polish: region ({r.x},{r.y},{r.width}x{r.height}) "
                f"outside image bounds ({current.width}x{current.height})"
            )

    _emit(on_progress, "Watermark removal complete", 95)

    return CleanResult(image=current, removed=removed, first_analysis=first_analysis)
