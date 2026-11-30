"""Background recovery must preserve silence without weakening human recovery.

Exercises the real Codex continuation loop and gateway silence filter with local
provider fixtures. No network, Teams messages, or live credentials are used.
"""
from __future__ import annotations

from copy import deepcopy

import pytest

from agent import turn_empty_response as ter
from agent.conversation_loop import _CODEX_INCOMPLETE_NUDGE, _EMPTY_TOOL_RESPONSE_NUDGE
from gateway.response_filters import is_intentional_silence_agent_result
from tests.agent.test_codex_reasoning_only_streak import _drive
from tests.agent.test_notification_turn_empty_reply import _agent, _recover
from tests.agent.test_run_agent_codex_responses import (
    _build_agent,
    _codex_message_response,
    _codex_reasoning_only_response,
    _codex_tool_call_response,
)

KINDS = ("internal_notification", "process_complete", "async_delegation_complete")


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("tool_round", (False, True))
@pytest.mark.parametrize("final", ("[SILENT]", ""))
def test_codex_retry_preserves_machinery_kind_and_silence(monkeypatch, kind, tool_round, final):
    agent = _build_agent(monkeypatch)
    responses = [
        _codex_reasoning_only_response(encrypted_content="one"),
        _codex_reasoning_only_response(encrypted_content="two"),
        _codex_message_response(final),
    ]
    expected = final
    if tool_round:
        # Match both recorded failures: tools ran within this notification turn.
        responses.insert(0, _codex_tool_call_response())
        monkeypatch.setattr("model_tools.handle_function_call", lambda *a, **kw: "Blocked: required check failed.")
        if not final:
            # A blank stop after tools is not an intentional no-change decision.
            expected = "Blocked: required check failed."
            responses.append(_codex_message_response(expected))
    if tool_round and not final:
        from run_agent import IterationBudget
        agent.max_iterations = 5
        agent.iteration_budget = IterationBudget(5)
    wire = []

    def provider(kwargs):
        wire.append(deepcopy(kwargs))
        return responses.pop(0)

    monkeypatch.setattr(agent, "_interruptible_api_call", provider)
    result = agent.run_conversation("[background result]", persist_user_display_kind=kind)

    assert result["completed"] is True
    assert result["final_response"] == expected
    assert is_intentional_silence_agent_result(result, result["final_response"]) == (not (tool_round and not final))
    recovery_rows = [m for m in result["messages"] if m.get("role") == "user" and m.get("content") != "[background result]"]
    assert recovery_rows
    assert all(m.get("display_kind") == "hidden" for m in recovery_rows)
    assert all(m.get("display_metadata", {}).get("recovery_for") == kind for m in recovery_rows)
    assert all(m.get("content") != _CODEX_INCOMPLETE_NUDGE for m in recovery_rows)
    assert all("[SILENT]" in m["content"] for m in recovery_rows)
    assert ter._latest_user_display_kind(result["messages"]) == kind
    assert len(wire) == 3 + int(tool_round) + int(tool_round and not final)


def test_machinery_nudge_is_synthetic_for_compression():
    from agent.context_compressor import ContextCompressor
    row = {"role": "user", "content": ter._MACHINERY_RECOVERY_NUDGE}
    assert ContextCompressor._is_synthetic_compression_user_turn(row)
    assert not ContextCompressor._transcript_has_real_user_turn([row])


def test_cross_provider_filter_drops_machinery_nudge_without_mutating_history():
    from agent.agent_runtime_helpers import drop_thinking_only_and_merge_users
    messages = [
        {"role": "user", "content": "Original notice"},
        {"role": "user", "content": ter._MACHINERY_RECOVERY_NUDGE},
    ]
    before = deepcopy(messages)
    filtered = drop_thinking_only_and_merge_users(messages, drop_nudge_marker=_CODEX_INCOMPLETE_NUDGE)
    assert filtered == [{"role": "user", "content": "Original notice"}]
    assert messages == before


