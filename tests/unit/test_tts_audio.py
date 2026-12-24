import importlib.util
import queue
import subprocess
import sys
import threading
import time
import types
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import numpy as np
import pytest
import redis


ROOT = Path(__file__).resolve().parents[2]


class StopModule(Exception):
    pass


class FakeRedis:
    def __init__(self, events=None):
        self.events = list(events or [])
        self.data = {}
        self.hashes = {}
        self.expiry = {}
        self.calls = []
        self.clock = time.time
        self.stop_on_end = False

    def xread(self, *args, **kwargs):
        if self.events:
            return self.events.pop(0)
        raise StopModule

    def set(self, key, value, ex=None):
        self.data[key] = value
        if ex is not None:
            self.expiry[key] = self.clock() + ex

    def delete(self, key):
        existed = key in self.data or key in self.hashes
        self.data.pop(key, None)
        self.hashes.pop(key, None)
        self.expiry.pop(key, None)
        return int(existed)

    def expire(self, key, seconds):
        self.calls.append(("expire", key, self.clock()))
        if key not in self.data and key not in self.hashes:
            return False
        self.expiry[key] = self.clock() + seconds
        return True

    def exists(self, key):
        if self.expiry.get(key, float("inf")) <= self.clock():
            self.delete(key)
        return int(key in self.data or key in self.hashes)

    def hset(self, key, field, value):
        self.hashes.setdefault(key, {})[field] = value

    def xadd(self, stream, fields, **kwargs):
        self.calls.append(("xadd", stream, dict(fields)))
        if self.stop_on_end and fields.get("phase") == "end":
            raise StopModule


