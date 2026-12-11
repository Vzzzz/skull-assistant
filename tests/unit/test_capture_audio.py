import importlib.util
import re
import sys
import types
from pathlib import Path

import numpy as np
import pytest


ROOT = Path(__file__).resolve().parents[2]


class StopCapture(Exception):
    pass


class FakeClock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


class FakeRecorder:
    def __init__(self, clock):
        self.clock = clock
        self.index = 0
        self.operations = []

    def record(self, numframes):
        if self.index >= 100:
            raise StopCapture
        self.operations.append(("record", self.index, self.clock()))
        self.clock.advance(0.23 if self.index >= 50 else 0.03)
        zeros = self.index in (10, 11, 12, 90, 91)
        data = np.zeros if zeros else np.ones
        self.index += 1
        return data((numframes, 1), dtype=np.float32)


class FakeRedis:
    instances = []
    clock_source = None

    def __init__(self, **kwargs):
        self.kwargs = kwargs
        self.clock = self.clock_source
        self.completed = []
        self.operations = []
        self.__class__.instances.append(self)

    def xadd(self, stream, fields, **kwargs):
        index = len(self.completed)
        self.operations.append(("xadd", index, self.clock()))
        if index == 74:
            self.clock.advance(0.5)
        self.completed.append(self.clock())
        return f"{index}-0"


def run_capture(monkeypatch, capsys):
    clock = FakeClock()
    recorder = FakeRecorder(clock)

    class RecorderContext:
        def __enter__(self):
            return recorder

        def __exit__(self, *args):
            return None

    FakeRedis.instances = []
    FakeRedis.clock_source = clock
    redis = types.ModuleType("redis")
    redis.Redis = FakeRedis
    monkeypatch.setitem(sys.modules, "redis", redis)
    soundcard = types.ModuleType("soundcard")
    microphone = types.SimpleNamespace(name="fake-mic", recorder=lambda **kwargs: RecorderContext())
    soundcard.default_microphone = lambda: microphone
    monkeypatch.setitem(sys.modules, "soundcard", soundcard)
    monkeypatch.setattr("time.time", clock)
    spec = importlib.util.spec_from_file_location("capture_under_test", ROOT / "services/audio_capture/capture.py")
    module = importlib.util.module_from_spec(spec)
    with pytest.raises(StopCapture):
        spec.loader.exec_module(module)
    fake_redis = FakeRedis.instances[0]
    fake_redis.clock = clock
    return module, recorder, fake_redis, clock, capsys.readouterr().out


def test_capture_rolling_rate_and_zero_chunk_counters(monkeypatch, capsys):
    module, _, fake_redis, _, output = run_capture(monkeypatch, capsys)
    last = fake_redis.completed[-1]
    window_start = max(0.0, last - 10.0)
    expected = 0.03 * sum(t >= window_start for t in fake_redis.completed) / (last - window_start)
    match = re.search(r"([0-9.]+)x realtime \(10s\)", output)

    assert module.n == 100
    assert match and float(match.group(1)) == pytest.approx(expected, abs=0.005)
    assert "zero=5" in output
    assert "max_zero_run=3" in output
    assert "zero_run=0" in output


def test_capture_has_finite_redis_timeouts_and_reports_xadd_pause(monkeypatch, capsys):
    _, recorder, fake_redis, _, output = run_capture(monkeypatch, capsys)

    assert fake_redis.kwargs.get("socket_connect_timeout") is not None
    assert fake_redis.kwargs.get("socket_timeout") is not None
    assert "max_gap_s=" in output
    assert "pauses=" in output
    match = re.search(r"max_gap_s=([0-9.]+)", output)
    assert match and float(match.group(1)) >= 0.5
    assert fake_redis.operations[74][2] == recorder.operations[74][2] + 0.23
    assert fake_redis.completed[74] == fake_redis.operations[74][2] + 0.5
    assert recorder.operations[75][2] == fake_redis.completed[74]
