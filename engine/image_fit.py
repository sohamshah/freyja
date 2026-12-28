"""Fit inline images to the provider's per-side pixel limits.

Anthropic caps each image at 8,000 px per side, and at 3,000 px once a request
carries more than 20 image blocks (earlier turns and images nested in tool
results count). See
https://platform.claude.com/docs/en/build-with-claude/vision#request-limits

Each provider's ``media_limits`` names the size its images are fitted to before
they are first sent. An image already sent is never resized for a count that
grew later: that would rewrite history, which drops Claude's thinking and the
prompt cache.
"""

from __future__ import annotations

import base64
import binascii
import logging
from io import BytesIO

logger = logging.getLogger(__name__)

MAX_IMAGE_DIM = 8000
"""Per-side pixel cap for any image."""

MANY_IMAGE_MAX_DIM = 3000
"""Anthropic's per-side pixel cap once a request has more than 20 images."""

# The direct API allows 10 MB of base64 per image; stay ~5% under it.
_MAX_B64_BYTES = 9_500_000

# Enough base64 to cover the PNG/GIF/WebP header and most JPEG SOF markers
# without decoding a multi-MB payload on every request.
_HEADER_B64_CHARS = 64 * 1024


def image_size(data: str) -> tuple[int, int] | None:
    """``(width, height)`` of a base64 image, or None if it can't be read.

    Parses only the header from a prefix of the payload, falling back to a
    full decode when the header sits deeper (e.g. JPEGs with large EXIF).
    """
    try:
        from PIL import Image
    except ImportError:
        return None
    for chunk in (data[:_HEADER_B64_CHARS], data):
        try:
            with Image.open(BytesIO(base64.b64decode(chunk, validate=False))) as img:
                return img.size
        except (OSError, ValueError, binascii.Error, SyntaxError):
            if len(chunk) == len(data):
                return None
    return None


def shrink_image(data: str, media_type: str, max_dim: int) -> tuple[str, str] | None:
    """Re-encode a base64 image so neither side exceeds ``max_dim``.

    Keeps PNG as PNG (screenshots of text stay sharp) and JPEG/WebP in
    their own format, falling back to JPEG if the result would be over the
    per-image byte cap. Returns ``(new_data, new_media_type)``, or None
    when the image can't be decoded — callers must then drop the block,
    since sending it would be rejected.
    """
    try:
        from PIL import Image
    except ImportError:
        return None
    try:
        img = Image.open(BytesIO(base64.b64decode(data, validate=False)))
        img.load()
    except (OSError, ValueError, binascii.Error, SyntaxError) as exc:
        logger.warning("image shrink: cannot decode image: %s", exc)
        return None

    w, h = img.size
    scale = max_dim / max(w, h)
    if scale < 1.0:
        img = img.resize(
            (max(1, int(w * scale)), max(1, int(h * scale))),
            Image.Resampling.LANCZOS,
        )

    fmt = {"image/jpeg": "JPEG", "image/webp": "WEBP"}.get(media_type, "PNG")
    out = _encode(img, fmt)
    if len(out) > _MAX_B64_BYTES and fmt != "JPEG":
        fmt = "JPEG"
        out = _encode(img, fmt)
    return out, f"image/{fmt.lower()}"


def _encode(img, fmt: str) -> str:
    if fmt == "JPEG" and img.mode not in ("RGB", "L"):
        img = img.convert("RGB")
    elif fmt == "PNG" and img.mode not in ("RGB", "RGBA", "L", "LA", "P"):
        img = img.convert("RGBA")
    buf = BytesIO()
    if fmt == "JPEG":
        img.save(buf, format="JPEG", quality=88, optimize=True)
    else:
        img.save(buf, format=fmt, optimize=True)
    return base64.b64encode(buf.getvalue()).decode("ascii")
