"""Cerebras, Fireworks and Z.ai report tool-call arguments that are not a JSON
object as the OpenAI provider does (parse_tool_arguments), so the registry
answers the call with an error instead of running the tool with no arguments."""

from types import SimpleNamespace as NS

import pytest

from engine.cerebras_provider import CerebrasConfig, CerebrasProvider
from engine.fireworks_provider import FireworksConfig, FireworksProvider
from engine.types import INVALID_ARGUMENTS_KEY, Message
from engine.zai_provider import ZaiConfig, ZaiProvider

BROKEN = '{"path": "a.txt", "conte'

PROVIDERS = {
    "cerebras": lambda: CerebrasProvider(CerebrasConfig(api_key="test")),
    "fireworks": lambda: FireworksProvider(FireworksConfig(api_key="test")),
    "zai": lambda: ZaiProvider(ZaiConfig(api_key="test")),
}


def _function(arguments: str) -> NS:
    return NS(name="write_file", arguments=arguments)


async def _stream():
    for part in (BROKEN[:10], BROKEN[10:]):
        call = NS(index=0, id="call_1", function=_function(part))
        delta = NS(content=None, reasoning_content=None, tool_calls=[call])
        yield NS(usage=None, choices=[NS(delta=delta, finish_reason=None)])


@pytest.mark.parametrize("name", PROVIDERS)
@pytest.mark.parametrize("path", ["stream_to_response", "complete_async"])
async def test_broken_arguments_reach_the_registry_as_invalid(monkeypatch, name: str, path: str) -> None:
    provider = PROVIDERS[name]()

    async def create(**params):
        if params.get("stream"):
            return _stream()
        message = NS(
            content="",
            reasoning_content=None,
            tool_calls=[NS(id="call_1", function=_function(BROKEN))],
        )
        return NS(choices=[NS(message=message, finish_reason="tool_calls")], usage=None, model="m")

    monkeypatch.setattr(provider._async_client.chat.completions, "create", create)
    response = await getattr(provider, path)([Message(role="user", content="go")])

    [call] = response.tool_calls
    assert call.name == "write_file"
    assert "not valid JSON" in call.arguments[INVALID_ARGUMENTS_KEY]["error"]
    assert call.arguments[INVALID_ARGUMENTS_KEY]["raw"] == BROKEN
