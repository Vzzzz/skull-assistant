"""core/dispatcher.py around the command stream (T-046 gate): the Redis client must not time out under xread(block),
and a command sent while the dispatcher restarts is handled if fresh, answered `failed` if stale."""
import json
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import fakeredis
import pytest

from core import dispatcher
from core.dispatcher import CMD_MAX_AGE_S, stale


def test_redis_client_waits_as_long_as_xread_blocks():
    assert dispatcher.r.connection_pool.connection_kwargs["socket_timeout"] is None


def test_stale_by_stream_id():
    now = time.time()
    fresh = f"{int(1000 * (now - CMD_MAX_AGE_S + 5))}-0"     # sent 5 s inside the limit (the restart takes ~10 s)
    old = f"{int(1000 * (now - CMD_MAX_AGE_S - 1))}-3"
    assert not stale(fresh, now)
    assert stale(old, now)


def hardening_dispatcher(monkeypatch):
    fake = fakeredis.FakeRedis()
    monkeypatch.setattr(dispatcher, "r", fake)
    d = dispatcher.Dispatcher.__new__(dispatcher.Dispatcher)
    d.manifests, d.modes, d.target = {}, {}, "test"
    return d, fake


def fresh_command_id():
    return f"{int(time.time() * 1000)}-0"


def test_command_survives_crash_and_recovers_original_request(monkeypatch):
    d, fake = hardening_dispatcher(monkeypatch)
    entry = fresh_command_id()
    fields = {b"mode": b"B", b"reason": b"test", b"id": b"br-original"}
    d.switch = Mock(side_effect=RuntimeError("simulated dispatcher death"))
    with pytest.raises(RuntimeError, match="simulated"):
        d.execute(entry, fields)
    saved = json.loads(fake.get("mode:cmd_pending"))
    assert saved["id"] == "br-original" and saved["entry"] == entry
    assert fake.get(dispatcher.LAST_CMD) is None

    def finish(dst, reason="", req_id=None, **kwargs):
        assert fake.exists("mode:cmd_pending")
        dispatcher.Switch("A", dst, reason, req_id).event("done")
        return True

    d.switch = Mock(side_effect=finish)
    d.reconcile = Mock()
    d.recover_pending()
    assert d.switch.call_args.kwargs["req_id"] == "br-original"
    assert d.switch.call_args.kwargs["resume"] is True
    assert not fake.exists("mode:cmd_pending")
    assert fake.get(dispatcher.LAST_CMD).decode() == entry
    d.reconcile.assert_not_called()
    assert not any("rc-" in str(item) for item in fake.xrange(dispatcher.EVENTS))


def test_rollback_recovery_keeps_original_id_and_direction(monkeypatch):
    d, fake = hardening_dispatcher(monkeypatch)
    entry = fresh_command_id()
    fake.set("mode:cmd_pending", json.dumps({
        "entry": entry, "id": "br-original", "src": "A", "to": "B", "reason": "test", "phase": "rollback",
    }))

    def rolled_back(dst, reason="", req_id=None, **kwargs):
        dispatcher.Switch("B", dst, reason, req_id).event("done")
        return True

    d.switch = Mock(side_effect=rolled_back)
    d.recover_pending()
    assert d.switch.call_args.args[0] == "A"
    assert d.switch.call_args.kwargs["req_id"] == "br-original-rb"
    assert d.switch.call_args.kwargs["src"] == "B"
    assert d.switch.call_args.kwargs["rollback"] is True
    events = fake.xrange(dispatcher.EVENTS)
    assert any(item[1].get(b"id") == b"br-original" and item[1].get(b"phase") == b"failed" for item in events)
    assert not fake.exists("mode:cmd_pending")


def kws_manifest():
    return {
        "name": "kws", "unit": "skull-kws", "never_evict": True,
        "residency": {"A": "resident", "B": "resident", "C": "resident"},
        "lifecycle": {"freeze": "kill", "thaw": "start"},
    }


def test_reconcile_starts_enabled_inactive_wake_word(monkeypatch):
    d, _ = hardening_dispatcher(monkeypatch)
    d.manifests = {"kws": kws_manifest()}
    d.thaw = Mock()
    monkeypatch.setattr(dispatcher, "is_enabled", lambda unit: True)
    monkeypatch.setattr(dispatcher, "is_active", lambda unit: False)
    d.reconcile()
    d.thaw.assert_called_once()


