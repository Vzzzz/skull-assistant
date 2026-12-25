import hashlib
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import numpy as np
import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "research/bench"))
import wasapi_active_wsl as active
import wasapi_wsl_playback as playback


def state(value="active"):
    return {"ActiveState": value, "SubState": "running" if value == "active" else "dead"}


def environment():
    return {"mode": "mode:current A", "mute": {"text": "Mute: no"}, "pulse": {"text": "ok"}}


def frame_record(msg_id, monotonic, rate=16000, samples=480, zero=False):
    return {
        "redis_id": msg_id, "observed": {"monotonic": monotonic, "utc": "2026-12-25T00:00:00+00:00"},
        "rate": rate, "samples": samples, "zero": zero,
    }


def test_active_variants_reverse_long_order():
    assert [name for name, _, _ in active.VARIANTS] == ["wsl_smoke", "wsl_50ms", "wsl_none"]
    assert active.VARIANTS[1][2] == playback.RATE // 20
    assert active.VARIANTS[2][2] is None


def test_frame_continuity_accepts_dense_frames_and_rejects_gaps():
    records = [frame_record(f"{1000 + index * 30}-0", 10 + index * 0.03) for index in range(3)]
    result = active.analyze_frame_records(records)
    assert result["continuity_ok"] is True
    assert result["frames"] == 3 and result["pcm_duration_s"] == pytest.approx(0.09)
    records.append(frame_record("1600-0", 10.8))
    result = active.analyze_frame_records(records)
    assert result["continuity_ok"] is False
    assert result["max_observed_gap_s"] == pytest.approx(0.74)
    assert result["max_redis_id_gap_s"] == pytest.approx(0.54)


def test_frame_continuity_rejects_bad_rate_and_out_of_order_ids():
    records = [frame_record("1000-0", 1.0), frame_record("999-0", 1.03, rate=8000)]
    result = active.analyze_frame_records(records)
    assert result["continuity_ok"] is False
    assert result["invalid_frames"] == [1]
    assert result["out_of_order_ids"] == [1]


def test_command_timeout_is_an_error(monkeypatch):
    monkeypatch.setattr(active.subprocess, "run", Mock(side_effect=active.subprocess.TimeoutExpired("cmd", 1)))
    with pytest.raises(RuntimeError, match="bounded command failed"):
        active.command(("systemctl", "--user", "stop", "skull.target"), 1)


def test_prepare_active_stops_target_once_and_starts_only_capture(monkeypatch, tmp_path):
    states = {unit: state() for unit in (active.TARGET, *active.UNITS)}
    commands = []

    def fake_command(argv, timeout_s):
        nonlocal states
        commands.append(tuple(argv))
        if argv[:4] == ("systemctl", "--user", "stop", active.TARGET):
            states = {unit: state("inactive") for unit in states}
        elif argv[:4] == ("systemctl", "--user", "start", "skull-capture"):
            states["skull-capture"] = state()
        return {"argv": list(argv), "returncode": 0, "timed_out": False}

    monkeypatch.setattr(active, "command", fake_command)
    monkeypatch.setattr(active, "unit_states", lambda: {unit: dict(value) for unit, value in states.items()})
    monkeypatch.setattr(playback, "unit_state", lambda unit: dict(states[unit]))
    monkeypatch.setattr(playback, "mode_mute", environment)
    monkeypatch.setattr(active, "last_mic_id", lambda: b"100-0")
    monkeypatch.setattr(active, "wait_new_mic_frame", lambda last_id, timeout_s=15: b"130-0")
    args = SimpleNamespace(workdir=tmp_path)
    result = active.prepare_active_services(args)

    assert commands == [
        ("systemctl", "--user", "stop", active.TARGET),
        ("systemctl", "--user", "start", "skull-capture"),
    ]
    assert result["current"]["skull-capture"]["ActiveState"] == "active"
    assert all(result["current"][unit]["ActiveState"] == "inactive" for unit in active.UNITS[1:])
    assert (tmp_path / "services_initial.json").exists()
    assert (tmp_path / "services_active_ready.json").exists()
    host_ready = json.loads((tmp_path / "services_ready.json").read_text())
    assert host_ready["current"]["skull-capture"]["ActiveState"] == "active"
    assert host_ready["current"]["skull-tts"]["ActiveState"] == "inactive"


def test_restore_active_starts_target_and_restores_initial_unit_intent(monkeypatch, tmp_path):
    initial_units = {unit: state() for unit in (active.TARGET, *active.UNITS)}
    initial_units["skull-vision"] = state("inactive")
    initial = {"units": initial_units, "environment": environment()}
    states = {unit: state("inactive") for unit in initial_units}
    states["skull-capture"] = state()
    commands = []

    def fake_command(argv, timeout_s):
        nonlocal states
        commands.append(tuple(argv))
        if argv[:4] == ("systemctl", "--user", "start", active.TARGET):
            states = {unit: state() for unit in states}
        elif argv[:4] == ("systemctl", "--user", "stop", "skull-vision"):
            states["skull-vision"] = state("inactive")
        return {"argv": list(argv), "returncode": 0, "timed_out": False}

    monkeypatch.setattr(active, "command", fake_command)
    monkeypatch.setattr(active, "unit_states", lambda: {unit: dict(value) for unit, value in states.items()})
    monkeypatch.setattr(playback, "unit_state", lambda unit: dict(states[unit]))
    monkeypatch.setattr(playback, "mode_mute", environment)
    monkeypatch.setattr(active, "redis_client", lambda: SimpleNamespace(ping=lambda: True))
    monkeypatch.setattr(active, "last_mic_id", lambda: b"100-0")
    monkeypatch.setattr(active, "wait_new_mic_frame", lambda last_id, timeout_s=15: b"130-0")
    result = active.restore_active_services(tmp_path, initial)

    assert commands[0] == ("systemctl", "--user", "start", active.TARGET)
    assert ("systemctl", "--user", "stop", "skull-vision") in commands
    assert result["health"]["states_match_initial_active_intent"] is True
    assert result["final"]["skull-vision"]["ActiveState"] == "inactive"
    assert (tmp_path / "services_restored.json").exists()


def test_mic_recorder_preserves_pcm_redis_ids_and_timestamps(tmp_path):
    first = np.arange(480, dtype=np.int16).tobytes()
    second = np.zeros(480, dtype=np.int16).tobytes()
    responses = [
        [("audio:mic", [(b"1030-0", {b"pcm": first, b"rate": 16000}),
                        (b"1060-0", {b"pcm": second, b"rate": 16000})])]
    ]

    class Client:
        def xrevrange(self, *args, **kwargs):
            return [(b"1000-0", {})]

        def xread(self, *args, **kwargs):
            return responses.pop(0) if responses else []

    recorder = active.MicRecorder(tmp_path, "wsl_smoke", client_factory=Client)
    recorder.start()
    result = recorder.close(drain_s=0.01, timeout_s=2)

    assert result["error"] is None
    assert result["frames"] == 2
    assert result["continuity"]["continuity_ok"] is True
    assert result["continuity"]["zero_frames"] == 1
    assert result["pcm_sha256"] == hashlib.sha256(first + second).hexdigest()
    assert (tmp_path / "mic_wsl_smoke.pcm").read_bytes() == first + second
    records = [json.loads(line) for line in (tmp_path / "mic_wsl_smoke_ids.jsonl").read_text().splitlines()]
    assert [record["redis_id"] for record in records] == ["1030-0", "1060-0"]
    assert records[1]["byte_offset"] == 960
    assert all(record["observed"]["monotonic"] and record["observed"]["utc"] for record in records)
