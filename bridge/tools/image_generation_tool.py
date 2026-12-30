"""Image generation tool: OpenAI GPT Image, Google Nano Banana, Meta Muse Image, xAI Grok Imagine.

The agent sees one vocabulary (size, quality, output_format, @Image1 tags) and
this module maps it onto each provider's own fields. Provider facts come from
the vendors' docs, read 2026-12-27, and live calls the same day where noted.
"""

from __future__ import annotations

import base64
import inspect
import io
import math
import os
import re
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx

from bridge.tools.base import ImageBlock, TextBlock, ToolDefinition, ToolResult, ToolTier
from bridge.tools.image_store import ImageAsset, SessionImageStore, strip_data_url
from bridge.tools.twitter_tool import _resolve_api_key as _resolve_xai_key
from bridge.tools.view_image_tool import _media_type_from_magic

DEFAULT_IMAGE_MODEL = "gpt-image-2.6-sunburst"
UPSCALE_MODEL = "gemini-nano-banana-3"
# GPT Image 2 shuts down on 2027-02-10; OpenAI names 2.6 as its replacement.
OPENAI_IMAGE_MODELS = {
    # GPT Image 2.6 (2026-11-04): same token rates as 2.5, about 50% faster,
    # with `complexity`, GIF output and reusable edit state.
    "gpt-image-2.6-sunburst",
    "gpt-image-2.6-flare",
    "gpt-image-2.5-sunburst",
    "gpt-image-2.5-sunburst-2026-09-08",
    "gpt-image-2.5-flare",
    "gpt-image-2.5-flare-2026-09-08",
    "gpt-image-2",
    "gpt-image-2-2026-04-21",
}
# Nano Banana 3 (GA 2026-12-08) costs what 2.1 does at 1K and 2K and adds
# transparency, hard masks, upscaling and 8K. 2.1 has no shutdown date.
GEMINI_IMAGE_MODELS = {"gemini-nano-banana-3", "gemini-nano-banana-2.1"}
META_IMAGE_MODELS = {"muse-image-2.0"}
XAI_IMAGE_MODELS = {"grok-imagine-image-2.0"}
SUPPORTED_MODELS = (
    OPENAI_IMAGE_MODELS | GEMINI_IMAGE_MODELS | META_IMAGE_MODELS | XAI_IMAGE_MODELS
)
# What the schema offers the agent: the current model of each line. The older
# ids in SUPPORTED_MODELS still run when FREYJA_IMAGE_MODEL or a call names one.
OFFERED_MODELS = (
    "gpt-image-2.6-sunburst",
    "gpt-image-2.6-flare",
    "gemini-nano-banana-3",
    "muse-image-2.0",
    "grok-imagine-image-2.0",
)
MAX_INPUT_IMAGES = {"openai": 16, "google": 14, "meta": 10, "xai": 5}

GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
META_URL = "https://api.meta.ai/v1/images/"
XAI_URL = "https://api.x.ai/v1/images/"
# 4K and 8K renders can take several minutes (Google asks for 300 s or more).
REST_TIMEOUT = httpx.Timeout(600.0, connect=15.0)

_CLASSIC_RATIOS = ("1:1", "3:2", "2:3", "3:4", "4:3", "4:5", "5:4", "9:16", "16:9", "21:9")
GEMINI_ASPECT_RATIOS = (*_CLASSIC_RATIOS, "1:4", "4:1", "1:8", "8:1")
XAI_ASPECT_RATIOS = (
    "1:1", "3:4", "4:3", "9:16", "16:9", "2:3", "3:2", "9:19.5", "19.5:9",
    "9:20", "20:9", "1:2", "2:1", "21:9", "5:2",
)
GEMINI_QUALITY_TIERS = {
    "auto": "1K",
    "low": "1K",
    "medium": "1K",
    "high": "2K",
    "xhigh": "4K",
    "max": "4K",
}
# Google's tiers are pixel areas, not edges: 16:9 at 2K is 2720x1530.
GEMINI_TIER_EDGE = {"1K": 1024, "2K": 2048, "4K": 4096, "8K": 8192}
GEMINI_THINKING = {"low": "MINIMAL", "medium": "MEDIUM", "high": "HIGH"}
XAI_QUALITIES = {"auto": "auto", "low": "low"}  # everything above is "medium"

DEFAULT_IMAGE_OUTPUT_DIR = Path.home() / "Pictures" / "Freyja"
SUPPORTED_QUALITIES = {"auto", "low", "medium", "high", "xhigh", "max"}
SUPPORTED_FORMATS = {"png", "jpeg", "webp", "gif"}
SUPPORTED_BACKGROUNDS = {"auto", "opaque", "transparent"}
SUPPORTED_MODERATION = {"auto", "low"}
SUPPORTED_COMPLEXITY = {"low", "medium", "high"}
SUPPORTED_UPSCALES = {"2K", "4K", "8K"}
# Models with the xhigh/max quality rungs and markup overlays.
XHIGH_QUALITY_MODELS = {
    m for m in OPENAI_IMAGE_MODELS if m.startswith(("gpt-image-2.5-", "gpt-image-2.6-"))
}
# Models that take `complexity`, GIF output and encrypted_edit_state.
GPT_IMAGE_2_6 = {m for m in OPENAI_IMAGE_MODELS if m.startswith("gpt-image-2.6-")}


def _provider_of(model: str) -> str:
    if model in GEMINI_IMAGE_MODELS:
        return "google"
    if model in META_IMAGE_MODELS:
        return "meta"
    if model in XAI_IMAGE_MODELS:
        return "xai"
    return "openai"


def _api_key_for(provider: str) -> str:
    """The provider's key, or a ValueError that names what to set."""
    if provider == "xai":
        key, error = _resolve_xai_key()
        if not key:
            raise ValueError(error)
        return key
    name = {"google": "GEMINI_API_KEY", "meta": "META_API_KEY"}.get(provider, "OPENAI_API_KEY")
    key = os.environ.get(name, "").strip()
    if not key:
        raise ValueError(f"{name} is not configured")
    return key


def _timestamp_str() -> str:
    return datetime.now().strftime("%Y%m%d_%H%M%S")


