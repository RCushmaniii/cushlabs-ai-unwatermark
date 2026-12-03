"""Regression tests for GitHub issue #33 (scanner campaign, 2026-12-02) and #30.

Each test replays an input class the scanner actually sent. Every case must be
a clean 4xx, never a 500, and must never touch a path outside the download dir.
"""

from __future__ import annotations

import io
import json
import os
import struct
import zipfile
import zlib

import pytest

os.environ.setdefault("ANTHROPIC_API_KEY", "test-key-for-ci")

import pymupdf as fitz  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from PIL import Image  # noqa: E402

from unwatermark import web  # noqa: E402
from unwatermark.core.upload_validation import (  # noqa: E402
    MAX_DOCUMENT_PAGES,
    validate_upload,
)
from unwatermark.errors import UserInputError  # noqa: E402

client = TestClient(web.app, raise_server_exceptions=False)


@pytest.fixture(autouse=True)
def _no_rate_limit():
    """These tests fire dozens of uploads; the 10/minute limiter is not under test."""
    web.limiter.enabled = False
    yield
    web.limiter.enabled = True


# ---------------------------------------------------------------------------
# Builders for the hostile files the scanner sent
# ---------------------------------------------------------------------------


def _png_bytes(w: int = 64, h: int = 48) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (w, h), (200, 200, 200)).save(buf, format="PNG")
    return buf.getvalue()


def _png_header_only(w: int, h: int) -> bytes:
    """A PNG whose IHDR claims w x h, with a token IDAT. Tiny on disk."""

    def chunk(kind: bytes, data: bytes) -> bytes:
        return (
            struct.pack(">I", len(data)) + kind + data
            + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)
        )

    ihdr = struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr)
        + chunk(b"IDAT", zlib.compress(b"\x00" * 16)) + chunk(b"IEND", b"")
    )


def _pdf_bytes(pages: int = 1, width: float = 612, height: float = 792) -> bytes:
    doc = fitz.open()
    for _ in range(pages):
        doc.new_page(width=width, height=height)
    data = doc.tobytes()
    doc.close()
    return data


def _upload(path: str, name: str, data: bytes, **form):
    return client.post(path, files={"file": (name, data)}, data=form)


# ---------------------------------------------------------------------------
# GET /download/{token} and /preview/{token}/...
# ---------------------------------------------------------------------------


class TestDownloadToken:
    @pytest.mark.parametrize("token", [
        "..%2f..%2f..%2fetc%2fpasswd",
        "..%2f..%2fetc%2fpasswd",
        "abc%00def",
        "e753ef72.env", "e753ef72.svg", "00000000.txt", "e753ef72.json",
        "00000000", "x", "abc", "healthz", "zzzz9999", "not-a-token", "e753ef7",
        "A" * 32,  # right length, wrong alphabet
        "0" * 31 + "g",
    ])
    def test_malformed_tokens_are_404(self, token):
        resp = client.get(f"/download/{token}")
        assert resp.status_code == 404
        assert "root:" not in resp.text

    @pytest.mark.parametrize("token", ["..", "x" * 8, "0" * 33, "0" * 31 + "\x00"])
    def test_meta_path_rejects_non_tokens(self, token):
        assert web._token_meta_path(token) is None

    def test_well_formed_unknown_token_is_404(self):
        assert client.get(f"/download/{'0' * 32}").status_code == 404

    def test_issued_token_shape_matches_validator(self):
        assert web._token_meta_path(web._new_token()) is not None

    def test_valid_token_serves_file(self, tmp_path):
        out = tmp_path / "out.png"
        out.write_bytes(_png_bytes())
        tok = web._new_token()
        meta = web._DOWNLOAD_DIR / f"{tok}.json"
        meta.write_text(json.dumps({"path": str(out), "name": "clean_x.png"}))
        try:
            resp = client.get(f"/download/{tok}")
            assert resp.status_code == 200
            assert resp.content == out.read_bytes()
        finally:
            meta.unlink(missing_ok=True)

    def test_corrupt_metadata_is_404_not_500(self):
        tok = web._new_token()
        meta = web._DOWNLOAD_DIR / f"{tok}.json"
        meta.write_text("{not json")
        try:
            assert client.get(f"/download/{tok}").status_code == 404
        finally:
            meta.unlink(missing_ok=True)

    @pytest.mark.parametrize("token", ["..%2f..%2fetc", "abc", "0" * 8])
    def test_preview_rejects_malformed_tokens(self, token):
        assert client.get(f"/preview/{token}/before/0").status_code == 404


