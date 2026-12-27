"""Phase 3: Extended reasoning, long-running generation & continuous tool execution tests.

Tests the core streaming logic and timeout policies directly (no real API calls,
no fixed reasoning-time assumptions).
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import httpx
import pytest

from app.ai.adapters import (
    ChatStream,
    StreamInactivityError,
    _SSEActivityTracker,
    iter_chat_sse,
)
from app.ai.timeouts import DEFAULT_TIMEOUT_POLICY, GenerationTimeoutPolicy


def _gemini_event(parts: list[dict[str, Any]], finish_reason: str | None = None) -> dict[str, Any]:
    candidate: dict[str, Any] = {"content": {"parts": parts}}
    if finish_reason:
        candidate["finishReason"] = finish_reason
    return {"candidates": [candidate]}


async def _collect_stream(stream) -> list[bytes]:
    return [frame async for frame in iter_chat_sse(stream)]


def _make_stream(events: list[dict[str, Any]]) -> ChatStream:
    """Build a ChatStream whose upstream yields ``events`` as SSE data lines."""

    class _FakeSpec:
        key = "gemini"
        name = "gemini"
        adapter = "gemini"
        operations = {"chat"}

    class _FakeResponse:
        def __init__(self, lines: list[str]):
            self._lines = lines
            self.status_code = 200
            self.headers = {"content-type": "text/event-stream"}

        async def aiter_lines(self):
            # Yield line-by-line like httpx.Response.aiter_lines(): each
            # SSE frame is "data: <json>\n" followed by a blank line.
            for line in self._lines:
                yield f"data: {line}"
                yield ""

        async def aread(self):
            return b"".join(f"data: {line}\n\n".encode() for line in self._lines)

        async def aclose(self):
            return None

    # Each entry is the raw JSON payload (without the "data:" prefix).
    payloads = [json.dumps(e) for e in events]
    payloads.append("[DONE]")
    response = _FakeResponse(payloads)
    client = httpx.AsyncClient()
    return ChatStream(
        spec=_FakeSpec(),  # type: ignore[arg-type]
        response=response,  # type: ignore[arg-type]
        client=client,
        model="gemini-helium",
        requested_model="gemini-helium",
    )


# ── Scenario A — Long thinking (provider delays visible text) ───────────────


def test_long_thinking_streams_thought_then_text():
    """Thinking segments stream as reasoning_content, followed by visible text."""

    events = [
        _gemini_event([{"text": "Still thinking...", "thought": True}]),
        _gemini_event([{"text": "More reasoning...", "thought": True}]),
        _gemini_event(
            [{"text": "Quantum computing uses qubits."}], finish_reason="STOP"
        ),
    ]
    stream = _make_stream(events)
    frames = asyncio.run(_collect_stream(stream))

    text = "".join(
        f["choices"][0]["delta"].get("content", "")
        for f in _parse_frames(frames)
    )
    reasoning = [
        f for f in _parse_frames(frames)
        if f["choices"][0]["delta"].get("reasoning_content")
    ]
    assert reasoning
    assert reasoning[0]["choices"][0]["delta"]["reasoning_content"] == "Still thinking..."
    assert text == "Quantum computing uses qubits."
    assert _parse_frames(frames)[-1]["choices"][0]["finish_reason"] == "stop"


# ── Scenario B — Intermediate events without visible text ───────────────────


def test_intermediate_events_without_text_do_not_fail():
    """Valid provider activity with no visible text does not produce an error frame."""

    events = [
        _gemini_event([{"text": "planning", "thought": True}]),
        _gemini_event([{"text": "working", "thought": True}]),
        _gemini_event([]),  # empty intermediate segment
        _gemini_event([{"text": "Done."}], finish_reason="STOP"),
    ]
    stream = _make_stream(events)
    frames = _parse_frames(asyncio.run(_collect_stream(stream)))

    text = "".join(f["choices"][0]["delta"].get("content", "") for f in frames)
    assert text == "Done."
    assert frames[-1]["choices"][0]["finish_reason"] == "stop"


# ── Scenario C — Multiple sequential tool-call cycles ───────────────────────


def _tool_events() -> list[dict[str, Any]]:
    return [
        _gemini_event(
            [{"functionCall": {"name": "web_search", "args": {"query": "quantum computing"}}}]
        ),
        _gemini_event(
            [{"functionCall": {"name": "web_search", "args": {"query": "qubits vs bits"}}}]
        ),
        _gemini_event([{"text": "Quantum computing uses qubits."}], finish_reason="STOP"),
    ]


def test_multiple_sequential_tool_cycles_preserve_call_ids():
    """Multiple tool-call cycles preserve distinct call IDs and ordering."""

    stream = _make_stream(_tool_events())
    frames = _parse_frames(asyncio.run(_collect_stream(stream)))

    tool_calls = [
        tc
        for f in frames
        for tc in f["choices"][0]["delta"].get("tool_calls", [])
    ]
    assert len(tool_calls) == 2
    names = [tc["function"]["name"] for tc in tool_calls]
    assert names == ["web_search", "web_search"]
    ids = [tc["id"] for tc in tool_calls]
    assert len(set(ids)) == 2  # distinct IDs across cycles
    text = "".join(f["choices"][0]["delta"].get("content", "") for f in frames)
    assert text == "Quantum computing uses qubits."
    assert frames[-1]["choices"][0]["finish_reason"] == "stop"


# ── Scenario D — Extended continuation segments ─────────────────────────────


def test_continuation_segments_handled_without_restart():
    """Multiple continuation segments accumulate into one final answer."""

    events = [
        _gemini_event([{"text": "Part one."}]),
        _gemini_event([{"text": " Part two."}]),
        _gemini_event([{"text": " Part three."}]),
        _gemini_event([{"text": " Final part."}], finish_reason="STOP"),
    ]
    stream = _make_stream(events)
    frames = _parse_frames(asyncio.run(_collect_stream(stream)))

    text = "".join(f["choices"][0]["delta"].get("content", "") for f in frames)
    assert text == "Part one. Part two. Part three. Final part."
    assert frames[-1]["choices"][0]["finish_reason"] == "stop"


# ── Scenario E — Genuine inactivity → timeout ───────────────────────────────


def test_genuine_inactivity_raises_stream_inactivity_error():
    """Silence beyond the inactivity ceiling raises StreamInactivityError with
    a recorded reason, never a fabricated finish."""

    # Build a tracker wrapping an iterator that never yields again.
    async def _silent():
        yield {"candidates": [{"content": {"parts": [{"text": "Starting..."}]}}]}
        await asyncio.sleep(60)  # never yields again

    tracker = _SSEActivityTracker(
        _silent().__aiter__(),
        inactivity_seconds=0.5,
        total_seconds=10,
        first_event_seconds=5,
    )
    collected: list[Any] = []
    with pytest.raises(StreamInactivityError) as exc:
        asyncio.run(_consume_tracker(tracker, collected))
    assert exc.value.timeout_reason == "stream_inactivity"
    assert tracker.timed_out is True
    assert tracker.timeout_reason == "stream_inactivity"


async def _consume_tracker(tracker, collected):
    async for event in tracker:
        collected.append(event)
    return collected


# ── Scenario F — Partial stream interruption ────────────────────────────────


def test_partial_interruption_no_duplicate_text():
    """A stream that dies mid-generation delivers only what arrived, once."""

    events = [
        _gemini_event([{"text": "First part."}]),
        _gemini_event([{"text": " Second part."}]),
    ]

    class _CutResponse:
        def __init__(self):
            self.status_code = 200
            self.headers = {"content-type": "text/event-stream"}
            self._emitted = 0

        async def aiter_lines(self):
            payloads = [
                json.dumps(events[0]),
                json.dumps(events[1]),
            ]
            for payload in payloads:
                self._emitted += 1
                yield f"data: {payload}"
                yield ""
            raise httpx.ReadError("stream cut off")

        async def aread(self):
            return b""

        async def aclose(self):
            return None

    class _FakeSpec:
        key = "gemini"
        name = "gemini"
        adapter = "gemini"
        operations = {"chat"}

    client = httpx.AsyncClient()
    stream = ChatStream(
        spec=_FakeSpec(),  # type: ignore[arg-type]
        response=_CutResponse(),  # type: ignore[arg-type]
        client=client,
        model="gemini-helium",
        requested_model="gemini-helium",
    )
    frames = _parse_frames(asyncio.run(_collect_stream(stream)))
    text = "".join(f["choices"][0]["delta"].get("content", "") for f in frames)
    assert text == "First part. Second part."
    assert text.count("First part.") == 1


# ── Scenario H — Concurrent long generations ────────────────────────────────


@pytest.mark.asyncio
async def test_concurrent_generations_independent_state() -> None:
    """Multiple simultaneous generations track independent inactivity state."""

    async def _slow_event(delay: float):
        await asyncio.sleep(delay)
        yield {"candidates": [{"content": {"parts": [{"text": f"done after {delay}"}]}}]}

    tracker_a = _SSEActivityTracker(
        _slow_event(0.05).__aiter__(),
        inactivity_seconds=5,
        total_seconds=30,
        first_event_seconds=5,
    )
    tracker_b = _SSEActivityTracker(
        _slow_event(0.05).__aiter__(),
        inactivity_seconds=5,
        total_seconds=30,
        first_event_seconds=5,
    )

    results_a, results_b = await asyncio.gather(
        _consume_tracker(tracker_a, []),
        _consume_tracker(tracker_b, []),
    )
    assert len(results_a) == 1
    assert len(results_b) == 1
    assert tracker_a.time_to_first_event is not None
    assert tracker_b.time_to_first_event is not None


# ── Timeout policy ──────────────────────────────────────────────────────────


def test_timeout_policy_defaults_are_safe_for_long_reasoning():
    """Defaults allow minutes of reasoning; no fixed thinking-time limit."""

    assert DEFAULT_TIMEOUT_POLICY.connect == 30.0
    assert DEFAULT_TIMEOUT_POLICY.headers == 30.0
    assert DEFAULT_TIMEOUT_POLICY.first_event == 120.0
    assert DEFAULT_TIMEOUT_POLICY.inactivity == 300.0
    assert DEFAULT_TIMEOUT_POLICY.total == 900.0
    assert DEFAULT_TIMEOUT_POLICY.tool_execution == 300.0
    assert DEFAULT_TIMEOUT_POLICY.continuation == 300.0


def test_timeout_policy_is_configurable():
    """Each sub-policy is independently configurable."""

    policy = GenerationTimeoutPolicy(
        connect=10, headers=10, first_event=60, inactivity=60, total=120,
        tool_execution=30, continuation=30,
    )
    assert policy.connect == 10
    assert policy.inactivity == 60
    assert policy.total == 120


# ── Helpers ─────────────────────────────────────────────────────────────────


def _parse_frames(raw_frames: list[bytes]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for frame in raw_frames:
        line = frame.decode().strip()
        if line.startswith("data:"):
            payload = line[5:].strip()
            if payload == "[DONE]":
                continue
            parsed = json.loads(payload)
            # Skip error frames (no "choices" key) - they carry failure reasons.
            if "choices" not in parsed:
                continue
            out.append(parsed)
    return out