def _save_image_to_disk(
    b64: str,
    media_type: str,
    ref: str,
    *,
    save_path: str | None = None,
    default_output_dir: Path | None = None,
) -> Path:
    """Decode base64 image and write it to disk. Returns the resolved Path.

    If *save_path* is given it is used as-is (expanded). If it points to an
    existing or implied directory the image is auto-named inside it.
    Otherwise the image lands in ``FREYJA_IMAGE_OUTPUT_DIR`` (env), a
    session-scoped project image folder, or the default ``~/Pictures/Freyja/``.
    """
    raw = base64.b64decode(strip_data_url(b64))
    ext = _extension_for_media_type(media_type)

    if save_path:
        out = Path(save_path).expanduser().resolve()
        # If the caller gave a directory (or a path with no extension), auto-name
        if out.is_dir() or not out.suffix:
            out.mkdir(parents=True, exist_ok=True)
            out = out / f"freyja_{ref}_{_timestamp_str()}{ext}"
    else:
        env_dir = os.environ.get("FREYJA_IMAGE_OUTPUT_DIR", "").strip()
        out_dir = (
            Path(env_dir).expanduser().resolve()
            if env_dir
            else (default_output_dir or DEFAULT_IMAGE_OUTPUT_DIR)
        )
        out_dir.mkdir(parents=True, exist_ok=True)
        out = out_dir / f"freyja_{ref}_{_timestamp_str()}{ext}"

    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_bytes(raw)
    return out


def _clean_enum(
    value: Any,
    *,
    name: str,
    allowed: set[str],
    default: str,
) -> str:
    normalized = str(value or default).strip().lower()
    if normalized not in allowed:
        raise ValueError(f"{name} must be one of: {', '.join(sorted(allowed))}")
    return normalized


@dataclass(frozen=True)
class SizeRequest:
    """What the caller asked for: nothing (auto), a ratio, or exact pixels."""

    kind: str
    width: int = 0
    height: int = 0


def _parse_size(value: Any) -> SizeRequest:
    size = str(value or "auto").strip().lower()
    if size == "auto":
        return SizeRequest("auto")
    for separator, kind in ((":", "ratio"), ("x", "pixels")):
        parts = size.split(separator)
        if len(parts) == 2 and all(
            part.isascii() and part.isdecimal() and 0 < len(part) <= 5 for part in parts
        ):
            width, height = map(int, parts)
            if width > 0 and height > 0:
                return SizeRequest(kind, width, height)
    raise ValueError(
        "size must be auto, an aspect ratio such as 16:9, or WIDTHxHEIGHT such as 1536x864"
    )


def _pixels_for_ratio(size: SizeRequest, *, long_edge: int, square: int) -> tuple[int, int]:
    """A ratio as pixels: the long edge fixed, the short one a multiple of 16."""
    if size.width == size.height:
        return square, square
    short = max(16, round(long_edge * min(size.width, size.height) / max(size.width, size.height) / 16) * 16)
    return (long_edge, short) if size.width > size.height else (short, long_edge)


def _openai_size(size: SizeRequest, *, gif: bool = False) -> str:
    if size.kind == "auto":
        return "auto"
    width, height = size.width, size.height
    if size.kind == "ratio":
        # A GIF holds every frame at this size, so it starts smaller.
        width, height = _pixels_for_ratio(
            size, long_edge=512 if gif else 1536, square=512 if gif else 1024
        )
    if width % 16 or height % 16 or max(width, height) > 3840:
        raise ValueError("size edges must be multiples of 16 and at most 3840")
    if not gif and (
        max(width, height) > 3 * min(width, height)
        or not 655_360 <= width * height <= 8_294_400
    ):
        raise ValueError(
            "size needs an aspect ratio between 1:3 and 3:1 and 655360–8294400 total pixels "
            "on GPT Image; gemini-nano-banana-3 goes to 1:8 and 8:1"
        )
    return f"{width}x{height}"


def _muse_size(size: SizeRequest) -> str:
    if size.kind == "auto":
        return "auto"
    width, height = size.width, size.height
    if size.kind == "ratio":
        width, height = _pixels_for_ratio(size, long_edge=2048, square=1600)
    # Muse counts each side rounded up to a multiple of 16.
    pixels = math.ceil(width / 16) * 16 * math.ceil(height / 16) * 16
    if max(width, height) > 4 * min(width, height) or not 262_144 <= pixels <= 4_608_000:
        raise ValueError(
            "size needs an aspect ratio between 1:4 and 4:1 and 262144–4608000 total pixels "
            "on Muse Image"
        )
    return f"{width}x{height}"


def _nearest_ratio(size: SizeRequest, ratios: tuple[str, ...]) -> str:
    target = math.log(size.width / size.height)

    def distance(ratio: str) -> float:
        w, h = ratio.split(":")
        return abs(math.log(float(w) / float(h)) - target)

    return min(ratios, key=distance)


def _gemini_render_plan(size: SizeRequest, quality: str, model: str) -> tuple[str | None, str]:
    """Map size and quality onto Nano Banana's (aspectRatio, imageSize).

    Exact pixels pick the smallest tier that covers their area; otherwise
    quality picks it (low/medium 1K, high 2K, xhigh/max 4K). ``None`` for the
    ratio leaves the model's default (1:1, or the reference image's shape).
    """
    ratios = GEMINI_ASPECT_RATIOS if model == "gemini-nano-banana-3" else _CLASSIC_RATIOS
    if size.kind == "auto":
        return None, GEMINI_QUALITY_TIERS[quality]
    ratio = _nearest_ratio(size, ratios)
    if size.kind == "ratio":
        return ratio, GEMINI_QUALITY_TIERS[quality]
    tiers = ("1K", "2K", "4K", "8K") if model == "gemini-nano-banana-3" else ("1K", "2K", "4K")
    pixels = size.width * size.height
    return ratio, next((t for t in tiers if pixels <= GEMINI_TIER_EDGE[t] ** 2), tiers[-1])


def _xai_render_plan(size: SizeRequest, quality: str) -> tuple[str, str, str]:
    """Map size and quality onto Grok Imagine's (aspect_ratio, resolution, quality)."""
    resolution = "2k" if quality in {"high", "xhigh", "max"} else "1k"
    ratio = "auto"
    if size.kind != "auto":
        ratio = _nearest_ratio(size, XAI_ASPECT_RATIOS)
    if size.kind == "pixels":
        resolution = "1k" if size.width * size.height <= 1024**2 else "2k"
    return ratio, resolution, XAI_QUALITIES.get(quality, "medium")


_IMAGE_TAG_RE = re.compile(r"@image\s?([1-9]\d?)\b", re.IGNORECASE)


def _render_image_tags(prompt: str, provider: str) -> str:
    """Write the agent's @Image1 tags the way each model reads them."""

    def tag(match: re.Match[str]) -> str:
        number = int(match.group(1))
        if provider == "meta":
            return f"@Image{number}"
        if provider == "xai":
            return f"<IMAGE_{number - 1}>"
        return f"Image {number}"

    return _IMAGE_TAG_RE.sub(tag, prompt)


