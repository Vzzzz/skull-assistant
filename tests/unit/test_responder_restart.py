import importlib.util
import json
import sys
import time
from pathlib import Path
from unittest.mock import Mock

import fakeredis
import pytest
import redis
import requests


ROOT = Path(__file__).resolve().parents[2]
PENDING_KEY = "brain:mode_pending"


class StopBrain(Exception):
    pass


class FakeRedis(fakeredis.FakeRedis):
    def __init__(self, scripts=None):
        super().__init__()
        self.scripts = list(scripts or [])
        self.stop_on_final = False

    def xread(self, *args, **kwargs):
        if self.scripts:
            return self.scripts.pop(0)
        raise StopBrain

    def xadd(self, stream, fields, **kwargs):
        entry = super().xadd(stream, fields, **kwargs)
        if self.stop_on_final and stream == "events:reply" and fields.get("final") == 1:
            raise StopBrain("final reply published")
        return entry


class FakeMemory:
    def __init__(self, *args, **kwargs):
        pass

    def retrieve(self, *args, **kwargs):
        return []

    def add(self, *args, **kwargs):
        return None


def load_responder(monkeypatch, fake=None, post=None):
    fake = fake or FakeRedis()
    monkeypatch.syspath_prepend(str(ROOT / "services/brain"))
    monkeypatch.setattr(redis, "Redis", lambda **kwargs: fake)

    import core.memory
    monkeypatch.setattr(core.memory, "AssocMemory", FakeMemory)

    response = Mock(status_code=200)
    response.json.return_value = {"default_generation_settings": {"n_ctx": 8192}}
    monkeypatch.setattr(requests, "get", Mock(return_value=response))
    if post is None:
        post = Mock(side_effect=AssertionError("real LLM request is forbidden"))
    monkeypatch.setattr(requests, "post", post)

    spec = importlib.util.spec_from_file_location("responder_under_test", ROOT / "services/brain/responder.py")
    module = importlib.util.module_from_spec(spec)
    with pytest.raises(StopBrain):
        spec.loader.exec_module(module)
    return module, fake


def saved_pending(question="почему?", mode_id="0-0"):
    return {
        "id": "br-original", "to": "B", "question": question, "voice": True,
        "t": time.time(), "seen": False, "mode_id": mode_id,
    }


def test_ask_mode_persists_request_question_and_mode_cursor(monkeypatch):
    brain, fake = load_responder(monkeypatch)
    brain.ask_mode("B", "test", "почему?", voice=True)
    saved = json.loads(fake.get(PENDING_KEY))
    assert saved["id"] == brain.pending["id"]
    assert saved["question"] == "почему?"
    assert saved["to"] == "B"
    assert saved["mode_id"] == "0-0"
    assert fake.get("tts:sfx_hold") == saved["id"].encode()


def test_restart_rereads_done_and_publishes_deferred_question_once(monkeypatch):
    fake = FakeRedis()
    fields = {"id": "br-original", "from": "A", "to": "B", "phase": "done"}
    done_id = fake.xadd("events:mode", fields)
    fake.set(PENDING_KEY, json.dumps(saved_pending()))
    done_fields = {key.encode(): str(value).encode() for key, value in fields.items()}
    fake.scripts = [[(b"events:mode", [(done_id, done_fields)])]]

    brain, _ = load_responder(monkeypatch, fake)
    questions = [item for item in fake.xrange("events:transcript") if item[1].get(b"text") == "почему?".encode()]
    assert len(questions) == 1
    assert not fake.exists(PENDING_KEY)
    assert brain.pending is None

    fake.scripts = [[(b"events:mode", [(done_id, done_fields)])]]
    load_responder(monkeypatch, fake)
    questions = [item for item in fake.xrange("events:transcript") if item[1].get(b"text") == "почему?".encode()]
    assert len(questions) == 1


def test_waiting_pending_and_mode_cursor_survive_restart(monkeypatch):
    fake = FakeRedis()
    fake.set(PENDING_KEY, json.dumps(saved_pending()))
    brain, _ = load_responder(monkeypatch, fake)
    assert brain.pending["id"] == "br-original"
    assert brain.last_mode == "0-0"

    brain.on_mode_event({b"id": b"br-original", b"phase": b"begin", b"to": b"B"}, event_id="1-0")
    saved = json.loads(fake.get(PENDING_KEY))
    assert saved["seen"] is True and saved["mode_id"] == "1-0"

    brain.pending = None
    brain.restore_pending()
    assert brain.pending["seen"] is True
    assert brain.last_mode == "1-0"


def test_crash_after_done_before_question_retries_without_duplication(monkeypatch):
    fake = FakeRedis()
    fake.set(PENDING_KEY, json.dumps(saved_pending()))
    brain, _ = load_responder(monkeypatch, fake)
    publish = brain.publish_deferred
    brain.publish_deferred = Mock(side_effect=StopBrain("crash before publish"))
    event = {b"id": b"br-original", b"phase": b"done", b"to": b"B"}
    with pytest.raises(StopBrain, match="before publish"):
        brain.on_mode_event(event, event_id="1-0")
    assert fake.exists(PENDING_KEY)

    brain.publish_deferred = publish
    brain.pending = None
    brain.restore_pending()
    brain.on_mode_event(event, event_id="1-0")
    brain.on_mode_event(event, event_id="1-0")
    questions = [item for item in fake.xrange("events:transcript") if item[1].get(b"text") == "почему?".encode()]
    assert len(questions) == 1
    assert not fake.exists(PENDING_KEY)


