"""generate_image on the models that answer over plain REST: Google's Nano
Banana, Meta's Muse Image and xAI's Grok Imagine.

Every test is hermetic: httpx.MockTransport stands in for the provider and the
assertions are on the JSON it receives. Grok's shapes were exercised live on
2026-12-27. Google's were accepted by its request parser the same day, with no
render, because the key was dead; Meta's follow its docs.
"""

from __future__ import annotations

import base64
import io
import json

import httpx
import pytest
from PIL import Image

import bridge.tools.image_generation_tool as image_generation_tool
from bridge.tools.image_generation_tool import GenerateImageTool
from engine.google_provider import GoogleProvider
from engine.types import ImageBlock

NB3 = "gemini-nano-banana-3"
NB21 = "gemini-nano-banana-2.1"
MUSE = "muse-image-2.0"
GROK = "grok-imagine-image-2.0"


def _image(fmt="PNG", size=(8, 8), color="red", mode="RGB") -> bytes:
    buffer = io.BytesIO()
    Image.new(mode, size, color).save(buffer, format=fmt)
    return buffer.getvalue()


def _b64(raw: bytes) -> str:
    return base64.b64encode(raw).decode("ascii")


PNG = _image()
JPEG = _image("JPEG")
SOURCE = {"dataBase64": _b64(PNG)}


@pytest.fixture(autouse=True)
def isolate_image_environment(monkeypatch, tmp_path) -> None:
    for name in ("OPENAI_API_KEY", "GEMINI_API_KEY", "META_API_KEY"):
        monkeypatch.setenv(name, "test-key")
    monkeypatch.setenv("GROK_API_KEY", "xai-test-key")
    # The xAI resolver also reads ./.env, and a checkout may hold a real one.
    monkeypatch.delenv("XAI_API_KEY", raising=False)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("FREYJA_IMAGE_OUTPUT_DIR", str(tmp_path / "generated"))
    monkeypatch.delenv("FREYJA_IMAGE_MODEL", raising=False)


def _part(raw=PNG, mime="image/png", **extra):
    return {"inlineData": {"mimeType": mime, "data": _b64(raw)}, **extra}


def _candidate(*parts, finish="STOP"):
    return {"candidates": [{"content": {"parts": list(parts)}, "finishReason": finish}]}


class Api:
    """One fake provider: records each request and gives the same answer."""

    def __init__(self, answer, status=200):
        self.requests = []
        self.answer, self.status = answer, status
        self.tool = GenerateImageTool(http_transport=httpx.MockTransport(self._respond))

    def _respond(self, request):
        self.requests.append(request)
        return httpx.Response(self.status, json=self.answer)

    async def run(self, **arguments):
        return await self.tool.execute("c", {"prompt": "a lighthouse", **arguments})

    @property
    def body(self):
        return json.loads(self.requests[-1].content)


def _google(*parts, **kwargs):
    return Api(_candidate(*(parts or (_part(),))), **kwargs)


def _images_api(raw=JPEG):
    return Api({"data": [{"b64_json": _b64(raw)}]})


# ── Nano Banana ──────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_nano_banana_3_request() -> None:
    api = _google()

    result = await api.run(
        model=NB3, size="16:9", quality="high", background="transparent", complexity="high"
    )

    assert not result.is_error, result.content
    request = api.requests[0]
    assert request.url.path == f"/v1beta/models/{NB3}:generateContent"
    assert request.headers["x-goog-api-key"] == "test-key"
    assert "key=" not in str(request.url)
    assert api.body == {
        "contents": [{"role": "user", "parts": [{"text": "a lighthouse"}]}],
        "generationConfig": {
            "responseModalities": ["TEXT", "IMAGE"],
            "imageConfig": {"imageSize": "2K", "aspectRatio": "16:9", "background": "TRANSPARENT"},
            "thinkingConfig": {"thinkingLevel": "HIGH"},
        },
    }
    assert f"Generated image with {NB3} (16:9 at 2K, 8x8 px" in result.content[0].text


