"""generate_svg: what each operation sends to Quiver or OpenAI, how sources resolve, and what comes back."""

import base64
import io
import json

import httpx
import pytest
from PIL import Image

from bridge.tools import quiver_tools
from bridge.tools.image_store import SessionImageStore
from bridge.tools.quiver_tools import GenerateSvgTool
from engine.types import ImageBlock

SVG = '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24"><rect width="24" height="24"/></svg>'
SVG_B64 = base64.b64encode(SVG.encode()).decode()


def _png_b64() -> str:
    buffer = io.BytesIO()
    Image.new("RGB", (4, 4), "red").save(buffer, format="PNG")
    return base64.b64encode(buffer.getvalue()).decode()


@pytest.fixture
def api(monkeypatch, tmp_path):
    """The tool with both keys set, and a queue of answers for its requests."""

    class Api:
        requests: list[httpx.Request] = []
        answers: list[httpx.Response] = []
        store = SessionImageStore()
        tool = GenerateSvgTool(image_store=store, project_output_dir=tmp_path)

        async def run(self, **arguments):
            return await self.tool.execute("call", arguments)

        @property
        def body(self):
            return json.loads(self.requests[-1].content)

    api = Api()
    api.requests, api.answers = [], []

    def respond(request):
        api.requests.append(request)
        return api.answers.pop(0) if api.answers else httpx.Response(200, json={"data": [{"svg": SVG}]})

    real = httpx.AsyncClient
    monkeypatch.setattr(
        quiver_tools.httpx, "AsyncClient", lambda: real(transport=httpx.MockTransport(respond))
    )
    monkeypatch.setenv("QUIVER_API_KEY", "quiver-key")
    monkeypatch.setenv("OPENAI_API_KEY", "openai-key")
    return api


@pytest.mark.asyncio
async def test_create_sends_the_brief_and_stores_every_svg(api, tmp_path) -> None:
    api.answers = [httpx.Response(200, json={"data": [{"svg": SVG}, {"svg": SVG}]})]
    png = _png_b64()
    ref = api.store.add_base64(png, "image/png").ref

    result = await api.run(
        prompt="a boat",
        instructions="flat",
        n=2,
        view_box="0 0 24 24",
        reasoning_effort="high",
        references=[ref, "https://example.com/style.jpg"],
    )

    assert not result.is_error, result.content
    request = api.requests[0]
    assert str(request.url) == "https://api.quiver.ai/v1/svgs/generations"
    assert request.headers["authorization"] == "Bearer quiver-key"
    assert api.body == {
        "model": "arrow-2.5",
        "prompt": "a boat",
        "instructions": "flat",
        "n": 2,
        "reasoning_effort": "high",
        "attributes": {"viewBox": {"minX": 0, "minY": 0, "width": 24, "height": 24}},
        "references": [{"base64": png}, {"url": "https://example.com/style.jpg"}],
    }
    assert (tmp_path / "quiver_outputs" / "quiver_call_1.svg").read_text() == SVG
    assert [b.media_type for b in result.content if isinstance(b, ImageBlock)] == ["image/svg+xml"] * 2
    assert api.store.resolve("latest_generated_image").media_type == "image/svg+xml"


@pytest.mark.parametrize("source", ["markup", "ref", "path"])
@pytest.mark.asyncio
async def test_edit_and_animate_take_an_svg_from_anywhere(api, tmp_path, source) -> None:
    api.store.add_base64(SVG_B64, "image/svg+xml", aliases=("latest_generated_image",))
    (tmp_path / "in.svg").write_text(SVG)
    value = {"markup": SVG, "ref": "latest_generated_image", "path": str(tmp_path / "in.svg")}[source]

    for operation, endpoint in (("edit", "edits"), ("animate", "animations")):
        result = await api.run(operation=operation, source=value, prompt="change only the fill")
        assert not result.is_error, result.content
        assert api.requests[-1].url.path == f"/v1/svgs/{endpoint}"
        assert api.body == {
            "model": "arrow-2.5",
            "prompt": "change only the fill",
            "svg_source": {"base64": SVG_B64},
        }