@pytest.mark.parametrize("error", [requests.ConnectionError("down"), requests.Timeout("slow")])
def test_main_chat_request_error_degrades_without_stopping_brain(monkeypatch, error):
    brain, _ = load_responder(monkeypatch)
    brain.requests.post = Mock(side_effect=error)
    tail = {}
    stream = getattr(brain, "reply_stream", brain.chat_stream)
    chunks = list(stream([], 10, tail))
    assert chunks == [brain.LLM_UNAVAILABLE]
    assert tail["error"]
    assert brain.requests.post.call_count == 1
    assert brain.pending is None


def test_transition_before_main_chat_request_skips_llm(monkeypatch):
    brain, fake = load_responder(monkeypatch)
    fake.set("mode:transition", "stopping model")
    brain.requests.post = Mock()
    tail = {}
    stream = getattr(brain, "reply_stream", brain.chat_stream)
    assert list(stream([], 10, tail)) == []
    assert tail["error"] == "mode transition"
    brain.requests.post.assert_not_called()


def test_terminal_failed_clears_recoverable_pending_once(monkeypatch):
    fake = FakeRedis()
    fake.set(PENDING_KEY, json.dumps(saved_pending()))
    brain, _ = load_responder(monkeypatch, fake)
    event = {b"id": b"br-original", b"phase": b"failed", b"to": b"B"}
    brain.on_mode_event(event, event_id="1-0")
    brain.on_mode_event(event, event_id="1-0")
    assert brain.pending is None
    assert not fake.exists(PENDING_KEY)
    replies = [item for item in fake.xrange("events:reply")
               if item[1].get(b"text") == brain.LINES["failed"].encode()]
    assert len(replies) == 1


def test_ready_terminal_is_processed_before_pending_timeout(monkeypatch):
    fake = FakeRedis()
    pending = saved_pending()
    pending["t"] -= 30
    fake.set(PENDING_KEY, json.dumps(pending))
    fields = {"id": "br-original", "from": "A", "to": "B", "phase": "done"}
    done_id = fake.xadd("events:mode", fields)
    done_fields = {key.encode(): str(value).encode() for key, value in fields.items()}
    fake.scripts = [[(b"events:mode", [(done_id, done_fields)])]]
    brain, _ = load_responder(monkeypatch, fake)
    questions = [item for item in fake.xrange("events:transcript") if item[1].get(b"text") == "почему?".encode()]
    assert len(questions) == 1
    assert brain.pending is None
    assert not any(item[1].get(b"text") == brain.LINES["failed"].encode() for item in fake.xrange("events:reply"))


def transcript_script(fake):
    fake.set("mode:current", "B")
    fake.scripts = [[(b"events:transcript", [("1-0", {
        b"text": "Синяя ткань.".encode(), b"ts": f"{time.time():.3f}".encode(),
        b"speaker": b"owner", b"trigger": b"wakeword",
    })])]]


def test_transition_race_publishes_one_hold_and_one_final(monkeypatch):
    class RaceRedis(FakeRedis):
        transition_checks = 0

        def exists(self, key):
            if key == "mode:transition":
                self.transition_checks += 1
                return self.transition_checks > 2
            return super().exists(key)

    fake = RaceRedis()
    transcript_script(fake)
    fake.stop_on_final = True
    post = Mock()
    brain, _ = load_responder(monkeypatch, fake, post=post)
    replies = fake.xrange("events:reply")
    assert len(replies) == 1
    fields = replies[0][1]
    assert fields[b"text"] == brain.HOLD.encode()
    assert fields[b"final"] == b"1"
    post.assert_not_called()


def test_sse_break_after_delta_publishes_explicit_degradation(monkeypatch):
    class BrokenResponse:
        status_code = 200

        def raise_for_status(self):
            pass

        def iter_lines(self, decode_unicode=True):
            yield 'data: {"choices":[{"delta":{"content":"Неп"}}]}'
            raise requests.ConnectionError("stream lost")

    fake = FakeRedis()
    transcript_script(fake)
    fake.stop_on_final = True
    post = Mock(return_value=BrokenResponse())
    brain, _ = load_responder(monkeypatch, fake, post=post)
    replies = fake.xrange("events:reply")
    assert replies
    final = replies[-1][1]
    assert final[b"final"] == b"1"
    text = " ".join(item[1][b"text"].decode() for item in replies)
    assert brain.LLM_UNAVAILABLE in text
    meta = json.loads(final[b"meta"])
    assert "ConnectionError" in meta["error"]
    assert post.call_count == 1


def test_missing_terminal_still_uses_bounded_pending_timeout(monkeypatch):
    fake = FakeRedis()
    pending = saved_pending()
    pending["t"] -= 30
    fake.set(PENDING_KEY, json.dumps(pending))
    fake.scripts = [[]]
    brain, _ = load_responder(monkeypatch, fake)
    assert brain.pending is None
    assert not fake.exists(PENDING_KEY)
    assert not fake.xrange("events:transcript")
    replies = [item[1] for item in fake.xrange("events:reply")]
    assert sum(item[b"text"] == brain.LINES["failed"].encode() for item in replies) == 1
