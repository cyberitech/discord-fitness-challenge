"""Image preparation for Bedrock: true-format sniffing, size limits, stored screenshots.

Shared by the bot's check-in paths and the bingo correction flow, which re-reads
screenshots from disk.
"""

from __future__ import annotations

import io
import logging
from pathlib import Path

from PIL import Image

from fcb import config

logger = logging.getLogger(__name__)

MAX_IMAGE_BYTES = 4_500_000  # 4.5 MB — safe margin below Bedrock's 5 MB limit


def sniff_image_format(image_bytes: bytes) -> str | None:
    """Return the format the raw bytes actually are, from magic bytes.

    Discord's ``content_type`` and filename extension are inferred from
    what the uploading client sent, and iPhone/Android screenshots
    routinely arrive as PNG bytes under a ``.jpg`` filename. Bedrock
    now validates the declared media type against the actual bytes and
    rejects the whole call when they disagree, so we MUST label
    images by what they truly are.

    Returns one of 'png', 'jpeg', 'gif', 'webp', or None if the bytes
    are shorter than any header or don't match a supported format.
    """
    if len(image_bytes) < 12:
        return None
    if image_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if image_bytes.startswith(b"\xff\xd8\xff"):
        return "jpeg"
    if image_bytes.startswith(b"GIF87a") or image_bytes.startswith(b"GIF89a"):
        return "gif"
    if image_bytes[:4] == b"RIFF" and image_bytes[8:12] == b"WEBP":
        return "webp"
    return None


# File extension -> Bedrock image format, for screenshots re-read from disk.
STORED_IMAGE_FORMATS = {
    ".jpg": "jpeg",
    ".jpeg": "jpeg",
    ".png": "png",
    ".gif": "gif",
    ".webp": "webp",
}


def downsize_image(image_bytes: bytes, image_format: str) -> tuple[bytes, str]:
    """Prepare an image for Bedrock: correct the format label, then shrink
    it if it exceeds the size limit.

    Bedrock rejects the whole call when the declared media type disagrees
    with the image's magic bytes, so this function first sniffs the real
    format from the bytes and overrides the caller-supplied label if
    they disagree. Then, if the image is over ``MAX_IMAGE_BYTES``, it
    re-encodes to JPEG (lossy) and scales down until it fits. Returns
    ``(bytes, format)`` where ``format`` is always the true format of
    the returned bytes.
    """
    sniffed = sniff_image_format(image_bytes)
    if sniffed is not None and sniffed != image_format:
        logger.info(
            f"image label mismatch: attachment claimed {image_format!r} but "
            f"bytes are {sniffed!r}; sending as {sniffed!r}"
        )
        image_format = sniffed

    if len(image_bytes) <= MAX_IMAGE_BYTES:
        return image_bytes, image_format

    img = Image.open(io.BytesIO(image_bytes))
    if img.mode in ("RGBA", "P"):
        img = img.convert("RGB")

    # Try JPEG at quality 85 first at original resolution
    for quality in (85, 70, 55, 40):
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=quality, optimize=True)
        if buf.tell() <= MAX_IMAGE_BYTES:
            logger.info(
                f"downsized image from {len(image_bytes)} to {buf.tell()} bytes "
                f"(quality={quality})"
            )
            return buf.getvalue(), "jpeg"

    # Still too large — scale down dimensions
    scale = 0.75
    while scale > 0.2:
        new_size = (int(img.width * scale), int(img.height * scale))
        resized = img.resize(new_size, Image.LANCZOS)
        buf = io.BytesIO()
        resized.save(buf, format="JPEG", quality=70, optimize=True)
        if buf.tell() <= MAX_IMAGE_BYTES:
            logger.info(
                f"downsized image from {len(image_bytes)} to {buf.tell()} bytes "
                f"(scale={scale:.0%}, quality=70)"
            )
            return buf.getvalue(), "jpeg"
        scale -= 0.15

    # Last resort — heavily compressed thumbnail
    resized = img.resize((800, int(800 * img.height / img.width)), Image.LANCZOS)
    buf = io.BytesIO()
    resized.save(buf, format="JPEG", quality=50, optimize=True)
    logger.warning(
        f"downsized image from {len(image_bytes)} to {buf.tell()} bytes "
        f"(800px wide, quality=50 — heavy compression)"
    )
    return buf.getvalue(), "jpeg"


def load_stored_image(rel_path: str) -> tuple[bytes, str] | None:
    """Read a saved screenshot (repo-relative path) ready for Bedrock, or None if missing."""
    full_path: Path = config.REPO_ROOT / rel_path
    if not full_path.exists():
        return None
    fmt = STORED_IMAGE_FORMATS.get(full_path.suffix.lower(), "jpeg")
    return downsize_image(full_path.read_bytes(), fmt)