@pytest.mark.parametrize("kind", KINDS)
def test_post_tool_recovery_allows_silence_but_keeps_processing(kind):
    agent = _agent()
    agent._last_content_tools_all_housekeeping = False
    messages = [
        {"role": "user", "content": "[background result]", "display_kind": kind},
        {"role": "assistant", "content": "", "tool_calls": [{"id": "local"}]},
        {"role": "tool", "content": "No change.", "tool_call_id": "local"},
    ]
    before = deepcopy(messages)
    verdict = _recover(agent, messages)
    assert verdict.action == "continue"  # do not silently discard unfinished actions
    assert messages == before  # request-only, no mutation of canonical tool/user content
    assert agent._empty_response_retry_hint != _EMPTY_TOOL_RESPONSE_NUDGE
    assert "[SILENT]" in agent._empty_response_retry_hint
    assert "checkpoint" in agent._empty_response_retry_hint


def test_human_post_tool_recovery_unchanged():
    agent = _agent()
    messages = [
        {"role": "user", "content": "What happened?"},
        {"role": "assistant", "content": "", "tool_calls": [{"id": "local"}]},
        {"role": "tool", "content": "No change.", "tool_call_id": "local"},
    ]
    assert _recover(agent, messages).action == "continue"
    assert agent._empty_response_retry_hint == _EMPTY_TOOL_RESPONSE_NUDGE


@pytest.mark.parametrize("answer", ("The build is ready for QA.", "Blocked: installer link is missing.", "Checkpoint: the download test is still failing."))
def test_meaningful_notification_reply_is_not_suppressed(monkeypatch, answer):
    agent = _build_agent(monkeypatch)
    _drive(agent, monkeypatch, [
        _codex_reasoning_only_response(encrypted_content="one"),
        _codex_reasoning_only_response(encrypted_content="two"),
        _codex_message_response(answer),
    ])
    result = agent.run_conversation("[background result]", persist_user_display_kind="internal_notification")
    assert result["final_response"] == answer
    assert not is_intentional_silence_agent_result(result, answer)


def test_human_after_recovery_does_not_inherit_notification_kind(monkeypatch):
    agent = _build_agent(monkeypatch)
    _drive(agent, monkeypatch, [
        _codex_reasoning_only_response(encrypted_content="one"),
        _codex_reasoning_only_response(encrypted_content="two"),
        _codex_message_response("[SILENT]"),
        _codex_message_response("No change yet; the next check is due."),
    ])
    first = agent.run_conversation("[background result]", persist_user_display_kind="process_complete")
    second = agent.run_conversation("Update me", conversation_history=first["messages"])
    assert ter._latest_user_display_kind(second["messages"]) is None
    assert second["final_response"] == "No change yet; the next check is due."
    assert not is_intentional_silence_agent_result(second, second["final_response"])


def test_tool_work_cannot_be_completed_silently_at_iteration_limit(monkeypatch):
    agent = _build_agent(monkeypatch)  # four API calls, then bounded summary
    monkeypatch.setattr("model_tools.handle_function_call", lambda *a, **kw: "Blocked: check failed.")
    _drive(agent, monkeypatch, [
        _codex_tool_call_response(),
        _codex_reasoning_only_response(encrypted_content="one"),
        _codex_reasoning_only_response(encrypted_content="two"),
        _codex_message_response(""),
        _codex_message_response("Blocked: check failed."),
    ])
    result = agent.run_conversation("[background result]", persist_user_display_kind="process_complete")
    assert result["completed"] is False
    assert result["final_response"] != "[SILENT]"
    assert not is_intentional_silence_agent_result(result, result["final_response"])


def test_hidden_recovery_metadata_survives_session_history_reload(tmp_path):
    from hermes_state import SessionDB
    db = SessionDB(db_path=tmp_path / "state.db")
    try:
        db.create_session("recovery-test", source="cli")
        db.append_message("recovery-test", "user", "Original notice", display_kind="process_complete")
        db.append_message("recovery-test", "assistant", "checking")
        db.append_message("recovery-test", "user", ter._MACHINERY_RECOVERY_NUDGE,
                          display_kind="hidden", display_metadata={"recovery_for": "process_complete"})
        restored = db.get_messages_as_conversation("recovery-test")
        nudge = restored[-1]
        assert nudge["display_kind"] == "hidden"  # existing clients omit this kind
        assert nudge["display_metadata"]["recovery_for"] == "process_complete"
        assert ter._latest_user_display_kind(restored) == "process_complete"
    finally:
        db.close()