def _format_from_save_path(value: Any) -> str | None:
    """The format a save_path asks for, so a .png file never holds a JPEG."""
    suffix = Path(str(value or "").strip()).suffix.lower().lstrip(".")
    if suffix == "svg":
        raise ValueError("generate_image makes bitmaps; use generate_svg for an .svg file")
    suffix = "jpeg" if suffix == "jpg" else suffix
    return suffix if suffix in SUPPORTED_FORMATS else None


def _still_input(asset: ImageAsset) -> ImageAsset:
    """An input every image model can read: PNG, JPEG or WebP."""
    if asset.media_type == "image/svg+xml":
        raise ValueError(
            f"{asset.ref} is an SVG and image models need a bitmap; use generate_svg with "
            "operation=edit, or pass a PNG of it"
        )
    if asset.media_type in {"image/png", "image/jpeg", "image/webp"}:
        return asset
    from PIL import Image  # noqa: PLC0415

    with Image.open(io.BytesIO(_bytes_from_base64(asset.data_base64))) as image:
        buffer = io.BytesIO()
        image.convert("RGBA").save(buffer, format="PNG")
    return replace(
        asset,
        data_base64=base64.b64encode(buffer.getvalue()).decode("ascii"),
        media_type="image/png",
    )


def _prepare_mask(mask: ImageAsset, base: ImageAsset, provider: str) -> ImageAsset:
    """The mask in the provider's polarity.

    The tool takes either a PNG whose transparent pixels are editable
    (OpenAI's form) or an opaque black-and-white one whose white pixels are
    (Google's form), and converts between the two.
    """
    from PIL import Image, ImageOps  # noqa: PLC0415

    with Image.open(io.BytesIO(_bytes_from_base64(mask.data_base64))) as opened:
        opened.load()
        has_alpha = "A" in opened.getbands() or "transparency" in opened.info
        if has_alpha and provider == "openai":
            return mask
        if has_alpha:
            editable = opened.convert("RGBA").getchannel("A").point(lambda v: 255 if v < 128 else 0)
        else:
            editable = opened.convert("L").point(lambda v: 255 if v > 127 else 0)
    with Image.open(io.BytesIO(_bytes_from_base64(base.data_base64))) as source:
        expected = ImageOps.exif_transpose(source).size
    if editable.size != expected:
        raise ValueError(
            f"mask_image is {editable.size[0]}x{editable.size[1]} but the first input image is "
            f"{expected[0]}x{expected[1]}; they must match"
        )
    if editable.getextrema()[1] == 0:
        raise ValueError(
            "mask_image marks nothing to edit; make the editable area transparent, or white "
            "on an opaque black mask"
        )
    if provider == "openai":
        out = Image.new("RGBA", editable.size, (0, 0, 0, 255))
        out.putalpha(editable.point(lambda v: 255 - v))
    else:
        out = editable
    buffer = io.BytesIO()
    out.save(buffer, format="PNG")
    return replace(
        mask,
        data_base64=base64.b64encode(buffer.getvalue()).decode("ascii"),
        media_type="image/png",
    )


def _reencode_image(raw: bytes, output_format: str, compression: int | None) -> bytes:
    """Nano Banana and Grok Imagine answer in the format they like (JPEG for
    most opaque images), so a requested one is produced locally."""
    from PIL import Image  # noqa: PLC0415

    with Image.open(io.BytesIO(raw)) as image:
        buffer = io.BytesIO()
        if output_format == "jpeg":
            image.convert("RGB").save(
                buffer, format="JPEG", quality=90 if compression is None else compression
            )
        elif output_format == "webp":
            options = {} if compression is None else {"quality": compression}
            image.save(buffer, format="WEBP", **options)
        else:
            image.save(buffer, format="PNG")
        return buffer.getvalue()


def _clean_compression(value: Any) -> int | None:
    if value in ("", None):
        return None
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= 100:
        raise ValueError("output_compression must be an integer between 0 and 100")
    return value


def _bytes_from_base64(data: str) -> bytes:
    return base64.b64decode(strip_data_url(data))


def _data_url(asset: ImageAsset) -> str:
    return f"data:{asset.media_type};base64,{asset.data_base64}"


def _dimensions_from_image_bytes(raw: bytes) -> tuple[int, int] | None:
    """Best-effort image dimension parser for PNG/JPEG/WebP."""
    if len(raw) >= 24 and raw.startswith(b"\x89PNG\r\n\x1a\n"):
        return int.from_bytes(raw[16:20], "big"), int.from_bytes(raw[20:24], "big")

    if len(raw) >= 10 and raw[:3] == b"\xff\xd8\xff":
        idx = 2
        while idx + 9 < len(raw):
            if raw[idx] != 0xFF:
                idx += 1
                continue
            marker = raw[idx + 1]
            idx += 2
            if marker in (0xD8, 0xD9):
                continue
            if idx + 2 > len(raw):
                return None
            seg_len = int.from_bytes(raw[idx : idx + 2], "big")
            if seg_len < 2:
                return None
            if marker in {
                0xC0,
                0xC1,
                0xC2,
                0xC3,
                0xC5,
                0xC6,
                0xC7,
                0xC9,
                0xCA,
                0xCB,
                0xCD,
                0xCE,
                0xCF,
            }:
                if idx + 7 > len(raw):
                    return None
                height = int.from_bytes(raw[idx + 3 : idx + 5], "big")
                width = int.from_bytes(raw[idx + 5 : idx + 7], "big")
                return width, height
            idx += seg_len

    if len(raw) >= 30 and raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        chunk = raw[12:16]
        if chunk == b"VP8X" and len(raw) >= 30:
            width = 1 + int.from_bytes(raw[24:27], "little")
            height = 1 + int.from_bytes(raw[27:30], "little")
            return width, height
        if chunk == b"VP8L" and len(raw) >= 25:
            bits = int.from_bytes(raw[21:25], "little")
            width = 1 + (bits & 0x3FFF)
            height = 1 + ((bits >> 14) & 0x3FFF)
            return width, height
        if chunk == b"VP8 " and len(raw) >= 30:
            width = int.from_bytes(raw[26:28], "little") & 0x3FFF
            height = int.from_bytes(raw[28:30], "little") & 0x3FFF
            return width, height

    if len(raw) >= 10 and raw[:4] == b"GIF8":
        return int.from_bytes(raw[6:8], "little"), int.from_bytes(raw[8:10], "little")

    return None


def _get_response_item(response: Any) -> Any | None:
    data = response.get("data") if isinstance(response, dict) else getattr(response, "data", None)
    if not data:
        return None
    return data[0]