def test_reconcile_leaves_disabled_wake_word_alone(monkeypatch):
    d, fake = hardening_dispatcher(monkeypatch)
    d.manifests = {"kws": kws_manifest()}
    d.thaw = Mock()
    monkeypatch.setattr(dispatcher, "is_enabled", lambda unit: False)
    monkeypatch.setattr(dispatcher, "is_active", lambda unit: False)
    d.reconcile()
    d.thaw.assert_not_called()
    assert any(item[1].get(b"phase") == b"not_managed" for item in fake.xrange(dispatcher.EVENTS))


def test_plan_keeps_gpu_first_and_never_evicts_kws(monkeypatch):
    d, _ = hardening_dispatcher(monkeypatch)
    monkeypatch.setattr(dispatcher, "is_enabled", lambda unit: True)
    kws = kws_manifest()
    gpu = {
        "name": "gpu", "unit": "gpu-unit", "cuda_context": True, "never_evict": False,
        "residency": {"A": "resident", "B": "evacuated", "C": "evacuated"},
        "lifecycle": {"freeze": "kill", "thaw": "start"},
    }
    cpu = {**gpu, "name": "cpu", "unit": "cpu-unit", "cuda_context": False}
    d.manifests = {"kws": kws, "cpu": cpu, "gpu": gpu}
    freeze, _ = d.plan("A", "B")
    assert [name for name, _, _ in freeze] == ["gpu", "cpu"]


def test_stale_failure_returns_without_rollback_message_or_timeout(monkeypatch, capsys):
    class AskRedis:
        def __init__(self):
            self.reads = 0

        def exists(self, key):
            return True

        def xinfo_stream(self, key):
            return {"last-generated-id": "0-0"}

        def xadd(self, *args, **kwargs):
            pass

        def xread(self, *args, **kwargs):
            self.reads += 1
            if self.reads > 1:
                return []
            return [(b"events:mode", [(b"1-0", {
                b"id": b"req123", b"from": b"A", b"to": b"B", b"phase": b"failed", b"t_ms": b"0",
                b"error": b"stale command",
            })])]

    fake = AskRedis()
    monkeypatch.setattr(dispatcher, "r", fake)
    monkeypatch.setattr(dispatcher.uuid, "uuid4", lambda: SimpleNamespace(hex="req123"))
    clock = [0.0]

    def tick():
        clock[0] += 1.0
        return clock[0]

    monkeypatch.setattr(dispatcher.time, "time", tick)
    assert dispatcher.ask("B", "test", timeout_s=3) is False
    assert fake.reads == 1
    assert "rolling back" not in capsys.readouterr().out


def test_restart_script_has_timeouts_and_clears_sfx_hold():
    text = (Path(__file__).resolve().parents[2] / "deploy/stand/skull-restart.sh").read_text(encoding="utf-8")
    assert "SYSTEMCTL_TIMEOUT_S=30" in text
    assert 'bounded "$SYSTEMCTL_TIMEOUT_S" systemctl --user "$@"' in text
    assert 'bounded "$OLLAMA_TIMEOUT_S" ollama stop "$m"' in text
    assert "redis-cli del mode:transition mode:llm tts:speaking tts:sfx_hold" in text


def test_restart_deadline_bounds_subprocesses_and_sleep():
    path = Path(__file__).resolve().parents[2] / "deploy/stand/skull-restart.sh"
    text = path.read_text(encoding="utf-8")
    helpers = text[text.index("monotonic_s()"):text.index("vram()")]
    script = helpers + r'''
clock=95
monotonic_s() { printf '%s\n' "$clock"; }
T_END=100
timeout() { printf 'timeout %s\n' "$1"; }
sleep() { printf 'sleep %s\n' "$1"; }
bounded 30 true
clock=100
bounded 30 true
expired_call=$?
clock=99
sleep_bounded
clock=100
sleep_bounded
expired_sleep=$?
printf 'expired_call=%s expired_sleep=%s\n' "$expired_call" "$expired_sleep"
'''
    result = subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=5)
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == ["timeout 5", "sleep 1", "expired_call=124 expired_sleep=124"]