@pytest.mark.asyncio
async def test_vectorize_takes_a_bitmap(api) -> None:
    ref = api.store.add_base64(_png_b64(), "image/png").ref

    assert not (await api.run(operation="vectorize", source=ref)).is_error
    assert api.requests[0].url.path == "/v1/svgs/vectorizations"
    assert api.body == {"model": "arrow-2.5", "image": {"base64": _png_b64()}}


@pytest.mark.parametrize(
    ("asked", "sent"),
    [("arrow-1.1", "arrow-2.5"), ("arrow-1.1-max", "arrow-2.5-telos"), ("arrow-2", "arrow-2.5")],
)
@pytest.mark.asyncio
async def test_a_retired_arrow_id_runs_on_its_replacement(api, asked, sent) -> None:
    """Quiver took arrow-1.1 away and answers 404 for it; the tool had it as its default."""
    assert not (await api.run(prompt="x", model=asked)).is_error
    assert api.body["model"] == sent


@pytest.mark.asyncio
async def test_gpt_image_writes_svg_and_drops_the_author_a_project_may_not_name(api) -> None:
    answer = httpx.Response(200, json={"data": [{"b64_json": SVG_B64}]})
    refusal = httpx.Response(400, json={"error": {"message": "not enabled", "param": "svg.model"}})
    api.answers = [refusal, answer]

    result = await api.run(prompt="a boat", model="gpt-image-2.6-sunburst")

    assert not result.is_error, result.content
    first, second = (json.loads(request.content) for request in api.requests)
    assert first.pop("svg") == {"model": quiver_tools.GPT_SVG_AUTHOR}
    assert first == second
    assert second["output_format"] == "svg"
    assert api.requests[0].headers["authorization"] == "Bearer openai-key"

    api.answers = [httpx.Response(200, json={"data": [{"b64_json": SVG_B64}]})]
    ref = api.store.add_base64(_png_b64(), "image/png").ref
    assert not (await api.run(prompt="x", model="gpt-image-2.6-sunburst", references=[ref])).is_error
    assert api.requests[-1].url.path == "/v1/images/edits"
    assert b'name="svg[model]"' in api.requests[-1].content


@pytest.mark.asyncio
async def test_no_credit_names_the_other_model(api) -> None:
    api.answers = [httpx.Response(402, json={"code": "insufficient_credits", "message": "Insufficient credits"})]

    result = await api.run(prompt="a boat")

    assert result.is_error
    assert "Insufficient credits" in result.content and "gpt-image-2.6-sunburst" in result.content


@pytest.mark.parametrize(
    ("arguments", "words"),
    [
        ({}, "'prompt' argument is required"),
        ({"operation": "edit", "prompt": "x"}, "needs a source"),
        ({"operation": "edit", "prompt": "x", "source": "png"}, "vectorize the bitmap first"),
        ({"operation": "vectorize", "source": SVG}, "already an SVG"),
        ({"prompt": "x", "references": ["img_404"]}, "neither a session image ref nor a file"),
        ({"prompt": "x", "view_box": "24 24"}, "four numbers"),
        ({"prompt": "x", "view_box": "0 0 24 24", "model": "gpt-image-2.6-sunburst"}, "only for create"),
        ({"prompt": "x", "n": 3, "model": "gpt-image-2.6-sunburst"}, "one SVG at a time"),
    ],
)
@pytest.mark.asyncio
async def test_bad_calls_are_refused_before_any_request(api, arguments, words) -> None:
    if arguments.get("source") == "png":
        arguments = {**arguments, "source": api.store.add_base64(_png_b64(), "image/png").ref}

    result = await api.run(**arguments)

    assert result.is_error and words in result.content
    assert api.requests == []


@pytest.mark.asyncio
async def test_a_missing_key_is_named(api, monkeypatch) -> None:
    monkeypatch.delenv("QUIVER_API_KEY")
    result = await api.run(prompt="x")
    assert result.is_error and "QUIVER_API_KEY" in result.content