@pytest.mark.parametrize(
    ("size", "quality", "model", "expected"),
    [
        ("auto", "auto", NB3, (None, "1K")),
        ("auto", "max", NB3, (None, "4K")),
        ("1:8", "high", NB3, ("1:8", "2K")),
        ("1:8", "high", NB21, ("9:16", "2K")),  # 2.1 is only given the classic ratios
        # Pixels pick the smallest tier that covers their area, whatever quality says.
        ("1024x1024", "max", NB3, ("1:1", "1K")),
        ("1280x720", "auto", NB3, ("16:9", "1K")),
        ("1920x1080", "auto", NB3, ("16:9", "2K")),
        ("3840x2160", "low", NB3, ("16:9", "4K")),
        ("7680x4320", "auto", NB3, ("16:9", "8K")),
        ("7680x4320", "auto", NB21, ("16:9", "4K")),
    ],
)
def test_size_and_quality_map_to_ratio_and_tier(size, quality, model, expected) -> None:
    parsed = image_generation_tool._parse_size(size)
    assert image_generation_tool._gemini_render_plan(parsed, quality, model) == expected


@pytest.mark.asyncio
async def test_a_mask_reaches_google_white_where_editable() -> None:
    api = _google()
    mask = Image.new("RGBA", (8, 8), (0, 0, 0, 255))
    mask.putpixel((3, 3), (0, 0, 0, 0))  # OpenAI's convention: transparent is editable
    buffer = io.BytesIO()
    mask.save(buffer, format="PNG")

    result = await api.run(
        model=NB3,
        prompt="swap the cup in @Image1 for the one in @Image2",
        input_images=[SOURCE, SOURCE],
        mask_image={"dataBase64": _b64(buffer.getvalue())},
    )

    assert not result.is_error, result.content
    text, base, reference, sent_mask = api.body["contents"][0]["parts"]
    assert text["text"] == "swap the cup in Image 1 for the one in Image 2"
    assert base["imageMetadata"] == {"referenceType": "BASE_IMAGE"}
    assert "imageMetadata" not in reference
    assert sent_mask["imageMetadata"] == {"referenceType": "MASK"}
    with Image.open(io.BytesIO(base64.b64decode(sent_mask["inlineData"]["data"]))) as sent:
        assert (sent.getpixel((3, 3)), sent.getpixel((0, 0))) == (255, 0)


@pytest.mark.asyncio
async def test_upscale_sends_the_image_alone_and_picks_the_model(monkeypatch) -> None:
    """Google answers 400 to an upscale that carries text or a ratio."""
    monkeypatch.setenv("FREYJA_IMAGE_MODEL", "gpt-image-2.6-flare")
    api = _google()

    result = await api.run(upscale_to="4K", input_images=[SOURCE], size="16:9")

    assert not result.is_error, result.content
    assert f"/{NB3}:" in str(api.requests[0].url)
    assert [list(part) for part in api.body["contents"][0]["parts"]] == [["inlineData"]]
    assert api.body["generationConfig"]["imageConfig"] == {"task": "UPSCALE", "imageSize": "4K"}

    result = await api.run(upscale_to="4K")
    assert result.is_error and "one input image" in result.content
    assert len(api.requests) == 1


@pytest.mark.asyncio
async def test_a_draft_in_a_thought_part_is_not_the_answer() -> None:
    api = _google(_part(b"draft", thought=True), _part(JPEG, "image/jpeg"))

    result = await api.run(model=NB3)

    assert base64.b64decode(result.content[1].data) == JPEG
    # The model's own format stands unless the caller asks for one.
    assert result.content[1].media_type == "image/jpeg"

    result = await api.run(model=NB3, output_format="png")
    assert base64.b64decode(result.content[1].data).startswith(b"\x89PNG")


@pytest.mark.parametrize(
    ("answer", "words"),
    [
        (
            _candidate({"text": "I can't draw that one."}, finish="IMAGE_SAFETY"),
            ("IMAGE_SAFETY", "I can't draw that one."),
        ),
        ({"candidates": [{"finishReason": "IMAGE_RECITATION"}]}, ("IMAGE_RECITATION",)),
        ({"promptFeedback": {"blockReason": "PROHIBITED_CONTENT"}}, ("PROHIBITED_CONTENT",)),
    ],
)
@pytest.mark.asyncio
async def test_no_image_reports_the_reason_and_the_models_words(answer, words) -> None:
    result = await Api(answer).run(model=NB3)

    assert result.is_error
    assert all(word in result.content for word in words)


# ── Muse Image and Grok Imagine ──────────────────────────────────────────


