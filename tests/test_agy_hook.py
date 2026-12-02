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

THREAD = "already-registered"


@pytest.fixture
def hook_input(home, monkeypatch):
    monkeypatch.setattr(agy_relay, "agy_parent", lambda: object())
    monkeypatch.setattr(agy_relay, "live_lock", lambda _: None)
    db.claim_thread("agy", THREAD, str(home))
    return {"conversationId": THREAD, "hookEventName": "PreInvocation", "invocationNum": 0}


def authorize():
    path = agy.settings_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"permissions": {"allow": [agy.RELAY_PERMISSION]}}), encoding="utf-8")


def test_pre_invocation_requires_registered_conversation_and_exact_permission(hook_input, monkeypatch):
    assert agy.hook("agy-pre", json.dumps(hook_input)) == {}
    authorize()
    assert agy.hook("agy-pre", json.dumps(hook_input | {"conversationId": "child-agent"})) == {}
    assert not agy.activity_path("child-agent").exists()
    monkeypatch.setattr(agy_relay, "live_lock", lambda _: {"pid": 42})
    assert agy.hook("agy-pre", json.dumps(hook_input)) == {}
    assert not list(agy.relay_path(THREAD).parent.glob("*.prompted"))


def test_pre_invocation_prompts_in_system_message_and_cools_down(hook_input):
    authorize()
    event = json.dumps(hook_input)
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
    assert agy.hook("agy-pre", json.dumps(hook_input)) == {}
    assert signals.read_activity(agy.activity_path(THREAD))["busy"] is True
    assert agy.hook("agy-stop", json.dumps(hook_input | {"hookEventName": "Stop", "fullyIdle": False})) == {}
    assert signals.read_activity(agy.activity_path(THREAD))["busy"] is False


def test_only_transcript_user_input_resets_the_round_count(hook_input, home, monkeypatch):
    transcript = home / "transcript.jsonl"
    event = json.dumps(hook_input | {"lastUserInput": "old input", "transcriptPath": str(transcript)})
    now = datetime.now(timezone.utc)
    user = {"type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "old input", "created_at": now.isoformat()}
    models = {"type": "PLANNER_RESPONSE", "source": "MODEL"}
    wake = {"type": "SYSTEM_MESSAGE", "content": "kopitiam：你有 1 条新消息"}
    transcript.write_text("\n".join(map(json.dumps, [user, models, wake])), encoding="utf-8")
    spoke = []
    monkeypatch.setattr(detector, "user_spoke", lambda kind, **kw: spoke.append((kind, kw)))
    assert agy.hook("agy-pre", event) == {}
    assert spoke == []

    with transcript.open("a", encoding="utf-8") as stream:
        stream.write("\n" + json.dumps(user | {"content": "new input"}) + "\n")
    assert agy.hook("agy-pre", event) == {}
    assert spoke == [("agy", {"thread": THREAD, "at": now.timestamp()})]


def test_hook_cli_replies_with_empty_json_on_bad_input(monkeypatch, capsys):
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(b"not JSON")))
    assert main(["hook", "agy-pre"]) == 0
    assert json.loads(capsys.readouterr().out) == {}
