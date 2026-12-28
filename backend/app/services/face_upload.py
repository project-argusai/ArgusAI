"""Validation and decoding of face photos uploaded for an entity gallery.

Uploads are untrusted input: the size is bounded before anything is decoded,
the format is decided from the decoded image (not the Content-Type header or
file name), and the pixel count is checked from the header before the pixels
are allocated, so a small "decompression bomb" cannot exhaust memory.

EXIF orientation is applied so a phone photo taken sideways is analysed the
way it is displayed. The result is a BGR array, the input the live face
recognizer (YuNet + SFace/ArcFace) expects.
"""
from __future__ import annotations

import io
import warnings
from typing import Optional

import numpy as np

MAX_FACE_UPLOAD_BYTES = 10 * 1024 * 1024
# 40 MP covers phone photos (including 48 MP-class sensors at typical sizes)
# while keeping the decoded BGR array under ~120 MB.
MAX_FACE_UPLOAD_PIXELS = 40_000_000
ALLOWED_FORMATS = frozenset({"JPEG", "PNG", "WEBP"})


class FaceUploadError(ValueError):
    """Rejected upload. ``status_code`` is the HTTP status to return."""

    def __init__(self, message: str, status_code: int = 400):
        super().__init__(message)
        self.status_code = status_code


def _sniff_format(data: bytes) -> Optional[str]:
    if data.startswith(b"\xff\xd8\xff"):
        return "JPEG"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "PNG"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "WEBP"
    return None


def decode_face_upload(data: bytes) -> np.ndarray:
    """Decode an uploaded JPEG/PNG/WebP photo to a BGR array.

    Raises ``FaceUploadError`` (400, or 413 when too large).
    """
    from PIL import Image, ImageOps, UnidentifiedImageError

    if not data:
        raise FaceUploadError("The uploaded file is empty. Choose a JPEG, PNG, or WebP photo.")
    if len(data) > MAX_FACE_UPLOAD_BYTES:
        raise FaceUploadError("The photo is larger than 10 MB. Choose a smaller photo.", 413)
    if _sniff_format(data) is None:
        raise FaceUploadError("Unsupported file type. Upload a JPEG, PNG, or WebP photo.")

    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(io.BytesIO(data)) as probe:
                fmt = probe.format
                width, height = probe.size
                if fmt not in ALLOWED_FORMATS:
                    raise FaceUploadError("Unsupported file type. Upload a JPEG, PNG, or WebP photo.")
                if width <= 0 or height <= 0 or width * height > MAX_FACE_UPLOAD_PIXELS:
                    raise FaceUploadError(
                        "The photo's resolution is too large. Use a photo under 40 megapixels.", 413
                    )
                probe.verify()
            # verify() leaves the file unusable; reopen to read pixels.
            with Image.open(io.BytesIO(data)) as img:
                img.load()
                oriented = ImageOps.exif_transpose(img) or img
                rgb = oriented.convert("RGB")
                arr = np.asarray(rgb, dtype=np.uint8)
    except FaceUploadError:
        raise
    except (Image.DecompressionBombError, Image.DecompressionBombWarning) as exc:
        raise FaceUploadError(
            "The photo's resolution is too large. Use a photo under 40 megapixels.", 413
        ) from exc
    except (UnidentifiedImageError, OSError, SyntaxError, ValueError) as exc:
        raise FaceUploadError(
            "That file could not be read as an image. It may be corrupt or incomplete."
        ) from exc

    if arr.ndim != 3 or arr.shape[2] != 3:
        raise FaceUploadError("That file could not be read as an image. It may be corrupt or incomplete.")
    # PIL gives RGB; OpenCV and the face models use BGR.
    return np.ascontiguousarray(arr[:, :, ::-1])