@pytest.mark.asyncio
async def test_muse_generates_and_edits() -> None:
    api = _images_api(_image("WEBP"))

    result = await api.run(model=MUSE, size="16:9", quality="max")
    assert not result.is_error, result.content
    assert str(api.requests[0].url) == "https://api.meta.ai/v1/images/generations"
    assert api.requests[0].headers["authorization"] == "Bearer test-key"
    # Muse rejects fields it does not know, so quality stays behind.
    assert api.body == {"model": MUSE, "prompt": "a lighthouse", "size": "2048x1152"}
    assert result.content[1].media_type == "image/webp"

    await api.run(model=MUSE, prompt="the fox from @image1", input_images=[SOURCE], output_format="png")
    assert str(api.requests[1].url).endswith("/images/edits")
    assert api.body == {
        "model": MUSE,
        "prompt": "the fox from @Image1",
        "size": "auto",
        "output_format": "png",
        "images": [{"image_url": f"data:image/png;base64,{_b64(PNG)}"}],
    }


@pytest.mark.asyncio
async def test_grok_generates_and_edits() -> None:
    api = _images_api()

    result = await api.run(model=GROK, size="1920x1080", quality="xhigh")
    assert not result.is_error, result.content
    assert str(api.requests[0].url) == "https://api.x.ai/v1/images/generations"
    assert api.requests[0].headers["authorization"] == "Bearer xai-test-key"
    assert api.body == {
        "model": GROK,
        "prompt": "a lighthouse",
        "aspect_ratio": "16:9",
        "resolution": "2k",
        "quality": "medium",
        "response_format": "b64_json",
    }

    # 4:5 is a 422 at xAI, so the nearest ratio goes instead; tags count from 0.
    await api.run(
        model=GROK, prompt="put @Image2 beside @Image1", input_images=[SOURCE, SOURCE], size="4:5"
    )
    assert str(api.requests[1].url).endswith("/images/edits")
    assert api.body["prompt"] == "put <IMAGE_1> beside <IMAGE_0>"
    assert api.body["aspect_ratio"] == "3:4"
    assert (api.body["resolution"], api.body["quality"]) == ("1k", "auto")
    assert [image["type"] for image in api.body["images"]] == ["image_url", "image_url"]


# ── what every REST model shares ─────────────────────────────────────────


@pytest.mark.asyncio
async def test_a_provider_refusal_reaches_the_agent_in_its_own_words() -> None:
    api = Api({"error": {"code": "billing_not_configured", "message": "resolve a billing issue"}}, 402)

    result = await api.run(model=MUSE)

    assert result.is_error
    assert "402" in result.content and "resolve a billing issue" in result.content


@pytest.mark.parametrize(
    ("model", "missing"),
    [(NB3, "GEMINI_API_KEY"), (MUSE, "META_API_KEY"), (GROK, "GROK_API_KEY")],
)
@pytest.mark.asyncio
async def test_each_model_needs_its_own_key_only(monkeypatch, model, missing) -> None:
    monkeypatch.delenv("OPENAI_API_KEY")
    api = _google() if model == NB3 else _images_api()
    assert not (await api.run(model=model)).is_error

    monkeypatch.delenv(missing)
    result = await api.run(model=model)
    assert result.is_error and missing in result.content
    assert len(api.requests) == 1


@pytest.mark.parametrize(
    ("model", "arguments", "word"),
    [
        (NB21, {"background": "transparent"}, "transparent"),
        (NB21, {"input_images": [SOURCE], "mask_image": SOURCE}, "mask_image"),
        (NB3, {"output_format": "gif"}, "gif"),
        (NB3, {"input_images": [SOURCE], "markup_image": SOURCE}, "markup_image"),
        (NB3, {"input_images": [SOURCE] * 15}, "at most 14"),
        (NB3, {"size": "big"}, "size"),
        (MUSE, {"upscale_to": "4K", "input_images": [SOURCE]}, "upscale"),
        (MUSE, {"size": "256x256"}, "size"),
        (MUSE, {"input_images": [SOURCE] * 11}, "at most 10"),
        (GROK, {"background": "transparent"}, "transparent"),
        (GROK, {"input_images": [SOURCE] * 6}, "at most 5"),
    ],
)
@pytest.mark.asyncio
async def test_unsupported_options_are_refused_before_any_request(model, arguments, word) -> None:
    api = _google()

    result = await api.run(model=model, **arguments)

    assert result.is_error and word in result.content
    assert api.requests == []


def test_a_gif_result_reaches_a_gemini_chat_model_as_png() -> None:
    """Gemini reads no GIF, and generate_image can now put one in the transcript."""
    gif = ImageBlock.from_base64(_b64(_image("GIF")), "image/gif")

    blob = GoogleProvider._image_block_to_function_response_blob(gif)

    assert blob.mime_type == "image/png"
    assert blob.data.startswith(b"\x89PNG")
