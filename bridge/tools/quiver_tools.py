"""SVG generation, editing, animation and vectorizing on Quiver's Arrow models.

GPT Image 2.6 can also write SVG through OpenAI's Images API and is offered as
a second model for new artwork. Arrow stays the default: on the same briefs it
drew cleaner geometry and it alone edits, animates and vectorizes.
"""

from __future__ import annotations

import base64
import os
from pathlib import Path
from typing import Any

import httpx

from bridge.tools.base import ImageBlock, TextBlock, ToolDefinition, ToolResult, ToolTier
from bridge.tools.image_store import strip_data_url
from bridge.tools.view_image_tool import _media_type_from_magic

QUIVER_URL = "https://api.quiver.ai/v1/svgs/"
OPENAI_IMAGES_URL = "https://api.openai.com/v1/images/"
DEFAULT_SVG_MODEL = "arrow-2.5"
ARROW_MODELS = ("arrow-2.5", "arrow-2.5-telos")
GPT_SVG_MODEL = "gpt-image-2.6-sunburst"
# The text model that writes the SVG over GPT Image's reference picture. A
# project with SVG model selection must name one; others must not.
GPT_SVG_AUTHOR = "gpt-6.2-sol"
# Arrow 1.1 is gone (404 on 2026-12-27) and Arrow 2 retires on 2027-01-07.
# Quiver reroutes neither, and old transcripts still name them.
RETIRED_MODELS = {
    "arrow-1.1": "arrow-2.5",
    "arrow-1.1-max": "arrow-2.5-telos",
    "arrow-2": "arrow-2.5",
    "arrow-2-telos": "arrow-2.5-telos",
}
OPERATIONS = {
    "create": "generations",
    "edit": "edits",
    "animate": "animations",
    "vectorize": "vectorizations",
}
EFFORTS = ("low", "medium", "high", "xhigh")
MAX_REFERENCES = {"create": 14, "edit": 4}
# Arrow renders (Telos and multi-variation requests above all) can sit in
# Quiver's queue well past a minute under load. The read phase gets five
# minutes; connect stays short so a dead endpoint fails fast.
TIMEOUT = httpx.Timeout(connect=10.0, read=300.0, write=30.0, pool=10.0)