def test_systemctl_timeout_is_bounded_and_clear(monkeypatch):
    call = Mock(side_effect=subprocess.TimeoutExpired("systemctl", 30))
    monkeypatch.setattr(dispatcher.subprocess, "run", call)
    with pytest.raises(RuntimeError, match="timed out after 30 s"):
        dispatcher.systemctl("stop", "skull-test")
    assert call.call_args.kwargs["timeout"] == dispatcher.SYSTEMCTL_TIMEOUT_S == 30


def test_resume_does_not_stop_already_inactive_service(monkeypatch):
    d, fake = hardening_dispatcher(monkeypatch)
    service = {
        "name": "cpu", "unit": "cpu-unit", "cuda_context": False, "never_evict": False,
        "residency": {"A": "resident", "B": "evacuated", "C": "evacuated"},
        "lifecycle": {"freeze": "kill", "thaw": "start"},
    }
    d.manifests = {"cpu": service}
    fake.set(dispatcher.CURRENT, "A")
    monkeypatch.setattr(dispatcher, "is_enabled", lambda unit: True)
    monkeypatch.setattr(dispatcher, "is_active", lambda unit: False)
    calls = Mock()
    monkeypatch.setattr(dispatcher, "systemctl", calls)
    assert d.switch("B", "resume", req_id="br-original", resume=True, src="A") is True
    assert not any(call.args and call.args[0] == "stop" for call in calls.call_args_list)
    assert fake.get(dispatcher.CURRENT) == b"B"
    assert any(item[1].get(b"id") == b"br-original" and item[1].get(b"phase") == b"done"
               for item in fake.xrange(dispatcher.EVENTS))


def test_resume_after_current_switch_skips_freeze(monkeypatch):
    d, fake = hardening_dispatcher(monkeypatch)
    d.manifests = {"cpu": {
        "name": "cpu", "unit": "cpu-unit", "cuda_context": False, "never_evict": False,
        "residency": {"A": "resident", "B": "evacuated", "C": "evacuated"},
        "lifecycle": {"freeze": "kill", "thaw": "start"},
    }}
    fake.set(dispatcher.CURRENT, "B")
    monkeypatch.setattr(dispatcher, "is_enabled", lambda unit: True)
    d.freeze = Mock()
    d.thaw = Mock()
    assert d.switch("B", "resume", req_id="br-original", resume=True, src="A") is True
    d.freeze.assert_not_called()


def test_switch_failure_rolls_back_to_source(monkeypatch):
    d, fake = hardening_dispatcher(monkeypatch)
    fake.set(dispatcher.CURRENT, "A")
    service = {
        "name": "voice", "unit": "voice-unit", "never_evict": False,
        "residency": {"A": "evacuated", "B": "resident", "C": "evacuated"},
        "lifecycle": {"freeze": "kill", "thaw": "start"},
    }
    d.plan = Mock(return_value=([], [("voice", service)]))
    attempts = [0]

    def thaw_once(*args):
        attempts[0] += 1
        if attempts[0] == 1:
            raise RuntimeError("simulated start failure")

    d.thaw = Mock(side_effect=thaw_once)
    assert d.switch("B", "test", req_id="br-failure") is False
    assert fake.get(dispatcher.CURRENT) == b"A"
    events = [item[1] for item in fake.xrange(dispatcher.EVENTS)]
    phases = [(item[b"id"], item[b"phase"]) for item in events]
    assert (b"br-failure", b"failed") in phases
    assert (b"br-failure-rb", b"done") in phases


@pytest.mark.parametrize("matches", [False, True])
def test_restore_requires_matching_history_hash(monkeypatch, matches):
    d, fake = hardening_dispatcher(monkeypatch)
    service = {
        "name": "llm", "unit": "llm-unit", "healthcheck": "http://llm/health",
        "lifecycle": {"freeze": "slot-save-kill", "thaw": "start-slot-restore"},
    }
    fake.set("mode:slot:B", json.dumps({"file": "saved.bin", "hash": "same" if matches else "old"}))
    monkeypatch.setattr(dispatcher, "history_hash", lambda: "same")
    monkeypatch.setattr(dispatcher, "is_active", lambda unit: True)
    monkeypatch.setattr(dispatcher, "systemctl", lambda *args: SimpleNamespace(stdout="active\n", returncode=0))
    monkeypatch.setattr(dispatcher.requests, "get", lambda *args, **kwargs: SimpleNamespace(status_code=200))
    post = Mock(return_value=SimpleNamespace(raise_for_status=lambda: None))
    monkeypatch.setattr(dispatcher.requests, "post", post)
    d.thaw(dispatcher.Switch("A", "B", "test", "req"), "llm", service, "B")
    assert post.called is matches


