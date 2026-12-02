from __future__ import annotations

import io
import json
import os
import sys
import time
from datetime import datetime, timezone

import pytest

from kopitiam import db
from kopitiam.cli import main
from kopitiam.wake import agy, agy_relay, detector, signals
from kopitiam.wake.agy_markers import claimed_path, mark_claimed

THREAD = "already-registered"


@pytest.fixture
def hook_input(home, monkeypatch):
    monkeypatch.setattr(agy_relay, "agy_parent", lambda: object())
    monkeypatch.setattr(agy_relay, "live_lock", lambda _: None)
    monkeypatch.setattr(agy_relay, "presence_locked", lambda _: True)
    db.claim_thread("agy", THREAD, str(home))
    return {"conversationId": THREAD, "rootConversationId": THREAD,
            "hookEventName": "PreInvocation", "invocationNum": 0}


def authorize():
    path = agy.settings_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"permissions": {"allow": [agy.RELAY_PERMISSION]}}), encoding="utf-8")


def test_pre_invocation_requires_registered_conversation_and_exact_permission(hook_input, monkeypatch):
    assert agy.hook("agy-pre", hook_input) == {}
    authorize()
    assert agy.hook("agy-pre", hook_input | {"conversationId": "child-agent"}) == {}
    assert not agy.activity_path("child-agent").exists()
    monkeypatch.setattr(agy_relay, "live_lock", lambda _: {"pid": 42})
    assert agy.hook("agy-pre", hook_input) == {}
    assert not list(agy.relay_path(THREAD).parent.glob("*.prompted"))


def test_pre_invocation_prompts_in_system_message_and_cools_down(hook_input):
    authorize()
    assert agy.hook("agy-pre", hook_input | {"invocationNum": 1}) == {}
    assert not agy.activity_path(THREAD).exists()
    event = hook_input
    result = agy.hook("agy-pre", event)
    prompt = result["injectSteps"][0]["systemMessage"]["systemMessage"]
    assert "`kopitiam agy-relay`" in prompt and agy.RELAY_PERMISSION in prompt
    assert "IsDaemon=true" in prompt and "BypassSandbox=true" in prompt
    assert agy.hook("agy-pre", event) == {}
    marker, = agy.relay_path(THREAD).parent.glob("*.prompted")
    expired = time.time() - 31 * 60
    os.utime(marker, (expired, expired))
    assert agy.hook("agy-pre", event) == result


def test_stop_records_idle_even_while_the_relay_runs(hook_input):
    assert agy.hook("agy-pre", hook_input) == {}
    assert signals.read_activity(agy.activity_path(THREAD))["busy"] is True
    assert agy.hook("agy-stop", hook_input | {"hookEventName": "Stop", "fullyIdle": False}) == {}
    assert signals.read_activity(agy.activity_path(THREAD))["busy"] is False


@pytest.mark.parametrize("present", [False, None])
def test_background_hook_does_not_inject_or_start_cooldown(hook_input, monkeypatch, present):
    authorize()
    monkeypatch.setattr(agy_relay, "presence_locked", lambda _: present)
    assert agy.hook("agy-pre", hook_input) == {}
    assert not agy.prompted_path(THREAD).exists()

    monkeypatch.setattr(agy_relay, "presence_locked", lambda _: True)
    assert agy.hook("agy-pre", hook_input)["injectSteps"]
    assert agy.prompted_path(THREAD).is_file()


def test_only_transcript_user_input_resets_the_round_count(hook_input, home, monkeypatch):
    transcript = home / "transcript.jsonl"
    event = hook_input | {"lastUserInput": "same input", "transcriptPath": str(transcript), "initialNumSteps": 9}
    now = datetime.now(timezone.utc)
    user = {"type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "same input", "created_at": now.isoformat()}
    models = {"type": "PLANNER_RESPONSE", "source": "MODEL", "step_index": 7}
    wake = {"type": "SYSTEM_MESSAGE", "source": "SYSTEM", "step_index": 8,
            "content": "[Message] sender=already-registered priority=MESSAGE_PRIORITY_HIGH content=kopitiam：你有 1 条新消息"}
    transcript.write_text("\n".join(map(json.dumps, [user, models, wake])), encoding="utf-8")
    spoke = []
    monkeypatch.setattr(detector, "user_spoke", lambda kind, **kw: spoke.append((kind, kw)))
    assert agy.hook("agy-pre", event) == {}
    assert spoke == []

    with transcript.open("a", encoding="utf-8") as stream:
        stream.write("\n" + json.dumps(user | {"step_index": 11}) + "\n")
    assert agy.hook("agy-pre", event | {"initialNumSteps": 12}) == {}
    assert spoke == [("agy", {"thread": THREAD, "at": now.timestamp()})]


def test_fallback_detects_changes_to_last_user_input(hook_input, monkeypatch):
    spoke = []
    monkeypatch.setattr(detector, "user_spoke", lambda *args, **kwargs: spoke.append(kwargs))
    for text in ("initial", "initial", "changed"):
        agy.hook("agy-pre", hook_input | {"lastUserInput": text})
    assert spoke == [{"thread": THREAD, "at": None}]
    assert (agy.relay_path(THREAD).parent / f"agy-{THREAD}.input").read_text(encoding="utf-8") != "changed"


def test_hook_cli_replies_with_empty_json_on_bad_input(monkeypatch, capsys):
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(b"not JSON")))
    assert main(["hook", "agy-pre"]) == 0
    assert json.loads(capsys.readouterr().out) == {}


def test_hook_cli_skips_adapter_for_later_invocations_without_claim(monkeypatch, capsys):
    called = []
    monkeypatch.setattr(agy, "hook", lambda *args: called.append(args) or {"unexpected": True})
    data = json.dumps({"conversationId": THREAD, "invocationNum": 1}).encode("utf-8")
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(data)))
    assert main(["hook", "agy-pre"]) == 0
    assert json.loads(capsys.readouterr().out) == {}
    assert called == []


def test_first_invocation_consumes_claim_even_without_permission(hook_input):
    mark_claimed(THREAD)
    assert claimed_path(THREAD).is_file()
    assert agy.hook("agy-pre", hook_input) == {}
    assert not claimed_path(THREAD).exists()


def test_cleanup_expires_old_claim_markers(home):
    mark_claimed(THREAD)
    mark_claimed("recent-thread")
    old = claimed_path(THREAD)
    expired = time.time() - signals.TAKEN_MAX_AGE - 1
    os.utime(old, (expired, expired))
    agy.cleanup()
    assert not old.exists()
    assert claimed_path("recent-thread").is_file()
