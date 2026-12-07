"""Tests for the synchronous thread-safe EventBus."""

from __future__ import annotations

from fifi.events import AgentState, EventBus, StateChangedEvent, TranscriptEvent


def test_event_bus_publishes_only_to_matching_subscribers() -> None:
    bus = EventBus()
    states: list[AgentState] = []
    transcripts: list[str] = []

    unsub_state = bus.subscribe(StateChangedEvent, lambda ev: states.append(ev.state))
    bus.subscribe(TranscriptEvent, lambda ev: transcripts.append(ev.text))

    bus.publish(StateChangedEvent(state=AgentState.LISTENING))
    bus.publish(TranscriptEvent(text="open chrome", is_final=True))
    unsub_state()
    bus.publish(StateChangedEvent(state=AgentState.IDLE))

    assert states == [AgentState.LISTENING]
    assert transcripts == ["open chrome"]