def test_crash_after_last_cmd_before_pending_cleanup_does_not_switch_again(monkeypatch):
    d, fake = hardening_dispatcher(monkeypatch)
    entry = fresh_command_id()
    fields = {b"mode": b"B", b"reason": b"test", b"id": b"br-original"}

    def finish(dst, reason="", req_id=None, **kwargs):
        dispatcher.Switch("A", dst, reason, req_id).event("done")
        return True

    d.switch = Mock(side_effect=finish)
    delete = fake.delete

    def crash_on_pending(key):
        if key == dispatcher.PENDING_CMD:
            raise RuntimeError("crash after last command cursor")
        return delete(key)

    monkeypatch.setattr(fake, "delete", crash_on_pending)
    with pytest.raises(RuntimeError, match="after last command"):
        d.execute(entry, fields)
    assert fake.get(dispatcher.LAST_CMD).decode() == entry
    assert fake.exists(dispatcher.PENDING_CMD)

    monkeypatch.setattr(fake, "delete", delete)
    d.switch = Mock()
    d.recover_pending()
    d.switch.assert_not_called()
    assert not fake.exists(dispatcher.PENDING_CMD)


def resume_service(thaw="start"):
    return {
        "name": "llm", "unit": "llm-unit", "healthcheck": "http://llm/health",
        "never_evict": False, "cuda_context": True,
        "residency": {"A": "evacuated", "B": "resident", "C": "evacuated"},
        "lifecycle": {"freeze": "slot-save-kill", "thaw": thaw},
    }


def active_dispatcher(monkeypatch, service):
    d, fake = hardening_dispatcher(monkeypatch)
    d.manifests = {"llm": service}
    fake.set(dispatcher.CURRENT, "B")
    monkeypatch.setattr(dispatcher, "is_enabled", lambda unit: True)
    monkeypatch.setattr(dispatcher, "is_active", lambda unit: True)
    calls = Mock(return_value=SimpleNamespace(stdout="active\n", returncode=0))
    monkeypatch.setattr(dispatcher, "systemctl", calls)
    return d, fake, calls


def test_resume_active_unit_waits_for_health_without_restarting(monkeypatch):
    d, fake, systemctl_calls = active_dispatcher(monkeypatch, resume_service())
    health = Mock(side_effect=[SimpleNamespace(status_code=503), SimpleNamespace(status_code=200)])
    monkeypatch.setattr(dispatcher.requests, "get", health)
    monkeypatch.setattr(dispatcher.time, "sleep", lambda seconds: None)
    assert d.switch("B", "resume", req_id="br-resume", resume=True, src="A") is True
    assert health.call_count == 2
    assert not any(call.args[0] == "start" for call in systemctl_calls.call_args_list)
    events = [item[1] for item in fake.xrange(dispatcher.EVENTS)]
    assert [item[b"phase"] for item in events if item[b"phase"] in (b"health", b"done")] == [b"health", b"done"]


def test_resume_active_healthy_unit_restores_with_original_id(monkeypatch):
    d, fake, systemctl_calls = active_dispatcher(monkeypatch, resume_service("start-slot-restore"))
    fake.set("mode:slot:B", json.dumps({"file": "saved.bin", "hash": "same"}))
    monkeypatch.setattr(dispatcher, "history_hash", lambda: "same")
    monkeypatch.setattr(dispatcher.requests, "get", lambda *args, **kwargs: SimpleNamespace(status_code=200))
    post = Mock(return_value=SimpleNamespace(raise_for_status=lambda: None))
    monkeypatch.setattr(dispatcher.requests, "post", post)
    assert d.switch("B", "resume", req_id="br-resume", resume=True, src="A") is True
    assert "/slots/0?action=restore" in post.call_args.args[0]
    assert not any(call.args[0] == "start" for call in systemctl_calls.call_args_list)
    events = [item[1] for item in fake.xrange(dispatcher.EVENTS)]
    assert any(item[b"phase"] == b"restore" and item[b"id"] == b"br-resume" for item in events)


