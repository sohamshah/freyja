"""OpenAI function-call arguments survive a stream that sends no deltas, and
unreadable arguments fail the call with an error instead of running the tool
with nothing."""

from types import SimpleNamespace as NS

import pytest

from engine.openai_provider import OpenAIConfig, OpenAIProvider
from engine.tools import SimpleTool, ToolRegistry
from engine.types import Message, ToolCall

ARGS = '{"tool_name": "read_file", "arguments": {"path": "a.txt"}}'


def _call(arguments: str = "") -> NS:
    return NS(type="function_call", id="fc_1", call_id="call_1", name="call_tool", arguments=arguments)


async def _stream(events):
    for event in events:
        yield event


@pytest.mark.parametrize("final_event", ["arguments.done", "item.done", "completed only"])
async def test_arguments_arrive_without_deltas(monkeypatch, final_event: str) -> None:
    provider = OpenAIProvider(OpenAIConfig(api_key="test", model="gpt-6.2-astra-ultrafast"))
    events = [NS(type="response.output_item.added", item=_call())]
    if final_event == "arguments.done":
        events.append(NS(type="response.function_call_arguments.done", item_id="fc_1", arguments=ARGS))
    elif final_event == "item.done":
        events.append(NS(type="response.output_item.done", item=_call(ARGS)))
    events.append(NS(
        type="response.completed",
        response=NS(model="gpt-6.2-astra", status="completed", usage=None, output=[_call(ARGS)]),
    ))

    async def create(**params):
        return _stream(events)

    monkeypatch.setattr(provider._async_client.responses, "create", create)
    response = await provider.stream_to_response([Message(role="user", content="go")])

    assert [(c.id, c.name, c.arguments) for c in response.tool_calls] == [
        ("call_1", "call_tool", {"tool_name": "read_file", "arguments": {"path": "a.txt"}})
    ]


async def test_unreadable_arguments_answer_with_an_error_and_do_not_run_the_tool() -> None:
    ran: list[dict] = []
    registry = ToolRegistry()
    registry.register(SimpleTool(name="call_tool", description="d", parameters={}, handler=lambda **kw: ran.append(kw) or "ok"))
    provider = OpenAIProvider(OpenAIConfig(api_key="test", model="gpt-6.1-sol"))
    _, calls, _ = provider._parse_output_items([_call('{"tool_name": "read_fi')])

    result = await registry.execute(ToolCall(id=calls[0].id, name=calls[0].name, arguments=calls[0].arguments))

    assert result.is_error
    assert "not valid JSON" in result.content and "did not run" in result.content
    assert ran == []
