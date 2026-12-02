"""Exercise the wake service and relay across processes with a fake agentapi."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from contextlib import closing

from kopitiam import db
from kopitiam.wake import agy, agy_relay, detector, service, signals


def wait_for(predicate, child):
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        if predicate():
            return
        if child.poll() is not None:
            output, error = child.communicate()
            raise AssertionError((child.returncode, output, error))
        time.sleep(0.05)
    raise AssertionError("relay did not handle the wake request in time")


def test_terminal_relay_pauses_and_resumes_on_conversation_switch(home, toasts):
    thread = "test-session-old"
    presence = agy.config_root() / "antigravity-cli" / "presence"
    presence.mkdir(parents=True)
    launcher = home / "kopitiam.py"
    launcher.write_text(
        "import os, psutil\n"
        "from pathlib import Path\n"
        "from kopitiam.cli import main\n"
        "from kopitiam.wake import agy_relay\n"
        "agy_relay.agy_parent = lambda: psutil.Process(int(os.environ['TEST_AGY_PID']))\n"
        "presence_locked = agy_relay.presence_locked\n"
        "def observe_presence(thread):\n"
        "    present = presence_locked(thread)\n"
        "    if present is False:\n"
        "        Path('paused').touch()\n"
        "    return present\n"
        "agy_relay.presence_locked = observe_presence\n"
        "raise SystemExit(main())\n", encoding="utf-8",
    )
    delivery = home / "delivery.json"
    (home / "agentapi").write_text(
        "import json, os, sys\n"
        "from pathlib import Path\n"
        "delivery = Path('delivery.tmp')\n"
        "delivery.write_text(json.dumps(sys.argv[1:]), encoding='utf-8')\n"
        "os.replace(delivery, 'delivery.json')\n", encoding="utf-8",
    )
    env = {key: value for key, value in os.environ.items() if not key.startswith("ANTIGRAVITY_")}
    env.update(ANTIGRAVITY_LS_ADDRESS="test-local-service", ANTIGRAVITY_CONVERSATION_ID=thread,
               ANTIGRAVITY_AGENTAPI_EXE=sys.executable, TEST_AGY_PID=str(os.getpid()))
    recipient = db.claim_thread("agy", thread, str(home), pid=os.getpid())
    sender = db.claim("claude", cwd=str(home), name="claude@test", pid=os.getpid())
    with closing(db.connect()) as connection:
        name = connection.execute("SELECT name FROM agents WHERE id=?", (recipient,)).fetchone()["name"]
    detector.scan(service.check)
    child = None
    focus = presence / f"{thread}.lock"
    try:
        with focus.open("a+b") as handle:
            assert agy_relay._try_lock(handle)
            child = subprocess.Popen([sys.executable, "-P", str(launcher), "agy-relay"], cwd=home, env=env,
                                     stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                     creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
            wait_for(lambda: agy.relay_ready(thread, os.getpid()), child)
            db.Chat().send(sender, "测试这条点名唤醒", to=[name])
            (call, error), = service.run_once()
            assert call.agent_id == recipient and error is None
            wait_for(delivery.is_file, child)
            command, convo, text = json.loads(delivery.read_text(encoding="utf-8"))
            assert (command, convo, text) == ("send-message", thread, call.text)
            assert signals.taken(call.wake_id) and not toasts
            relay = agy_relay.live_lock(thread)
            db.Chat().read(recipient)
            agy_relay._unlock(handle)

        wait_for((home / "paused").is_file, child)
        assert not agy.relay_ready(thread, os.getpid())
        assert relay and agy_relay.live_lock(thread) == relay
        assert service.overview()["agents"][name]["notify_only"]
        db.Chat().send(sender, "切走期间只提醒用户", to=[name])
        (away, error), = service.run_once()
        assert away.agent_id == recipient and error is None and len(toasts) == 1
        assert signals.read(agy.signal_path(thread))["id"] == call.wake_id
        assert not signals.taken(away.wake_id)
        db.Chat().read(recipient)
        delivery.unlink()

        with focus.open("a+b") as handle:
            wait_for(lambda: agy_relay._try_lock(handle), child)
            assert agy.relay_ready(thread, os.getpid())
            assert agy_relay.live_lock(thread) == relay
            assert not service.overview()["agents"][name]["notify_only"]
            db.Chat().send(sender, "切回来后由原来的 relay 交付", to=[name])
            (resumed, error), = service.run_once()
            assert resumed.agent_id == recipient and error is None
            wait_for(delivery.is_file, child)
            assert json.loads(delivery.read_text(encoding="utf-8")) == ["send-message", thread, resumed.text]
            assert signals.taken(resumed.wake_id) and len(toasts) == 1
    finally:
        if child is not None and child.poll() is None:
            child.terminate()
            child.wait(timeout=10)