def test_stale_partial_switch_rolls_back_and_clears_transition(monkeypatch):
    d, fake = hardening_dispatcher(monkeypatch)
    old = f"{int(1000 * (time.time() - dispatcher.CMD_MAX_AGE_S - 5))}-0"
    fake.set(dispatcher.CURRENT, "B")
    fake.set(dispatcher.TRANSITION, "partial")
    fake.set(dispatcher.PENDING_CMD, json.dumps({
        "entry": old, "id": "br-old", "src": "A", "to": "B", "reason": "test", "phase": "switch",
    }))
    d.switch = Mock(return_value=True)
    d.recover_pending()
    assert d.switch.call_args.args[0] == "A"
    assert d.switch.call_args.kwargs["src"] == "B"
    assert d.switch.call_args.kwargs["rollback"] is True
    assert d.switch.call_args.kwargs["req_id"] == "br-old-rb"
    assert not fake.exists(dispatcher.TRANSITION)
    assert not fake.exists(dispatcher.PENDING_CMD)
    events = [item[1] for item in fake.xrange(dispatcher.EVENTS)]
    assert any(item[b"id"] == b"br-old" and item[b"phase"] == b"failed" for item in events)
    assert not any(item[b"id"] == b"br-old" and item[b"phase"] == b"done" for item in events)


class ScriptedAskRedis:
    def __init__(self, events):
        self.events = list(events)
        self.reads = 0

    def exists(self, key):
        return True

    def xinfo_stream(self, key):
        return {"last-generated-id": "0-0"}

    def xadd(self, *args, **kwargs):
        pass

    def xread(self, *args, **kwargs):
        self.reads += 1
        if not self.events:
            return []
        event_id, fields = self.events.pop(0)
        return [(dispatcher.EVENTS.encode(), [(event_id, fields)])]


def ask_event(request_id, phase, error=None):
    fields = {
        b"id": request_id.encode(), b"from": b"A", b"to": b"B", b"phase": phase.encode(), b"t_ms": b"0",
    }
    if error is not None:
        fields[b"error"] = error.encode()
    return fields


def run_scripted_ask(monkeypatch, capsys, events):
    fake = ScriptedAskRedis(events)
    monkeypatch.setattr(dispatcher, "r", fake)
    monkeypatch.setattr(dispatcher.uuid, "uuid4", lambda: SimpleNamespace(hex="req123"))
    clock = [0.0]

    def tick():
        clock[0] += 1.0
        return clock[0]

    monkeypatch.setattr(dispatcher.time, "time", tick)
    result = dispatcher.ask("B", "test", timeout_s=10)
    return result, fake.reads, capsys.readouterr().out


def test_preflight_failure_returns_immediately(monkeypatch, capsys):
    result, reads, out = run_scripted_ask(monkeypatch, capsys, [
        ("1-0", ask_event("req123", "failed", "preflight: unsupported lifecycle")),
    ])
    assert result is False and reads == 1
    assert "rolling back" not in out and "timeout" not in out


def test_runtime_failure_waits_for_rollback_done(monkeypatch, capsys):
    result, reads, out = run_scripted_ask(monkeypatch, capsys, [
        ("1-0", ask_event("req123", "failed", "RuntimeError: start failed")),
        ("2-0", ask_event("req123-rb", "done")),
    ])
    assert result is False and reads == 2
    assert "rolling back" in out and "timeout" not in out


def test_rollback_failure_returns_on_rollback_terminal(monkeypatch, capsys):
    result, reads, out = run_scripted_ask(monkeypatch, capsys, [
        ("1-0", ask_event("req123", "failed", "RuntimeError: start failed")),
        ("2-0", ask_event("req123-rb", "failed", "RuntimeError: rollback failed")),
    ])
    assert result is False and reads == 2
    assert "rolling back" in out and "timeout" not in out