# ---------------------------------------------------------------------------
# POST /process and /analyze
# ---------------------------------------------------------------------------


class TestUploadValidation:
    def test_unknown_strategy_is_422(self):
        resp = _upload("/process", "a.png", _png_bytes(), strategy="__bogus__")
        assert resp.status_code == 422
        assert "Unknown strategy" in resp.json()["error"]

    @pytest.mark.parametrize("name,data,needle", [
        ("bomb.png", _png_header_only(40_000, 40_000), "too large"),  # the 1.6 GP scan
        ("trunc.png", _png_bytes()[:60], "could not be read"),
        ("empty.png", b"", "could not be read"),
        ("fake.png", b"not an image at all", "could not be read"),
        ("gif.png", b"GIF89a\x01\x00\x01\x00\x00\x00\x00;", None),
        ("empty.pdf", b"", "could not be read"),
        ("trunc.pdf", b"%PDF-1.4\n1 0 obj", None),
        ("huge-page.pdf", _pdf_bytes(1, 14_400, 14_400), "too large"),
        ("many.pdf", _pdf_bytes(MAX_DOCUMENT_PAGES + 1), "pages"),
        ("broken.pptx", b"PK\x03\x04garbage", "PowerPoint"),
        ("notzip.pptx", b"hello", "PowerPoint"),
    ])
    @pytest.mark.parametrize("endpoint", ["/process", "/analyze"])
    def test_hostile_uploads_are_400(self, endpoint, name, data, needle):
        resp = _upload(endpoint, name, data)
        assert resp.status_code == 400, resp.text
        if needle:
            assert needle in resp.json()["error"]

    def test_zip_without_content_types_is_rejected(self):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("hello.txt", "hi")
        with pytest.raises(UserInputError, match="PowerPoint"):
            validate_upload(buf.getvalue(), ".pptx")

    def test_zip_bomb_pptx_is_rejected(self):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("[Content_Types].xml", "<Types/>")
            zf.writestr("ppt/bomb.bin", b"\x00" * (310 * 1024 * 1024))
        with pytest.raises(UserInputError, match="unpacks"):
            validate_upload(buf.getvalue(), ".pptx")

    def test_unsupported_suffix_is_400(self):
        assert _upload("/process", "a.exe", b"MZ").status_code == 400

    def test_good_files_pass_validation(self, tmp_path):
        validate_upload(_png_bytes(), ".png")
        validate_upload(_pdf_bytes(2), ".pdf")
        p = tmp_path / "ok.png"
        p.write_bytes(_png_bytes())
        validate_upload(p, ".png")


# ---------------------------------------------------------------------------
# Issue #30: a linked (not embedded) picture must be skipped, not raise
# ---------------------------------------------------------------------------


def test_pptx_linked_picture_is_skipped(monkeypatch):
    """hasattr(shape, 'image') propagated python-pptx's ValueError."""
    from pptx import Presentation
    from pptx.shapes.picture import Picture
    from pptx.util import Inches

    prs = Presentation()
    slide = prs.slides.add_slide(prs.slide_layouts[6])
    slide.shapes.add_picture(io.BytesIO(_png_bytes()), Inches(1), Inches(1))
    buf = io.BytesIO()
    prs.save(buf)
    data = buf.getvalue()

    def _linked(self):
        raise ValueError("no embedded image")

    monkeypatch.setattr(Picture, "image", property(_linked))
    validate_upload(data, ".pptx")  # must not raise
    assert web._extract_preview(data, ".pptx") is None