def _field(obj: Any, name: str) -> Any:
    if isinstance(obj, dict):
        return obj.get(name)
    return getattr(obj, name, None)


async def _download_image_url(url: str) -> tuple[str, str]:
    async with httpx.AsyncClient(timeout=None) as client:
        response = await client.get(url)
        response.raise_for_status()
        media_type = response.headers.get("content-type", "image/png").split(";", 1)[0]
        return base64.b64encode(response.content).decode("ascii"), media_type


def _media_type_from_path(path: Path) -> str:
    suffix = path.suffix.lower()
    if suffix in {".jpg", ".jpeg"}:
        return "image/jpeg"
    if suffix == ".webp":
        return "image/webp"
    if suffix == ".svg":
        return "image/svg+xml"
    return "image/png"


def _extension_for_media_type(media_type: str) -> str:
    if media_type == "image/jpeg":
        return ".jpg"
    if media_type == "image/webp":
        return ".webp"
    if media_type == "image/gif":
        return ".gif"
    return ".png"


class GenerateImageTool:
    """Generate or edit one image and return it as a renderable ImageBlock."""

    def __init__(
        self,
        client_factory: Any | None = None,
        image_store: SessionImageStore | None = None,
        default_output_dir: Path | None = None,
        http_transport: httpx.AsyncBaseTransport | None = None,
    ):
        self._client_factory = client_factory
        self._http_transport = http_transport
        self._image_store = image_store
        self._default_output_dir = default_output_dir

    @property
    def definition(self) -> ToolDefinition:
        image_source = {
            "ref": {"type": "string"},
            "path": {"type": "string"},
            "url": {"type": "string"},
            "dataBase64": {"type": "string"},
            "data_base64": {"type": "string"},
            "mimeType": {"type": "string"},
            "mime_type": {"type": "string"},
        }
        return ToolDefinition(
            name="generate_image",
            summary=(
                "Generate or edit an image with GPT Image 2.6, Nano Banana 3, Muse Image 2 "
                "or Grok Imagine 2; also looping GIFs, cutouts and upscales"
            ),
            tier=ToolTier.WARM,
            description="""Generate or edit one bitmap image: photo, illustration, poster, mockup, texture,
diagram, cutout or short looping GIF. With input_images it edits or combines those
images; without them it draws from text. Returns the image inline, a session ref and a
saved file path. For logos, icons and other vector art use generate_svg.

Choose a model (ranks: Artificial Analysis text-to-image / editing, December 2026;
prices: one image of about 1K):
- gpt-image-2.6-sunburst (default), 1st / 2nd. Exact text, dense layouts, precise edits,
  transparency. $0.02 low, $0.04 medium, $0.05 high, $0.09 xhigh, $0.21 max.
- gpt-image-2.6-flare, 2nd / 3rd. Same prices, faster (5-10 s at low). Drafts, quick
  iteration, GIFs.
- gemini-nano-banana-3, 5th / 6th. $0.03 at 1K, $0.05 at 2K, $0.11 at 4K, $0.34 at 8K. Up
  to 14 references with consistent people and objects, strips up to 8:1, masks that keep
  every unmasked pixel, and upscale_to.
- muse-image-2.0, 8th / 11th. $0.01 at any size. Many cheap variants, posters, people.
- grok-imagine-image-2.0, 14th / 27th. $0.04-0.08. A different eye for photographic stills.
If a model has no key or credit, the error says so; use another one.

Write the prompt as the brief for one picture, in connected sentences:
- Start with the subject: what it is, its state, how many, what holds it, where. Then the
  details that matter, the light (source, direction, hardness), colors, and framing.
- Name the use ("app store screenshot", "slide for a board deck") and the medium. For a
  photo say "photograph" and give viewpoint, distance and light; camera specs are only hints.
- Describe what should be there, not what to avoid: "an empty street", not "no cars".
- Put exact text in quotes with its position and typeface, spell unusual names letter by
  letter, and ask for no other text. Use quality high for small or dense text.
- These models cannot look things up. Find current facts first and put them in the prompt;
  attach a photo when a real place, product or person has to look right.
- For a cutout set background=transparent, describe only the subject and ask for no cast
  shadow (it comes back as a pale halo). Do not write "white background" or "checkerboard".

Edit when the picture is mostly right; generate again when the subject is wrong:
- Lead with one to three changes, then say what stays: "Change only the strap to brown
  leather. Keep the wrist, angle and desk unchanged." Do not paste the old prompt again.
- Pass the last result back with use_latest_generated_image, and an attachment with
  use_latest_user_image or input_images [{"ref":"latest_user_image"}].
- With several inputs, call them @Image1, @Image2 in input order (input_images first) and
  give each one a job: "the fox from @Image1 in the ink style of @Image2".
- For a series, keep one size and repeat the character's defining details every time.
- To keep a shape exactly (a product from several angles, a 3D render, a floor plan), draw or
  render the plain shape first and use the model only for the finish: @Image1 is the exact
  object, @Image2 shows material and light only. Set size to the pixels of @Image1 and
  complexity to low; high tends to reframe. Say which part is matte and which is polished.
- Flaws in a reference come back in the result, so pass a clean one.
- When words do not move or resize a part, do it yourself: cut and paste it into place
  roughly, then edit that picture and ask only to clean up the joins.

Look at the result before you use it: subject, count, spelling. Fix only what failed. One
image per call; make parallel calls for variants.""",
            parameters={
                "type": "object",
                "properties": {
                    "prompt": {
                        "type": "string",
                        "description": "The brief for the image, or the change to make to the input images.",
                    },
                    "model": {
                        "type": "string",
                        "enum": list(OFFERED_MODELS),
                        "description": (
                            "Omit for FREYJA_IMAGE_MODEL or gpt-image-2.6-sunburst."
                        ),
                    },
                    "size": {
                        "type": "string",
                        "description": (
                            "auto (shape from the prompt, or from the image being edited), an "
                            "aspect ratio such as 16:9, or WIDTHxHEIGHT. GPT Image: edges "
                            "divisible by 16 and at most 3840, ratio 1:3 to 3:1, 655360 to "
                            "8294400 pixels. Muse Image: 1:4 to 4:1, 262144 to 4608000 pixels. "
                            "Nano Banana and Grok Imagine take the nearest ratio they have and "
                            "the tier that covers the pixels (Nano Banana 1K to 8K, Grok 1K or 2K)."
                        ),
                        "default": "auto",
                    },
                    "quality": {
                        "type": "string",
                        "enum": ["auto", "low", "medium", "high", "xhigh", "max"],
                        "description": (
                            "GPT Image: low for drafts, medium for most finals, high for small "
                            "text; xhigh and max cost much more. Nano Banana: high renders at 2K, "
                            "xhigh and max at 4K, unless size gives pixels. Grok Imagine: low, or "
                            "medium for anything above; high and up render at 2K. Muse Image has none."
                        ),
                        "default": "auto",
                    },
                    "complexity": {
                        "type": "string",
                        "enum": ["low", "medium", "high"],
                        "description": (
                            "How much the model plans before it draws (GPT Image 2.6, Nano "
                            "Banana). low for small edits, flat icons and keeping a shape, high for "
                            "dense layouts and many related objects. Omit for the model's default."
                        ),
                    },
                    "background": {
                        "type": "string",
                        "enum": ["auto", "opaque", "transparent"],
                        "description": (
                            "transparent gives a real alpha channel in png or webp (GPT Image, "
                            "Nano Banana 3)."
                        ),
                        "default": "auto",
                    },
                    "output_format": {
                        "type": "string",
                        "enum": ["png", "jpeg", "webp", "gif"],
                        "description": (
                            "Omit to follow save_path's extension, else png on GPT Image and the "
                            "model's own format elsewhere. gif is a looping animation (GPT Image "
                            "2.6): describe the motion, the pose it returns to, and a still camera."
                        ),
                    },
                    "frame_count": {
                        "type": "integer",
                        "minimum": 2,
                        "maximum": 16,
                        "description": "gif only: number of frames, default 9.",
                    },
                    "frame_duration_ms": {
                        "type": "integer",
                        "minimum": 20,
                        "maximum": 2000,
                        "description": "gif only: time per frame, default 200.",
                    },
                    "input_images": {
                        "type": "array",
                        "description": (
                            "Images to edit, combine or use as references, in @Image1 order. Each "
                            "gives one of ref, path, url or dataBase64. Refs include "
                            "latest_user_image and latest_generated_image. At most 16 on GPT "
                            "Image, 14 on Nano Banana, 10 on Muse Image, 5 on Grok Imagine."
                        ),
                        "items": {
                            "type": "object",
                            "properties": {**image_source, "label": {"type": "string"}},
                        },
                    },
                    "use_latest_user_image": {
                        "type": "boolean",
                        "description": "Use the latest pasted/uploaded user image as an input.",
                        "default": False,
                    },
                    "use_latest_generated_image": {
                        "type": "boolean",
                        "description": "Use the most recent generated image as an input image.",
                        "default": False,
                    },
                    "mask_image": {
                        "type": "object",
                        "description": (
                            "Where to edit the first input image, at the same dimensions: "
                            "transparent pixels, or white on an opaque black mask, are editable. A "
                            "guide on GPT Image; exact on gemini-nano-banana-3."
                        ),
                        "properties": image_source,
                    },
                    "markup_image": {
                        "type": "object",
                        "description": (
                            "GPT Image 2.5 and 2.6: a transparent PNG at the first input image's "
                            "dimensions with circles, arrows or sketches that show where to edit. "
                            "Say in the prompt what each mark means and to remove the marks. Not "
                            "with mask_image."
                        ),
                        "properties": image_source,
                    },
                    "upscale_to": {
                        "type": "string",
                        "enum": ["2K", "4K", "8K"],
                        "description": (
                            "Enlarge one input image without changing it (gemini-nano-banana-3). "
                            "The prompt is not sent. 2K doubles each side and 4K makes it four "
                            "times as long, so a small input stays below the named size. 8K "
                            "needs an input of about 2K."
                        ),
                    },
                    "output_compression": {
                        "type": "integer",
                        "minimum": 0,
                        "maximum": 100,
                        "description": "Compression level for jpeg/webp output. Ignored for png.",
                    },
                    "moderation": {
                        "type": "string",
                        "enum": ["auto", "low"],
                        "description": "GPT Image moderation strictness. Ignored on other models.",
                        "default": "auto",
                    },
                    "save_path": {
                        "type": "string",
                        "description": (
                            "Optional file or directory path for saving the generated image. "
                            "Supports ~ expansion. If a directory is given the image is auto-named "
                            "freyja_<ref>_<timestamp>.<ext> inside it. If omitted the image is "
                            "auto-saved to FREYJA_IMAGE_OUTPUT_DIR (env), the session image "
                            "folder, or ~/Pictures/Freyja/."
                        ),
                    },
                },
                "required": ["prompt"],
            },
        )

    async def execute(self, call_id: str, arguments: dict[str, Any]) -> ToolResult:
        prompt = str(arguments.get("prompt", "")).strip()
        upscale_to = str(arguments.get("upscale_to") or "").strip().upper()
        if not prompt and not upscale_to:
            return ToolResult(
                call_id=call_id,
                content="Error: prompt is required",
                is_error=True,
            )

        explicit_model = str(arguments.get("model") or "").strip()
        model = (
            explicit_model
            or (UPSCALE_MODEL if upscale_to else "")
            or os.environ.get("FREYJA_IMAGE_MODEL", "").strip()
            or DEFAULT_IMAGE_MODEL
        )
        provider = _provider_of(model)

        try:
            if model not in SUPPORTED_MODELS:
                raise ValueError(f"model must be one of: {', '.join(OFFERED_MODELS)}")
            api_key = _api_key_for(provider)
            size = _parse_size(arguments.get("size"))
            qualities = SUPPORTED_QUALITIES
            if provider == "openai" and model not in XHIGH_QUALITY_MODELS:
                qualities = qualities - {"xhigh", "max"}
            quality = _clean_enum(
                arguments.get("quality"), name="quality", allowed=qualities, default="auto"
            )
            # None means nobody asked for a format, by name or by save_path.
            format_requested = (
                _clean_enum(
                    arguments.get("output_format"),
                    name="output_format",
                    allowed=SUPPORTED_FORMATS,
                    default="png",
                )
                if arguments.get("output_format") not in ("", None)
                else _format_from_save_path(arguments.get("save_path"))
            )
            output_format = format_requested or "png"
            background = _clean_enum(
                arguments.get("background"),
                name="background",
                allowed=SUPPORTED_BACKGROUNDS,
                default="auto",
            )
            if background == "transparent" and output_format not in {"png", "webp"}:
                raise ValueError("transparent background requires output_format png or webp")
            moderation = _clean_enum(
                arguments.get("moderation"),
                name="moderation",
                allowed=SUPPORTED_MODERATION,
                default="auto",
            )
            complexity = None
            if arguments.get("complexity") not in ("", None):
                complexity = _clean_enum(
                    arguments.get("complexity"),
                    name="complexity",
                    allowed=SUPPORTED_COMPLEXITY,
                    default="high",
                )
            output_compression = _clean_compression(arguments.get("output_compression"))
            if output_format in {"png", "gif"}:
                output_compression = None
            mask_given = isinstance(arguments.get("mask_image"), dict)
            markup_given = isinstance(arguments.get("markup_image"), dict)
            self._check_support(
                model,
                gif=output_format == "gif",
                transparent=background == "transparent",
                mask=mask_given,
                markup=markup_given,
                upscale=upscale_to,
            )

            input_images = await self._resolve_input_images(arguments.get("input_images"))
            if arguments.get("use_latest_user_image"):
                input_images.append(
                    await self._resolve_input_image({"ref": "latest_user_image"})
                )
            if arguments.get("use_latest_generated_image"):
                input_images.append(
                    await self._resolve_input_image({"ref": "latest_generated_image"})
                )
            input_images = [_still_input(asset) for asset in input_images]
            if len(input_images) > MAX_INPUT_IMAGES[provider]:
                raise ValueError(f"{model} takes at most {MAX_INPUT_IMAGES[provider]} input images")
            if upscale_to and len(input_images) != 1:
                raise ValueError("upscale_to needs exactly one input image")
            mask_image = markup_image = None
            if mask_given:
                if not input_images:
                    raise ValueError("mask_image requires an input image to edit")
                mask_image = _prepare_mask(
                    await self._resolve_input_image(arguments["mask_image"]),
                    input_images[0],
                    provider,
                )
            if markup_given:
                if not input_images:
                    raise ValueError("markup_image requires an input image to edit")
                markup_image = await self._resolve_input_image(arguments["markup_image"])
            if input_images:
                prompt = _render_image_tags(prompt, provider)

            if provider == "openai":
                size_label = _openai_size(size, gif=output_format == "gif")
                b64, media_type = await self._generate(
                    api_key=api_key,
                    model=model,
                    prompt=prompt,
                    size=size_label,
                    quality=quality,
                    output_format=output_format,
                    background=background,
                    output_compression=output_compression,
                    moderation=moderation,
                    input_images=input_images,
                    mask_image=mask_image,
                    markup_image=markup_image,
                    complexity=complexity if model in GPT_IMAGE_2_6 else None,
                    frame_count=arguments.get("frame_count") if output_format == "gif" else None,
                    frame_duration_ms=(
                        arguments.get("frame_duration_ms") if output_format == "gif" else None
                    ),
                )
            else:
                if provider == "google":
                    aspect_ratio, image_size = _gemini_render_plan(size, quality, model)
                    size_label = (
                        f"upscaled to {upscale_to}"
                        if upscale_to
                        else f"{aspect_ratio or 'auto'} at {image_size}"
                    )
                    raw, media_type = await self._generate_gemini(
                        api_key=api_key,
                        model=model,
                        prompt=prompt,
                        aspect_ratio=aspect_ratio,
                        image_size=image_size,
                        background=background,
                        thinking=GEMINI_THINKING.get(complexity or ""),
                        input_images=input_images,
                        mask_image=mask_image,
                        upscale_to=upscale_to,
                    )
                elif provider == "xai":
                    aspect_ratio, resolution, quality = _xai_render_plan(size, quality)
                    size_label = f"{aspect_ratio} at {resolution}"
                    raw, media_type = await self._generate_openai_style(
                        XAI_URL,
                        api_key=api_key,
                        body={
                            "model": model,
                            "prompt": prompt,
                            "aspect_ratio": aspect_ratio,
                            "resolution": resolution,
                            "quality": quality,
                            "response_format": "b64_json",
                        },
                        images=[
                            {"type": "image_url", "url": _data_url(asset)} for asset in input_images
                        ],
                    )
                else:
                    size_label = _muse_size(size)
                    body = {"model": model, "prompt": prompt, "size": size_label}
                    if format_requested:
                        body["output_format"] = format_requested
                    raw, media_type = await self._generate_openai_style(
                        META_URL,
                        api_key=api_key,
                        body=body,
                        images=[{"image_url": _data_url(asset)} for asset in input_images],
                    )
                # The png default is OpenAI's; these models' own format stands
                # unless the caller asked for one.
                if format_requested and media_type != f"image/{format_requested}":
                    raw = _reencode_image(raw, format_requested, output_compression)
                    media_type = f"image/{format_requested}"
                b64 = base64.b64encode(raw).decode("ascii")
                output_format = media_type.split("/", 1)[1]
        except Exception as exc:  # noqa: BLE001
            return ToolResult(
                call_id=call_id,
                content=f"Error: image generation failed: {exc}",
                is_error=True,
            )

        image = ImageBlock.from_base64(b64, media_type)
        dims = None
        try:
            dims = _dimensions_from_image_bytes(_bytes_from_base64(b64))
            if dims:
                # Dynamic attrs are consumed by bridge tracing for richer UI
                # metadata; provider serialization ignores them.
                image.width, image.height = dims  # type: ignore[attr-defined]
        except Exception:  # noqa: BLE001
            pass

        saved_ref = None
        if self._image_store is not None:
            try:
                saved = self._image_store.add_base64(
                    b64,
                    media_type,
                    label="generated image",
                    source="generate_image",
                    aliases=("latest_image", "latest_generated_image"),
                )
                saved_ref = saved.ref
            except Exception:  # noqa: BLE001
                saved_ref = None

        # Auto-save to disk (non-fatal — never blocks the inline result)
        disk_path: Path | None = None
        try:
            disk_path = _save_image_to_disk(
                b64,
                media_type,
                saved_ref or "img",
                save_path=str(arguments.get("save_path") or "").strip() or None,
                default_output_dir=self._default_output_dir,
            )
        except Exception:  # noqa: BLE001
            disk_path = None

        mode_text = "Edited image" if input_images else "Generated image"
        ref_text = ""
        if saved_ref:
            ref_text += (
                f" Saved as `{saved_ref}` (aliases: `latest_generated_image`, `latest_image`)."
            )
        if disk_path:
            ref_text += f" File saved to `{disk_path}`."

        pixels = f", {dims[0]}x{dims[1]} px" if dims and size_label != f"{dims[0]}x{dims[1]}" else ""
        return ToolResult(
            call_id=call_id,
            content=[
                TextBlock(
                    text=(
                        f"{mode_text} with {model} "
                        f"({size_label}{pixels}, quality={quality}, format={output_format})."
                        f"{ref_text}"
                    )
                ),
                image,
            ],
            is_error=False,
        )

    async def _generate(
        self,
        *,
        api_key: str,
        model: str,
        prompt: str,
        size: str,
        quality: str,
        output_format: str,
        background: str,
        output_compression: int | None,
        moderation: str,
        input_images: list[ImageAsset],
        mask_image: ImageAsset | None,
        markup_image: ImageAsset | None = None,
        complexity: str | None = None,
        frame_count: int | None = None,
        frame_duration_ms: int | None = None,
    ) -> tuple[str, str]:
        client = self._make_client(api_key)

        kwargs: dict[str, Any] = {
            "model": model,
            "prompt": prompt,
            "n": 1,
            "size": size,
            "quality": quality,
        }

        extras = {
            "output_format": output_format,
            "background": background,
            "output_compression": output_compression,
            "moderation": moderation,
            "complexity": complexity,
            "frame_count": frame_count,
            "frame_duration_ms": frame_duration_ms,
        }
        if input_images:
            kwargs["image"] = [
                self._file_tuple(asset, index)
                for index, asset in enumerate(input_images, start=1)
            ]
            if mask_image is not None:
                extras["mask"] = self._file_tuple(mask_image, 0)
            # An output of 2.6 carries encrypted_edit_state: sent back with that
            # same output, it lets the model edit from the original pixels, so a
            # chain of edits drifts less. OpenAI takes one reference beside it.
            state = None
            if (
                self._image_store is not None
                and model in GPT_IMAGE_2_6
                and output_format != "gif"
                and mask_image is None
                and markup_image is None
                and len(input_images) <= 2
            ):
                state = self._image_store.edit_state(input_images[0].data_base64)
            if markup_image is not None:
                response = await self._edit_with_markup(client, kwargs, extras, markup_image)
            elif state:
                try:
                    response = await self._edit(client, kwargs, {**extras, "encrypted_edit_state": state})
                except Exception as exc:  # noqa: BLE001
                    if getattr(exc, "code", None) != "invalid_image_edit_state":
                        raise
                    response = await self._edit(client, kwargs, extras)
            else:
                response = await self._edit(client, kwargs, extras)
        else:
            self._merge_supported_kwargs(client.images.generate, kwargs, extras)
            response = await client.images.generate(**kwargs)

        item = _get_response_item(response)
        if item is None:
            raise RuntimeError("OpenAI image response did not include any image data")

        b64 = _field(item, "b64_json") or _field(item, "image_base64") or _field(item, "base64")
        media_type = f"image/{'jpeg' if output_format == 'jpeg' else output_format}"
        if b64:
            state = _field(item, "encrypted_edit_state")
            if state and self._image_store is not None:
                self._image_store.remember_edit_state(str(b64), str(state))
            return str(b64), media_type

        url = _field(item, "url")
        if url:
            return await _download_image_url(str(url))

        raise RuntimeError("OpenAI image response had neither base64 data nor a URL")

    async def _edit(self, client: Any, kwargs: dict[str, Any], extras: dict[str, Any]) -> Any:
        call = dict(kwargs)
        self._merge_supported_kwargs(client.images.edit, call, extras)
        return await client.images.edit(**call)

    async def _edit_with_markup(
        self,
        client: Any,
        kwargs: dict[str, Any],
        extras: dict[str, Any],
        markup: ImageAsset,
    ) -> Any:
        """images.edit has no `markup` file field in the installed SDK, and
        extra_body cannot carry a file, so the multipart form is built here."""
        from openai.types import ImagesResponse  # noqa: PLC0415

        fields = {k: v for k, v in {**kwargs, **extras}.items() if v not in ("", None)}
        images = fields.pop("image")
        return await client.post(
            "/images/edits",
            cast_to=ImagesResponse,
            body=fields,
            files=[
                *(("image[]", image) for image in images),
                ("markup", self._file_tuple(markup, 0)),
            ],
            options={"headers": {"Content-Type": "multipart/form-data"}},
        )

    @staticmethod
    def _check_support(
        model: str, *, gif: bool, transparent: bool, mask: bool, markup: bool, upscale: str
    ) -> None:
        """Refuse what the model cannot do before any money is spent."""
        provider = _provider_of(model)
        nano_banana_3 = model == "gemini-nano-banana-3"
        if gif and model not in GPT_IMAGE_2_6:
            raise ValueError(f"{model} makes no animations; output_format gif needs a gpt-image-2.6 model")
        if gif and mask:
            raise ValueError("mask_image does not work with output_format gif")
        if transparent and provider != "openai" and not nano_banana_3:
            raise ValueError(
                f"{model} has no background control; a transparent background needs a GPT "
                "Image model or gemini-nano-banana-3"
            )
        if mask and provider != "openai" and not nano_banana_3:
            raise ValueError(
                f"{model} does not take a mask_image; describe the region to change in the "
                "prompt, or use a GPT Image model or gemini-nano-banana-3"
            )
        if markup and model not in XHIGH_QUALITY_MODELS:
            raise ValueError(f"{model} does not take a markup_image; use a gpt-image-2.6 model")
        if markup and mask:
            raise ValueError("send mask_image or markup_image, not both")
        if upscale and upscale not in SUPPORTED_UPSCALES:
            raise ValueError("upscale_to must be one of: 2K, 4K, 8K")
        if upscale and not nano_banana_3:
            raise ValueError(f"{model} does not upscale; upscale_to needs gemini-nano-banana-3")

    async def _post_json(
        self, model: str, url: str, headers: dict[str, str], body: dict[str, Any]
    ) -> dict:
        async with httpx.AsyncClient(timeout=REST_TIMEOUT, transport=self._http_transport) as client:
            response = await client.post(url, headers=headers, json=body)
        try:
            data = response.json()
        except ValueError:
            data = None
        if response.status_code == 200 and isinstance(data, dict):
            return data
        error = data.get("error") if isinstance(data, dict) else None
        message = error.get("message") if isinstance(error, dict) else error
        raise RuntimeError(
            f"{model} answered HTTP {response.status_code}: "
            f"{str(message or response.text)[:500]}"
        )

    async def _generate_openai_style(
        self, base_url: str, *, api_key: str, body: dict[str, Any], images: list[dict[str, str]]
    ) -> tuple[bytes, str]:
        """Meta and xAI copy the paths of OpenAI's Images API, but take edits
        as JSON with an `images` array rather than as multipart files."""
        if images:
            body = {**body, "images": images}
        data = await self._post_json(
            body["model"],
            base_url + ("edits" if images else "generations"),
            {"Authorization": f"Bearer {api_key}"},
            body,
        )
        item = _get_response_item(data) or {}
        if not item.get("b64_json"):
            raise RuntimeError(f"{body['model']} returned no image; it may have been moderated")
        raw = _bytes_from_base64(str(item["b64_json"]))
        return raw, _media_type_from_magic(raw) or str(item.get("mime_type") or "image/png")

    async def _generate_gemini(
        self,
        *,
        api_key: str,
        model: str,
        prompt: str,
        aspect_ratio: str | None,
        image_size: str,
        background: str,
        thinking: str | None,
        input_images: list[ImageAsset],
        mask_image: ImageAsset | None = None,
        upscale_to: str = "",
    ) -> tuple[bytes, str]:
        """Nano Banana over REST: google-genai 2.0 knows neither the
        background and task fields nor the image roles a mask needs."""

        def inline(asset: ImageAsset, role: str | None = None) -> dict[str, Any]:
            part: dict[str, Any] = {
                "inlineData": {"mimeType": asset.media_type, "data": asset.data_base64}
            }
            if role:
                part["imageMetadata"] = {"referenceType": role}
            return part

        # TEXT as well, so a refusal arrives as words rather than an empty
        # candidate the operator can't act on.
        config: dict[str, Any] = {"responseModalities": ["TEXT", "IMAGE"]}
        if upscale_to:
            # The upscaler takes the image alone: text or a ratio is a 400.
            parts = [inline(input_images[0])]
            config["imageConfig"] = {"task": "UPSCALE", "imageSize": upscale_to}
        else:
            parts = [{"text": prompt}]
            for index, asset in enumerate(input_images):
                parts.append(inline(asset, "BASE_IMAGE" if mask_image and index == 0 else None))
            if mask_image:
                parts.append(inline(mask_image, "MASK"))
            image_config: dict[str, Any] = {"imageSize": image_size}
            if aspect_ratio:
                image_config["aspectRatio"] = aspect_ratio
            if background != "auto" and model == "gemini-nano-banana-3":
                image_config["background"] = background.upper()
            config["imageConfig"] = image_config
            if thinking:
                config["thinkingConfig"] = {"thinkingLevel": thinking}

        data = await self._post_json(
            model,
            GEMINI_URL.format(model=model),
            {"x-goog-api-key": api_key},
            {"contents": [{"role": "user", "parts": parts}], "generationConfig": config},
        )
        candidate = (data.get("candidates") or [{}])[0]
        notes: list[str] = []
        for part in (candidate.get("content") or {}).get("parts") or []:
            if part.get("thought"):
                # Nano Banana thinks before it draws; a thought part can carry
                # a draft image, which is not the answer.
                continue
            blob = part.get("inlineData") or {}
            if blob.get("data"):
                raw = _bytes_from_base64(blob["data"])
                return raw, str(blob.get("mimeType") or _media_type_from_magic(raw) or "image/png")
            if part.get("text"):
                notes.append(str(part["text"]).strip())

        reason = (
            candidate.get("finishReason")
            or (data.get("promptFeedback") or {}).get("blockReason")
            or "no candidate"
        )
        detail = f": {' '.join(notes)}" if notes else ""
        raise RuntimeError(f"{model} returned no image (finish_reason={reason}){detail}")

    async def _resolve_input_images(self, value: Any) -> list[ImageAsset]:
        if value in ("", None):
            return []
        if not isinstance(value, list):
            raise ValueError("input_images must be an array")
        return [await self._resolve_input_image(item) for item in value]

    async def _resolve_input_image(self, item: Any) -> ImageAsset:
        if isinstance(item, str):
            item = {"ref": item}
        if not isinstance(item, dict):
            raise ValueError(
                "each input image must be an object, ref string, path, URL, or base64 data"
            )

        ref = str(item.get("ref") or "").strip()
        if ref:
            if self._image_store is None:
                raise ValueError(f"image ref {ref!r} is unavailable in this session")
            asset = self._image_store.resolve(ref)
            if asset is None:
                available = ", ".join(a.ref for a in self._image_store.recent())
                hint = f" Available refs: {available}" if available else ""
                raise ValueError(f"image ref {ref!r} was not found.{hint}")
            return asset

        data = str(item.get("dataBase64") or item.get("data_base64") or "").strip()
        media_type = str(item.get("mimeType") or item.get("mime_type") or "image/png")
        label = str(item.get("label") or "input image")
        if data:
            data = strip_data_url(data)
            return ImageAsset(
                ref=label,
                data_base64=data,
                media_type=_media_type_from_magic(base64.b64decode(data)) or media_type,
                label=label,
                source="inline",
            )

        path_value = str(item.get("path") or "").strip()
        if path_value:
            path = Path(path_value).expanduser()
            raw = path.read_bytes()
            return ImageAsset(
                ref=path.name,
                data_base64=base64.b64encode(raw).decode("ascii"),
                media_type=_media_type_from_magic(raw)
                or (
                    media_type
                    if item.get("mimeType") or item.get("mime_type")
                    else _media_type_from_path(path)
                ),
                label=label or path.name,
                source="path",
            )

        url = str(item.get("url") or "").strip()
        if url:
            b64, downloaded_media_type = await _download_image_url(url)
            return ImageAsset(
                ref=url,
                data_base64=b64,
                media_type=media_type
                if item.get("mimeType") or item.get("mime_type")
                else downloaded_media_type,
                label=label or url,
                source="url",
            )

        raise ValueError(
            "input image needs one of ref, path, url, dataBase64, or data_base64"
        )

    @staticmethod
    def _file_tuple(asset: ImageAsset, index: int) -> tuple[str, bytes, str]:
        stem = asset.ref.replace("/", "_").replace(" ", "_") or f"input_{index}"
        suffix = _extension_for_media_type(asset.media_type)
        return f"{stem}{suffix}", _bytes_from_base64(asset.data_base64), asset.media_type

    def _make_client(self, api_key: str) -> Any:
        if self._client_factory is not None:
            return self._client_factory(api_key)
        from openai import AsyncOpenAI  # noqa: PLC0415

        return AsyncOpenAI(api_key=api_key, timeout=None)

    @staticmethod
    def _merge_supported_kwargs(
        generate_fn: Any,
        kwargs: dict[str, Any],
        extras: dict[str, Any],
    ) -> None:
        """Use first-class SDK params when present, otherwise extra_body.

        The installed OpenAI SDK can lag the docs. `extra_body` keeps newer
        image parameters reachable without forcing a dependency bump.
        """
        try:
            parameters = set(inspect.signature(generate_fn).parameters)
        except Exception:  # noqa: BLE001
            parameters = set()

        extra_body: dict[str, Any] = {}
        for key, value in extras.items():
            if value in ("", None):
                continue
            if key in parameters:
                kwargs[key] = value
            else:
                extra_body[key] = value

        if extra_body:
            if not parameters or "extra_body" in parameters:
                kwargs["extra_body"] = extra_body
            else:
                kwargs.update(extra_body)