class FakeVoice:
    def __init__(self):
        self.config = SimpleNamespace(sample_rate=22050)
        self.audio = np.ones(22050 // 5, dtype=np.int16)
        self.called = threading.Event()

    def synthesize(self, text):
        self.called.set()
        return [SimpleNamespace(audio_int16_array=self.audio)]


class DummyThread:
    def __init__(self, *args, **kwargs):
        pass

    def start(self):
        pass


class FakeWaveError(Exception):
    pass


class FakeWaveFile:
    def __enter__(self):
        return self

    def __exit__(self, *args):
        return None

    def getframerate(self):
        return 22050

    def getnchannels(self):
        return 1

    def getsampwidth(self):
        return 2

    def getnframes(self):
        return 1000

    def readframes(self, count):
        return np.ones(1000, dtype=np.int16).tobytes()


class FakeWave(types.ModuleType):
    def __init__(self):
        super().__init__("wave")
        self.Error = FakeWaveError

    def open(self, path, mode="rb"):
        return FakeWaveFile()


def load_speaker(monkeypatch, events=None, configure=None):
    fake_redis = FakeRedis(events)
    if configure:
        configure(fake_redis)
    voice = FakeVoice()
    real_thread = threading.Thread
    monkeypatch.setattr(redis, "Redis", lambda **kwargs: fake_redis)
    monkeypatch.setattr(threading, "Thread", DummyThread)
    piper = types.ModuleType("piper")
    piper.PiperVoice = SimpleNamespace(load=lambda path: voice)
    monkeypatch.setitem(sys.modules, "piper", piper)
    soundcard = types.ModuleType("soundcard")
    soundcard.default_speaker = Mock(side_effect=AssertionError("real audio is forbidden"))
    monkeypatch.setitem(sys.modules, "soundcard", soundcard)
    monkeypatch.setitem(sys.modules, "wave", FakeWave())
    spec = importlib.util.spec_from_file_location("speaker_under_test", ROOT / "services/tts/speaker.py")
    module = importlib.util.module_from_spec(spec)
    with pytest.raises(StopModule):
        spec.loader.exec_module(module)
    monkeypatch.setattr(threading, "Thread", real_thread)
    module.fake_voice = voice
    return module, fake_redis


def run_catching(target, errors):
    def wrapped():
        try:
            target()
        except BaseException as exc:
            errors.append(exc)
    thread = threading.Thread(target=wrapped, daemon=True)
    thread.start()
    return thread


def test_queues_have_bounded_backpressure(monkeypatch):
    speaker, _ = load_speaker(monkeypatch)

    assert speaker.texts.maxsize == 64
    assert speaker.pcm.maxsize == 50


class ScriptedTexts:
    def __init__(self, items):
        self.items = list(items)

    def get(self):
        if self.items:
            return self.items.pop(0)
        raise StopModule


def drain(queue_obj):
    items = []
    while True:
        try:
            items.append(queue_obj.get_nowait())
        except queue.Empty:
            return items


@pytest.mark.parametrize("fx_enabled", [False, True])
def test_fast_synth_blocks_on_full_pcm_without_reordering(monkeypatch, fx_enabled):
    speaker, _ = load_speaker(monkeypatch)
    speaker.FX = ["mock"] if fx_enabled else []
    speaker.fx = Mock(side_effect=lambda audio: (audio, 0.0))
    speaker.fake_voice.audio = np.ones(speaker.BLOCK * 2, dtype=np.int16)
    speaker.texts = ScriptedTexts([("rid", 7, "test", 1.0), ("rid", 7, None, 1.0)])
    speaker.pending = 2  # one text and one sentinel, matching the main loop accounting
    for i in range(50):
        speaker.pcm.put(("old", i, np.zeros(1, dtype=np.float32), None))

    errors = []
    thread = run_catching(speaker.synth, errors)
    assert speaker.fake_voice.called.wait(0.5)
    time.sleep(0.02)
    blocked = thread.is_alive()

    consumed = []
    deadline = time.monotonic() + 1.0
    while thread.is_alive() and time.monotonic() < deadline:
        try:
            consumed.append(speaker.pcm.get(timeout=0.01))
        except queue.Empty:
            pass
    thread.join(0.5)
    consumed.extend(drain(speaker.pcm))

    assert blocked, "fast synthesis ran ahead instead of applying backpressure"
    assert not thread.is_alive()
    assert all(isinstance(exc, StopModule) for exc in errors)
    tail = consumed[-3:]
    assert [(item[0], item[1]) for item in tail] == [("rid", 7), ("rid", 7), ("rid", 7)]
    assert tail[0][2].shape == (speaker.BLOCK,)
    assert tail[1][2].shape == (speaker.BLOCK,)
    assert tail[2][2] is None
    assert speaker.fx.called is fx_enabled
    assert speaker.pending == 0


class ScriptedPCM:
    def __init__(self, items):
        self.items = list(items)

    def get(self, timeout=None):
        if self.items:
            return self.items.pop(0)
        raise AssertionError("play did not stop after the end event")

    def empty(self):
        return not self.items

    def qsize(self):
        return len(self.items)


def test_blocking_play_heartbeat_and_buffer_aware_events(monkeypatch):
    speaker, fake_redis = load_speaker(monkeypatch)
    real_monotonic = time.monotonic
    monotonic_start = real_monotonic()
    clock = lambda: 1000.0 + real_monotonic() - monotonic_start
    fake_redis.clock = clock
    fake_redis.stop_on_end = True
    monkeypatch.setattr(time, "time", clock)
    speaker.SPEAKING_TTL_S = 0.04
    audio = np.ones(speaker.BLOCK, dtype=np.float32)
    speaker.pcm = ScriptedPCM([("rid", 0, audio, 100.0), ("rid", 0, None, 100.0)])

    class Player:
        latency = 0.35

        def __init__(self):
            self.started = threading.Event()
            self.release = threading.Event()
            self.started_at = None
            self.returned_at = None

        def play(self, chunk):
            self.started_at = clock()
            self.started.set()
            self.release.wait(1.0)
            self.returned_at = clock()

    class PlayerContext:
        def __enter__(self):
            return player

        def __exit__(self, *args):
            return None

    player = Player()
    speaker.sc = SimpleNamespace(default_speaker=lambda: SimpleNamespace(
        player=lambda **kwargs: PlayerContext(),
    ))
    errors = []
    thread = run_catching(speaker.play, errors)
    assert player.started.wait(0.5)
    time.sleep(0.08)
    speaking_during_block = fake_redis.exists("tts:speaking")
    player.release.set()
    thread.join(0.5)

    assert not thread.is_alive()
    assert all(isinstance(exc, StopModule) for exc in errors)
    assert speaking_during_block, "tts:speaking expired while play() was blocked"
    events = [call[2] for call in fake_redis.calls if call[0] == "xadd"]
    first = next(item for item in events if item["phase"] == "first_audio")
    end = next(item for item in events if item["phase"] == "end")
    assert float(first["t"]) >= player.returned_at - 0.001
    assert float(end["t"]) == pytest.approx(player.returned_at + player.latency, abs=0.005)
    assert float(fake_redis.hashes["tts:end"]["rid"]) == pytest.approx(player.returned_at + player.latency, abs=0.005)


class RaceQueue(queue.Queue):
    def __init__(self):
        super().__init__()
        self.empty_called = threading.Event()
        self.allow_empty_return = threading.Event()

    def empty(self):
        was_empty = self.qsize() == 0
        self.empty_called.set()
        self.allow_empty_return.wait(0.5)
        return was_empty

    def put(self, item, *args, **kwargs):
        super().put(item, *args, **kwargs)
        if item[0] == "sfx":
            raise StopModule


def test_sfx_and_synth_share_the_check_and_insert_lock(monkeypatch):
    speaker, _ = load_speaker(monkeypatch)
    speaker.FX = []
    speaker.pcm = RaceQueue()
    speaker.sfx_cur["audio"] = np.ones(100, dtype=np.float32)
    speaker.SFX_BLOCK = 100
    speaker.sfx_on.set()
    sfx_errors = []
    sfx_thread = run_catching(speaker.sfx_loop, sfx_errors)
    assert speaker.pcm.empty_called.wait(0.5)

    speaker.texts = ScriptedTexts([("rid", 3, "speech", 1.0)])
    speaker.pending = 1
    synth_errors = []
    synth_thread = run_catching(speaker.synth, synth_errors)
    assert speaker.fake_voice.called.wait(0.5)
    time.sleep(0.02)
    speaker.pcm.allow_empty_return.set()
    sfx_thread.join(0.5)
    synth_thread.join(0.5)

    order = [item[0] for item in drain(speaker.pcm)]
    assert not sfx_thread.is_alive() and not synth_thread.is_alive()
    assert all(isinstance(exc, StopModule) for exc in sfx_errors + synth_errors)
    assert order == ["sfx", "rid"]


def test_mode_done_does_not_stop_net_sfx(monkeypatch):
    events = [
        [(b"events:net", [("1-0", {b"phase": b"begin"})])],
        [(b"events:mode", [("2-0", {b"phase": b"done"})])],
    ]
    speaker, _ = load_speaker(monkeypatch, events)

    assert speaker.sfx_cur["audio"] is speaker.sfx_net
    assert speaker.sfx_on.is_set(), "mode done stopped the unrelated net sound"


def test_sentinel_decrements_pending_and_heartbeat_allows_idle(monkeypatch):
    speaker, fake_redis = load_speaker(monkeypatch)

    class IdlePCM(queue.Queue):
        deadline = None

        def get(self, timeout=None, block=True):
            try:
                return super().get(block=False)
            except queue.Empty:
                time.sleep(min(timeout or 0.05, 0.005))
                if self.deadline is not None and time.monotonic() >= self.deadline:
                    raise StopModule
                raise

    audio = np.ones(speaker.BLOCK, dtype=np.float32)
    speaker.pcm = IdlePCM()
    speaker.pcm.put(("rid", 0, audio, 100.0))
    speaker.pending = 1
    speaker.texts = ScriptedTexts([("rid", 0, None, 100.0)])
    synth_errors = []
    synth_thread = run_catching(speaker.synth, synth_errors)
    synth_thread.join(0.5)
    pending_after_sentinel = speaker.pending
    assert [(item[0], item[1], item[2] is None) for item in speaker.pcm.queue] == [("rid", 0, False), ("rid", 0, True)]

    real_monotonic = time.monotonic
    monotonic_start = real_monotonic()
    clock = lambda: 2000.0 + real_monotonic() - monotonic_start
    fake_redis.clock = clock
    monkeypatch.setattr(time, "time", clock)
    speaker.SPEAKING_TTL_S = 0.04
    speaker.TAIL_S = 0.01
    deleted = threading.Event()
    original_delete = fake_redis.delete

    def delete_and_stop(key):
        result = original_delete(key)
        if key == "tts:speaking":
            deleted.set()
            raise StopModule
        return result

    fake_redis.delete = delete_and_stop

    class Player:
        latency = 0.0

        def play(self, chunk):
            pass

    class PlayerContext:
        def __enter__(self):
            return Player()

        def __exit__(self, *args):
            return None

    speaker.sc = SimpleNamespace(default_speaker=lambda: SimpleNamespace(
        player=lambda **kwargs: PlayerContext(),
    ))
    play_errors = []
    speaker.pcm.deadline = time.monotonic() + 0.35
    play_thread = run_catching(speaker.play, play_errors)
    time.sleep(0.12)
    speaking_during_idle = fake_redis.exists("tts:speaking")
    play_thread.join(0.5)

    assert not synth_thread.is_alive() and not play_thread.is_alive()
    assert all(isinstance(exc, StopModule) for exc in synth_errors + play_errors), repr(synth_errors + play_errors)
    assert pending_after_sentinel == 0, "sentinel did not complete exactly one pending item"
    assert not speaking_during_idle, "heartbeat kept tts:speaking alive after the tail"
    assert deleted.is_set()
    assert not fake_redis.exists("tts:speaking")
    phases = [call[2]["phase"] for call in fake_redis.calls if call[0] == "xadd"]
    assert phases == ["first_audio", "end"]


def configure_hold(fake, request_id):
    fake.set("tts:sfx_hold", request_id)

    def compare_delete(script, nkeys, key, value):
        current = fake.data.get(key)
        current = current.decode() if isinstance(current, bytes) else current
        if nkeys == 1 and key == "tts:sfx_hold" and current == value:
            return fake.delete(key)
        return 0

    fake.eval = compare_delete


def test_stale_mode_terminal_does_not_consume_new_request_hold(monkeypatch):
    events = [
        [(b"events:mode", [("1-0", {b"phase": b"begin", b"id": b"old", b"from": b"A", b"to": b"B"})])],
        [(b"events:mode", [("2-0", {b"phase": b"begin", b"id": b"new", b"from": b"B", b"to": b"A"})])],
        [(b"events:mode", [("3-0", {b"phase": b"done", b"id": b"old", b"from": b"A", b"to": b"B"})])],
    ]
    speaker, fake = load_speaker(monkeypatch, events, lambda fake: configure_hold(fake, "new"))
    assert fake.exists("tts:sfx_hold")
    assert speaker.sfx_on.is_set()
    assert not speaker.sfx_held.is_set()


def test_matching_mode_terminal_consumes_hold(monkeypatch):
    events = [
        [(b"events:mode", [("1-0", {b"phase": b"begin", b"id": b"req", b"from": b"A", b"to": b"B"})])],
        [(b"events:mode", [("2-0", {b"phase": b"done", b"id": b"req", b"from": b"A", b"to": b"B"})])],
    ]
    speaker, fake = load_speaker(monkeypatch, events, lambda fake: configure_hold(fake, "req"))
    assert not fake.exists("tts:sfx_hold")
    assert speaker.sfx_held.is_set()
    assert speaker.sfx_on.is_set()


def test_sfx_hold_ttl_stops_transition(monkeypatch):
    speaker, _ = load_speaker(monkeypatch)
    speaker.sfx_held.set()
    speaker.sfx_on.set()
    speaker.sfx_cur["audio"] = speaker.sfx
    speaker.held_since = 100.0
    speaker.expire_sfx_hold(100.0 + speaker.SFX_HOLD_MAX_S + 0.1)
    assert not speaker.sfx_held.is_set()
    assert not speaker.sfx_on.is_set()


def test_sox_has_bounded_timeout(monkeypatch):
    speaker, _ = load_speaker(monkeypatch)
    speaker.subprocess.run = Mock(side_effect=subprocess.TimeoutExpired("sox", 60))
    with pytest.raises(subprocess.TimeoutExpired):
        speaker.fx(np.ones(10, dtype=np.int16))
    assert speaker.subprocess.run.call_args.kwargs["timeout"] == speaker.SOX_TIMEOUT_S == 60


def test_sox_failure_still_decrements_pending_and_processes_sentinel(monkeypatch):
    speaker, _ = load_speaker(monkeypatch)
    speaker.FX = ["mock"]
    speaker.fx = Mock(side_effect=subprocess.TimeoutExpired("sox", 60))
    speaker.texts = ScriptedTexts([("rid", 0, "text", 1.0), ("rid", 0, None, 1.0)])
    speaker.pending = 2
    errors = []
    thread = run_catching(speaker.synth, errors)
    thread.join(0.5)
    assert not thread.is_alive()
    assert all(isinstance(exc, StopModule) for exc in errors)
    assert speaker.pending == 0
    assert [(item[0], item[2]) for item in drain(speaker.pcm)] == [("rid", None)]


def assert_player_failure_is_fatal_to_main(speaker, errors):
    assert errors and isinstance(errors[0], RuntimeError)
    assert speaker.player_failed.is_set()
    with pytest.raises(SystemExit) as exc:
        speaker.check_player()
    assert exc.value.code == 1


def test_default_speaker_failure_requests_nonzero_main_exit(monkeypatch):
    speaker, _ = load_speaker(monkeypatch)
    speaker.sc = SimpleNamespace(default_speaker=Mock(side_effect=RuntimeError("no speaker")))
    errors = []
    thread = run_catching(speaker.play, errors)
    thread.join(0.5)
    assert not thread.is_alive()
    assert_player_failure_is_fatal_to_main(speaker, errors)


def test_play_failure_mid_pcm_requests_nonzero_main_exit(monkeypatch):
    speaker, _ = load_speaker(monkeypatch)
    speaker.pcm = ScriptedPCM([("rid", 0, np.ones(speaker.BLOCK, dtype=np.float32), 1.0)])

    class BrokenPlayer:
        latency = 0.0

        def play(self, chunk):
            raise RuntimeError("write failed")

    class PlayerContext:
        def __enter__(self):
            return BrokenPlayer()

        def __exit__(self, *args):
            return None

    speaker.sc = SimpleNamespace(default_speaker=lambda: SimpleNamespace(
        player=lambda **kwargs: PlayerContext(),
    ))
    errors = []
    thread = run_catching(speaker.play, errors)
    thread.join(0.5)
    assert not thread.is_alive()
    assert_player_failure_is_fatal_to_main(speaker, errors)


def test_player_factory_failure_requests_nonzero_main_exit(monkeypatch):
    speaker, _ = load_speaker(monkeypatch)
    speaker.sc = SimpleNamespace(default_speaker=lambda: SimpleNamespace(
        player=Mock(side_effect=RuntimeError("cannot open stream")),
    ))
    errors = []
    thread = run_catching(speaker.play, errors)
    thread.join(0.5)
    assert not thread.is_alive()
    assert_player_failure_is_fatal_to_main(speaker, errors)
