"""The agent against a scripted OpenAI-compatible server: the HTTP bodies it sends and the frames it makes.

The transport is faked, so the real OpenAI client and Pydantic AI model code run.
"""

from __future__ import annotations

import json
from typing import Any

import httpx2
import pytest
from openai import AsyncOpenAI
from pydantic_ai import RunContext

from app.schemas.ai_agent import DoneFrame, ErrorFrame, ToolCallEndFrame
from app.services.ai_agent import agent_service
from app.services.ai_agent.agent_service import PydanticAIAgentService
from app.services.ai_agent.deps import AgentDeps


async def _lookup(ctx: RunContext[AgentDeps], number: int) -> dict[str, int]:
    """Look up a number."""
    if number < 5:
        raise ValueError("number must be 5 or more")
    return {"number": number}


def _sse(*deltas: dict[str, Any], finish: str = "stop") -> httpx2.Response:
    choices = [{"index": 0, "delta": delta, "finish_reason": None} for delta in deltas]
    choices.append({"index": 0, "delta": {}, "finish_reason": finish})
    base = {"id": "c", "object": "chat.completion.chunk", "created": 1, "model": "fake"}
    lines = [f"data: {json.dumps({**base, 'choices': [choice]})}\n\n" for choice in choices]
    return httpx2.Response(
        200,
        headers={"content-type": "text/event-stream"},
        content="".join(lines) + "data: [DONE]\n\n",
    )


def _say(text: str) -> httpx2.Response:
    return _sse({"role": "assistant", "content": text})


def _call(call_id: str, name: str, arguments: str) -> httpx2.Response:
    function = {"name": name, "arguments": arguments}
    call = {"index": 0, "id": call_id, "type": "function", "function": function}
    return _sse({"role": "assistant", "tool_calls": [call]}, finish="tool_calls")


@pytest.fixture
def ask(monkeypatch):
    """Run one question against the scripted answers; return the frames and the request bodies."""

    async def _ask(*answers: httpx2.Response) -> tuple[list[Any], list[dict[str, Any]]]:
        queue, bodies = list(answers), []

        def handler(request: httpx2.Request) -> httpx2.Response:
            bodies.append(json.loads(request.content))
            return queue.pop(0)

        client = AsyncOpenAI(
            base_url="http://model.test/v1",
            api_key="test",
            max_retries=5,
            http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(handler)),
        )
        monkeypatch.setattr(agent_service, "_agnes_client", lambda: client)
        monkeypatch.setattr(
            agent_service, "get_tools_for_role", lambda _role: [("lookup", _lookup, "Look up")]
        )
        service = PydanticAIAgentService(model="fake")
        frames = [
            frame
            async for frame in service.stream_events(
                "question", None, [], None, db=object(), user_role="guest"
            )
        ]
        assert not queue, "the agent stopped before it read every answer"
        return frames, bodies

    return _ask


async def test_a_refused_tool_call_is_a_failed_frame_and_the_model_can_correct_it(ask):
    frames, bodies = await ask(
        _call("a", "lookup", '{"number": 1}'),
        _call("b", "lookup", '{"number": 9}'),
        _say("done"),
    )

    ends = [f.data for f in frames if isinstance(f, ToolCallEndFrame)]
    assert [(end.call_id, end.tool, end.success) for end in ends] == [
        ("a", "lookup", False),
        ("b", "lookup", True),
    ]
    assert isinstance(frames[-1], DoneFrame)
    assert frames[-1].data.response_text == "done"

    refusal, result = [m for m in bodies[-1]["messages"] if m["role"] == "tool"]
    assert refusal["tool_call_id"] == "a" and "number must be 5 or more" in refusal["content"]
    assert result["tool_call_id"] == "b" and json.loads(result["content"]) == {"number": 9}


async def test_arguments_of_the_wrong_type_and_an_unknown_tool_are_failed_frames(ask):
    frames, _ = await ask(
        _call("a", "lookup", '{"number": "abc"}'), _call("b", "nothing", "{}"), _say("done")
    )

    ends = [f.data for f in frames if isinstance(f, ToolCallEndFrame)]
    assert [end.success for end in ends] == [False, False]
    assert isinstance(frames[-1], DoneFrame)


async def test_system_messages_come_before_the_first_user_message(ask):
    """An empty answer makes Pydantic AI ask again; that text must not be a late system message."""
    frames, bodies = await ask(_say(""), _say("done"))

    assert frames[-1].data.response_text == "done"
    roles = [message["role"] for message in bodies[-1]["messages"]]
    assert "system" not in roles[roles.index("user") :]


async def test_a_busy_model_server_is_asked_again_and_a_bad_request_ends_in_the_error_frame(ask):
    busy = httpx2.Response(429, headers={"retry-after": "0"}, json={"error": {"message": "busy"}})
    frames, bodies = await ask(busy, _say("done"))
    assert isinstance(frames[-1], DoneFrame) and len(bodies) == 2

    frames, bodies = await ask(httpx2.Response(400, json={"error": {"message": "bad"}}))
    assert isinstance(frames[-1], ErrorFrame) and len(bodies) == 1