class GenerateSvgTool:
    """Create, edit, animate or vectorize SVGs."""

    def __init__(self, image_store: Any | None = None, project_output_dir: Path | str | None = None) -> None:
        self._image_store = image_store
        self._output_dir = Path(project_output_dir or ".").resolve()

    @property
    def definition(self) -> ToolDefinition:
        return ToolDefinition(
            name="generate_svg",
            summary="Create, edit, animate or vectorize SVG artwork",
            tier=ToolTier.HOT,  # Set as HOT tier so it is immediately available to the model
            description="""Make production-ready SVGs: logos, icons, wordmarks, spot illustrations, technical line art.

Operations:
- create (default): draw from a prompt, with optional reference images.
- edit: change an existing SVG (source). Say "Change only X. Keep the silhouette, layout and
  viewBox unchanged."
- animate: add motion to an existing SVG (source). Name the part that moves, the direction and
  distance, the duration and easing, and whether it loops.
- vectorize: trace a bitmap (source) into an SVG. Use a clean, tightly cropped image.

Write the prompt as a spec: the asset, its use and final size; the style; viewpoint and
composition; the palette, fills and stroke weight; exact text in quotes; what to leave out.
"Icon of a ceramic coffee cup for a 24px toolbar, front three-quarter view, navy and cream, 2-unit
rounded outline, no saucer, no shadow" beats "a coffee icon". For a set, reuse one prompt and
change only the subject. Give each reference one job (palette, silhouette, style).

Photos, painterly art and dense scenes belong in generate_image.""",
            parameters={
                "type": "object",
                "properties": {
                    "prompt": {
                        "type": "string",
                        "description": "What to draw, change or animate. Not used by vectorize.",
                    },
                    "operation": {
                        "type": "string",
                        "enum": list(OPERATIONS),
                        "default": "create",
                    },
                    "source": {
                        "type": "string",
                        "description": (
                            "The SVG to edit or animate, or the bitmap to vectorize: a session "
                            "ref such as img_001 or latest_generated_image, a local path, a URL, "
                            "or SVG markup."
                        ),
                    },
                    "instructions": {
                        "type": "string",
                        "description": "create only: extra style rules, kept apart from the subject (e.g. 'flat monochrome, no gradients').",
                    },
                    "model": {
                        "type": "string",
                        "enum": [*ARROW_MODELS, GPT_SVG_MODEL],
                        "default": DEFAULT_SVG_MODEL,
                        "description": (
                            "arrow-2.5 for most work. arrow-2.5-telos reasons longer: detailed "
                            "illustrations, multi-part diagrams, edits with several constraints. "
                            "gpt-image-2.6-sunburst (create only, one image) as a different take "
                            "or when Quiver is unavailable."
                        ),
                    },
                    "reasoning_effort": {
                        "type": "string",
                        "enum": list(EFFORTS),
                        "description": "Arrow only. Omit for the default; raise it for complex layouts.",
                    },
                    "view_box": {
                        "type": "string",
                        "description": "create and vectorize on Arrow: an exact viewBox, e.g. '0 0 24 24' for an icon grid.",
                    },
                    "n": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": 16,
                        "default": 1,
                        "description": "create on Arrow: number of variations.",
                    },
                    "references": {
                        "type": "array",
                        "items": {
                            "type": "string",
                            "description": "A URL, local path, base64 data string, or session image ref (e.g., 'img_001').",
                        },
                        "description": "Style or content references for create (up to 14) and edit (up to 4).",
                    },
                },
            },
        )

    async def execute(self, call_id: str, arguments: dict[str, Any]) -> ToolResult:
        def fail(message: str) -> ToolResult:
            return ToolResult(call_id=call_id, content=message, is_error=True)

        operation = str(arguments.get("operation") or "create").strip().lower()
        model = str(arguments.get("model") or DEFAULT_SVG_MODEL).strip()
        model = RETIRED_MODELS.get(model, model)
        gpt = model == GPT_SVG_MODEL
        key_name = "OPENAI_API_KEY" if gpt else "QUIVER_API_KEY"

        try:
            if operation not in OPERATIONS:
                raise ValueError(f"operation must be one of: {', '.join(OPERATIONS)}")
            if model not in (*ARROW_MODELS, GPT_SVG_MODEL):
                raise ValueError(f"model must be one of: {', '.join((*ARROW_MODELS, GPT_SVG_MODEL))}")
            if gpt and (operation != "create" or int(arguments.get("n") or 1) != 1):
                raise ValueError(f"{model} only creates one SVG at a time; use arrow-2.5")
            if arguments.get("view_box") and (gpt or operation not in {"create", "vectorize"}):
                raise ValueError("view_box works only for create and vectorize on an Arrow model")
            prompt = str(arguments.get("prompt") or "").strip()
            if not prompt and operation in {"create", "edit"}:
                raise ValueError("'prompt' argument is required.")
            source = str(arguments.get("source") or "").strip()
            if not source and operation != "create":
                raise ValueError(f"operation={operation} needs a source")
            api_key = os.environ.get(key_name, "").strip()
            if not api_key:
                raise ValueError(
                    f"{key_name} environment variable is not set. Please set it in your .env or session environment."
                )
            references = [
                self._resolve(ref)
                for ref in arguments.get("references") or []
                if isinstance(ref, str) and ref.strip()
            ]
            if references and len(references) > MAX_REFERENCES.get(operation, 0):
                raise ValueError(
                    f"operation={operation} takes at most {MAX_REFERENCES.get(operation, 0)} references"
                )
            if gpt:
                payload = await self._gpt_svg(api_key, prompt, arguments.get("instructions"), references)
            else:
                body = self._arrow_body(operation, model, prompt, source, references, arguments)
                payload = await self._arrow(api_key, operation, body)
        except httpx.TimeoutException:
            return fail(
                "The SVG render timed out after 300s (5 min). The renderer is likely overloaded — retry shortly."
            )
        except ValueError as exc:
            return fail(f"Error: {exc}")
        except Exception as exc:  # noqa: BLE001
            return fail(f"Error: SVG generation failed: {exc}")

        return self._result(call_id, operation, model, payload)

    def _arrow_body(
        self,
        operation: str,
        model: str,
        prompt: str,
        source: str,
        references: list[tuple[str, str]],
        arguments: dict[str, Any],
    ) -> dict[str, Any]:
        def quiver_image(resolved: tuple[str, str]) -> dict[str, str]:
            data, media_type = resolved
            return {"url": data} if media_type == "url" else {"base64": data}

        body: dict[str, Any] = {"model": model}
        effort = str(arguments.get("reasoning_effort") or "").strip().lower()
        if effort:
            if effort not in EFFORTS:
                raise ValueError(f"reasoning_effort must be one of: {', '.join(EFFORTS)}")
            body["reasoning_effort"] = effort
        view_box = str(arguments.get("view_box") or "").replace(",", " ").split()
        if view_box:
            try:
                min_x, min_y, width, height = map(float, view_box)
            except ValueError:
                raise ValueError("view_box must be four numbers, for example '0 0 24 24'") from None
            body["attributes"] = {
                "viewBox": {"minX": min_x, "minY": min_y, "width": width, "height": height}
            }

        if operation == "create":
            body |= {"prompt": prompt, "n": int(arguments.get("n") or 1)}
            if arguments.get("instructions"):
                body["instructions"] = str(arguments["instructions"])
            if references:
                body["references"] = [quiver_image(ref) for ref in references]
            return body

        resolved = self._resolve(source)
        is_bitmap = resolved[1] not in {"url", "image/svg+xml"}
        if operation == "vectorize":
            if resolved[1] == "image/svg+xml":
                raise ValueError("the source is already an SVG; use operation=edit")
            body["image"] = quiver_image(resolved)
            return body
        if is_bitmap:
            raise ValueError(f"operation={operation} needs an SVG source; vectorize the bitmap first")
        body["svg_source"] = quiver_image(resolved)
        if prompt:
            body["prompt"] = prompt
        if references:
            body["reference_images"] = [quiver_image(ref) for ref in references]
        return body

    async def _arrow(self, api_key: str, operation: str, body: dict[str, Any]) -> dict[str, Any]:
        async with httpx.AsyncClient() as client:
            response = await client.post(
                QUIVER_URL + OPERATIONS[operation],
                json=body,
                headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
                timeout=TIMEOUT,
            )
        if response.status_code == 200:
            return response.json()
        hint = ""
        if response.status_code == 402:
            hint = (
                " Add credit at https://platform.quiver.ai/billing"
                + (f", or call again with model={GPT_SVG_MODEL}." if operation == "create" else ".")
            )
        raise RuntimeError(f"Quiver answered HTTP {response.status_code}: {_error_text(response)}.{hint}")

    async def _gpt_svg(
        self,
        api_key: str,
        prompt: str,
        instructions: Any,
        references: list[tuple[str, str]],
    ) -> dict[str, Any]:
        if instructions:
            prompt = f"{prompt}\n\n{instructions}"
        fields = {
            "model": GPT_SVG_MODEL,
            "prompt": prompt,
            "output_format": "svg",
            "quality": "medium",
        }
        files = []
        for index, (data, media_type) in enumerate(references, start=1):
            if media_type not in {"image/png", "image/jpeg", "image/webp"}:
                raise ValueError(f"{GPT_SVG_MODEL} takes PNG, JPEG or WebP references given by ref or path")
            name = f"reference_{index}.{media_type.split('/', 1)[1]}"
            files.append(("image[]", (name, base64.b64decode(data), media_type)))

        async def post(author: str | None) -> httpx.Response:
            headers = {"Authorization": f"Bearer {api_key}"}
            async with httpx.AsyncClient() as client:
                if files:
                    form = {**fields, **({"svg[model]": author} if author else {})}
                    return await client.post(
                        OPENAI_IMAGES_URL + "edits", data=form, files=files, headers=headers, timeout=TIMEOUT
                    )
                body = {**fields, **({"svg": {"model": author}} if author else {})}
                return await client.post(
                    OPENAI_IMAGES_URL + "generations", json=body, headers=headers, timeout=TIMEOUT
                )

        response = await post(GPT_SVG_AUTHOR)
        if response.status_code in {400, 404} and _error_param(response).startswith("svg"):
            response = await post(None)
        if response.status_code != 200:
            raise RuntimeError(f"OpenAI answered HTTP {response.status_code}: {_error_text(response)}")
        data = response.json()
        return {
            "data": [
                {"svg": base64.b64decode(item["b64_json"]).decode("utf-8")} for item in data["data"]
            ]
        }

    def _resolve(self, value: str) -> tuple[str, str]:
        """An image or SVG as (base64, media type), or (url, "url")."""
        value = value.strip()
        if value.startswith("<"):
            return base64.b64encode(value.encode("utf-8")).decode("ascii"), "image/svg+xml"
        if value.startswith("data:image/"):
            return strip_data_url(value), value[len("data:") :].split(";", 1)[0]
        if value.startswith(("http://", "https://")):
            return value, "url"
        asset = self._image_store.resolve(value) if self._image_store is not None else None
        if asset is not None:
            return asset.data_base64, asset.media_type
        path = Path(value).expanduser()
        if not path.is_file():
            raise ValueError(f"{value!r} is neither a session image ref nor a file")
        raw = path.read_bytes()
        media_type = _media_type_from_magic(raw) or (
            "image/svg+xml" if path.suffix.lower() == ".svg" else "image/png"
        )
        return base64.b64encode(raw).decode("ascii"), media_type

    def _result(self, call_id: str, operation: str, model: str, payload: dict[str, Any]) -> ToolResult:
        outputs = [out for out in payload.get("data") or [] if out.get("svg")]
        if not outputs:
            return ToolResult(call_id=call_id, content=f"Error: {model} returned no SVG", is_error=True)
        verb = {"create": "generated", "edit": "edited", "animate": "animated", "vectorize": "vectorized"}
        blocks: list[Any] = [
            TextBlock(text=f"Successfully {verb[operation]} {len(outputs)} SVG(s) with {model}.\n")
        ]
        quiver_dir = self._output_dir / "quiver_outputs"
        quiver_dir.mkdir(parents=True, exist_ok=True)

        for idx, out in enumerate(outputs):
            svg_markup = out["svg"]
            file_path = quiver_dir / f"quiver_{call_id}_{idx}.svg"
            file_path.write_text(svg_markup, encoding="utf-8")
            b64_svg = base64.b64encode(svg_markup.encode("utf-8")).decode("ascii")

            ref_text = ""
            if self._image_store is not None:
                saved = self._image_store.add_base64(
                    b64_svg,
                    media_type="image/svg+xml",
                    label=f"generated svg {idx + 1}",
                    source="generate_svg",
                    aliases=("latest_image", "latest_generated_image") if idx == 0 else (),
                )
                ref_text = f" (Ref: `{saved.ref}`)"
            loop = f"\nLoops every {out['loop_period_ms']} ms." if out.get("loop_period_ms") else ""
            blocks.append(
                TextBlock(
                    text=f"\n### SVG {idx + 1}{ref_text}\nSaved to: `{file_path}`{loop}\n\n```xml\n{svg_markup[:300]}...\n```"
                )
            )
            blocks.append(ImageBlock.from_base64(b64_svg, "image/svg+xml"))
        return ToolResult(call_id=call_id, content=blocks)


def _error_body(response: httpx.Response) -> dict[str, Any]:
    """The error object: Quiver's sits at the top level, OpenAI's under `error`."""
    try:
        body = response.json()
    except ValueError:
        return {}
    if not isinstance(body, dict):
        return {}
    nested = body.get("error")
    return nested if isinstance(nested, dict) else body


def _error_text(response: httpx.Response) -> str:
    return str(_error_body(response).get("message") or response.text)[:500].rstrip(".")


def _error_param(response: httpx.Response) -> str:
    return str(_error_body(response).get("param") or "")
