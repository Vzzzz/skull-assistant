import hashlib
import json
import os
import sys
import threading
import wave
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import numpy as np
import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "research/bench"))
import wasapi_wsl_playback as harness


def test_atomic_json_replaces_complete_document_without_temp_files(tmp_path):
    path = tmp_path / "nested/ready.json"
    harness.atomic_json(path, {"status": "ready"}, replace=False)
    assert json.loads(path.read_text(encoding="utf-8")) == {"status": "ready"}
    assert list(path.parent.iterdir()) == [path]
    with pytest.raises(FileExistsError):
        harness.atomic_json(path, {"status": "bad"}, replace=False)


def test_wav_reading_and_hash_validation(tmp_path):
    path = tmp_path / "source.wav"
    pcm = np.arange(1000, dtype=np.int16)
    harness.write_wav_atomic(path, pcm)
    loaded, info = harness.read_wav(path)
    assert np.array_equal(loaded, pcm)
    assert info["rate"] == harness.RATE and info["channels"] == 1 and info["sample_width"] == 2
    assert harness.read_wav(path, info["pcm_sha256"])[1]["samples"] == 1000
    with pytest.raises(ValueError, match="SHA256 mismatch"):
        harness.read_wav(path, "0" * 64)


def test_source_repetitions_have_two_tone_marker_grid():
    speech = np.zeros(harness.RATE, dtype=np.int16)
    source = harness.build_source(speech, 3)
    unit_s = len(harness.two_tone()) / harness.RATE + 1.0
    grid = harness.marker_grid(3, unit_s)
    assert len(source) == 3 * (len(speech) + len(harness.two_tone()))
    assert [item["start_s"] for item in grid] == [0.0, unit_s, 2 * unit_s]
    assert all(item["end_s"] - item["start_s"] == pytest.approx(harness.MARKER_S) for item in grid)
    assert np.array_equal(source[:len(harness.two_tone())], harness.two_tone())


def test_feed_chunks_are_200_ms_and_cover_source_once():
    bounds = harness.chunk_bounds(harness.FEED_CHUNK * 2 + 17)
    assert [(end - start) for start, end in bounds] == [harness.FEED_CHUNK, harness.FEED_CHUNK, 17]
    assert bounds[-1][1] == harness.FEED_CHUNK * 2 + 17
    assert harness.FEED_CHUNK / harness.RATE == 0.2


def test_timestamp_pair_contains_utc_and_monotonic():
    result = harness.timestamp_pair(clock=lambda: 123.5)
    assert result["monotonic"] == 123.5
    assert result["utc"].endswith("+00:00")


def test_wait_json_matches_run_id(tmp_path):
    path = tmp_path / "host_ready.json"
    harness.atomic_json(path, {"run_id": "current", "ready": True})
    result = harness.wait_json(path, 0.2, lambda item: item.get("run_id") == "current")
    assert result["ready"] is True


def test_wait_json_has_bounded_timeout(tmp_path):
    clock = [0.0]

    def sleep(seconds):
        clock[0] += seconds

    with pytest.raises(TimeoutError, match="timed out"):
        harness.wait_json(tmp_path / "missing.json", 0.35, clock=lambda: clock[0], sleep=sleep)
    assert clock[0] >= 0.35


def test_wait_json_propagates_shared_failure(tmp_path):
    failure = tmp_path / "failed.json"
    harness.atomic_json(failure, {"source": "host", "error": "capture failed"})
    with pytest.raises(RuntimeError, match="capture failed"):
        harness.wait_json(tmp_path / "missing.json", 10, failure_path=failure)


def test_capture_success_is_explicit():
    assert harness.host_capture_ok({"ok": True})
    assert harness.host_capture_ok({"success": True})
    assert harness.host_capture_ok({"status": "ok"})
    assert not harness.host_capture_ok({"status": "failed"})


def test_play_source_mocked_player_has_ordered_timestamps_and_fixed_chunks():
    now = [0.0]
    played = []

    class Player:
        latency = 0.01

        def play(self, audio):
            played.append(audio)
            now[0] += 0.2

    class Context:
        def __enter__(self):
            return Player()

        def __exit__(self, *args):
            return None

    pcm = np.zeros(harness.FEED_CHUNK * 2, dtype=np.int16)
    result = harness.play_source(pcm, 0.45, None, player_factory=Context, clock=lambda: now[0],
                                 with_monitor=False, variant="test")
    assert result["completed"] is True and result["error"] is None
    assert len(result["chunks"]) == 3
    assert all(item["samples"] == harness.FEED_CHUNK for item in result["chunks"])
    assert all(item["after"]["monotonic"] > item["before"]["monotonic"] for item in result["chunks"])
    assert all(item["after"]["utc"] for item in result["chunks"])
    assert all(audio.dtype == np.float32 for audio in played)


def test_incomplete_series_is_not_reported_complete():
    assert harness.validate_series({})["complete"] is False
    runs = {name: {"completed": True, "error": None} for name, _, _ in harness.VARIANTS}
    assert harness.validate_series(runs)["complete"] is True
    runs["wsl_none"]["error"] = "play failed"
    result = harness.validate_series(runs)
    assert result["complete"] is False and result["errors"] == {"wsl_none": "play failed"}


def test_restore_starts_only_initially_active_units(monkeypatch, tmp_path):
    initial = {
        "skull-capture": {"ActiveState": "active", "SubState": "running"},
        "skull-tts": {"ActiveState": "inactive", "SubState": "dead"},
    }
    harness.atomic_json(tmp_path / "services_ready.json", {"initial": initial})
    current = {"skull-capture": "inactive", "skull-tts": "inactive"}
    monkeypatch.setattr(harness, "unit_state", lambda unit: {"ActiveState": current[unit], "SubState": "dead"})
    monkeypatch.setattr(harness, "mode_mute", lambda: {"mode": "A", "mute": "no"})

    def start(command, **kwargs):
        current[command[-1]] = "active"
        return SimpleNamespace(returncode=0, stderr="")

    monkeypatch.setattr(harness.subprocess, "run", start)
    result = harness.restore_services(tmp_path)
    assert [item["unit"] for item in result["operations"]] == ["skull-capture"]
    assert result["final"]["skull-capture"]["ActiveState"] == "active"
    assert result["final"]["skull-tts"]["ActiveState"] == "inactive"


def test_host_response_allows_missing_run_id_but_checks_variant_and_hash():
    data = {"variant": "wsl_smoke", "status": "ready", "source_sha256": "abc"}
    assert harness.response_matches(data, "wsl_smoke", "request-id", "abc", required_status="ready")
    assert not harness.response_matches(data, "wsl_none", "request-id", "abc", required_status="ready")
    assert not harness.response_matches(data, "wsl_smoke", "request-id", "other", required_status="ready")
    assert not harness.response_matches({**data, "run_id": "wrong"}, "wsl_smoke", "request-id", "abc")


def test_wait_json_rejects_file_older_than_request(tmp_path):
    path = tmp_path / "host_ready.json"
    harness.atomic_json(path, {"status": "ready"})
    stale_before = path.stat().st_mtime + 100
    clock = [0.0]

    def sleep(seconds):
        clock[0] += max(seconds, 0.01)

    with pytest.raises(TimeoutError):
        harness.wait_json(path, 0.2, clock=lambda: clock[0], sleep=sleep, not_before=stale_before)


def test_run_series_host_ready_without_run_id_reaches_playback(monkeypatch, tmp_path):
    source_path = tmp_path / "source.wav"
    harness.write_wav_atomic(source_path, np.zeros(harness.FEED_CHUNK, dtype=np.int16))
    source_info = harness.read_wav(source_path)[1]
    harness.atomic_json(tmp_path / "source_ready.json", {
        "path": str(source_path), "pcm_sha256": source_info["pcm_sha256"],
    })
    args = SimpleNamespace(
        workdir=tmp_path, output=tmp_path / "result.json", base="base",
        host_timeout=0.1, handshake_timeout=0.1,
    )
    harness.atomic_json(tmp_path / "services_ready.json", {"current": {
        "skull-capture": {"ActiveState": "inactive"}, "skull-tts": {"ActiveState": "inactive"},
    }})
    played = []

    def fake_wait(path, timeout_s, predicate=lambda data: True, **kwargs):
        name = Path(path).name
        if name == "host_direct_done.json":
            return {"status": "done"}
        matching = [variant for variant, _, _ in harness.VARIANTS
                    if name in (f"host_ready_{variant}.json", f"capture_ok_{variant}.json")]
        assert len(matching) == 1
        status = "ready" if name.startswith("host_ready_") else "ok"
        data = {"status": status, "variant": matching[0], "source_sha256": source_info["pcm_sha256"]}
        if status == "ready":
            data["capture_start"] = {
                "capture_wav": str(tmp_path / f"{matching[0]}_capture.wav"),
                "capture_timestamps_csv": str(tmp_path / f"{matching[0]}_capture_timestamps.csv"),
            }
        assert predicate(data)
        if status == "ready":
            harness.atomic_json(Path(path), data)
        return data

    def fake_play(pcm, seconds, blocksize, **kwargs):
        variant = kwargs["variant"]
        played.append(variant)
        return {
            "variant": variant, "seconds": seconds, "blocksize": blocksize,
            "chunks": [], "metrics": [], "error": None, "completed": True, "wall_s": 0.0,
        }

    monkeypatch.setattr(harness, "wait_json", fake_wait)
    monkeypatch.setattr(harness, "play_source", fake_play)
    monkeypatch.setattr(harness, "restore_services", lambda workdir: {"final": "restored"})
    harness.run_series(args)

    assert played == [name for name, _, _ in harness.VARIANTS]
    for variant in played:
        start = json.loads((tmp_path / f"playback_start_{variant}.json").read_text(encoding="utf-8"))
        assert start["variant"] == variant
    assert json.loads(args.output.read_text(encoding="utf-8"))["validation"]["complete"] is True



def test_capture_done_requires_valid_marker_analysis():
    valid = {"status": "done", "marker_analysis": {"count": 1, "missing_count": 0, "duplicate_count": 0}}
    assert harness.host_capture_ok(valid)
    assert not harness.host_capture_ok({"status": "done"})
    assert not harness.host_capture_ok({**valid, "marker_analysis": {**valid["marker_analysis"], "count": 0}})
    assert not harness.host_capture_ok({**valid, "marker_analysis": {**valid["marker_analysis"], "missing_count": 1}})
    assert not harness.host_capture_ok({**valid, "marker_analysis": {**valid["marker_analysis"], "duplicate_count": 1}})



def _series_args(tmp_path):
    source_path = tmp_path / "source.wav"
    harness.write_wav_atomic(source_path, np.zeros(harness.FEED_CHUNK, dtype=np.int16))
    source_info = harness.read_wav(source_path)[1]
    harness.atomic_json(tmp_path / "source_ready.json", {
        "path": str(source_path), "pcm_sha256": source_info["pcm_sha256"],
    })
    args = SimpleNamespace(
        workdir=tmp_path, output=tmp_path / "result.json", base="base",
        host_timeout=0.02, handshake_timeout=0.02,
    )
    harness.atomic_json(tmp_path / "services_ready.json", {"current": {
        "skull-capture": {"ActiveState": "inactive"}, "skull-tts": {"ActiveState": "inactive"},
    }})
    harness.atomic_json(tmp_path / "host_direct_done.json", {})
    return args, source_info


@pytest.mark.parametrize("stage", ("start", "done"))
def test_duplicate_playback_artifact_cannot_be_overwritten(tmp_path, stage):
    path = tmp_path / f"playback_{stage}_wsl_smoke.json"
    original = {"variant": "wsl_smoke", "run_id": "original"}
    harness.atomic_json(path, original, replace=False)
    with pytest.raises(FileExistsError, match="refusing to overwrite"):
        harness.atomic_json(path, {"run_id": "duplicate"}, replace=False)
    assert json.loads(path.read_text(encoding="utf-8")) == original


def test_atomic_json_no_replace_allows_only_one_racing_writer(tmp_path):
    path = tmp_path / "playback_start_wsl_smoke.json"
    barrier = threading.Barrier(2)
    outcomes = []

    def write(value):
        barrier.wait()
        try:
            harness.atomic_json(path, {"value": value}, replace=False)
        except FileExistsError:
            outcomes.append("duplicate")
        else:
            outcomes.append("written")

    threads = [threading.Thread(target=write, args=(value,)) for value in ("first", "second")]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=5)
    assert all(not thread.is_alive() for thread in threads)
    assert sorted(outcomes) == ["duplicate", "written"]
    assert json.loads(path.read_text(encoding="utf-8")) in ({"value": "first"}, {"value": "second"})


def test_stale_host_ready_does_not_start_playback(monkeypatch, tmp_path):
    args, source_info = _series_args(tmp_path)
    harness.atomic_json(tmp_path / "host_direct_done.json", {})
    ready_path = tmp_path / "host_ready_wsl_smoke.json"
    harness.atomic_json(ready_path, {
        "status": "ready", "variant": "wsl_smoke", "source_sha256": source_info["pcm_sha256"],
    })
    stale = ready_path.stat().st_mtime - 100
    os.utime(ready_path, (stale, stale))
    play = Mock()
    monkeypatch.setattr(harness, "play_source", play)
    monkeypatch.setattr(harness, "restore_services", lambda workdir: {"final": "restored"})

    with pytest.raises(TimeoutError):
        harness.run_series(args)
    play.assert_not_called()
    assert not (tmp_path / "playback_start_wsl_smoke.json").exists()


@pytest.mark.parametrize("stage", ("start", "done"))
def test_stale_playback_artifact_does_not_start_playback(monkeypatch, tmp_path, stage):
    args, source_info = _series_args(tmp_path)
    harness.atomic_json(tmp_path / "host_direct_done.json", {})
    ready_path = tmp_path / "host_ready_wsl_smoke.json"
    ready = {"status": "ready", "variant": "wsl_smoke", "source_sha256": source_info["pcm_sha256"],
             "capture_start": {
                 "capture_wav": str(tmp_path / "wsl_smoke_capture.wav"),
                 "capture_timestamps_csv": str(tmp_path / "wsl_smoke_capture_timestamps.csv"),
             }}
    harness.atomic_json(ready_path, ready)
    stale_path = tmp_path / f"playback_{stage}_wsl_smoke.json"
    original = {"variant": "wsl_smoke", "run_id": "old-run"}
    harness.atomic_json(stale_path, original)
    stale = stale_path.stat().st_mtime - 100
    os.utime(stale_path, (stale, stale))
    play = Mock()

    def fake_wait(path, timeout_s, predicate=lambda data: True, **kwargs):
        if Path(path).name == "host_direct_done.json":
            return {}
        assert Path(path) == ready_path
        assert predicate(ready)
        return ready

    monkeypatch.setattr(harness, "wait_json", fake_wait)
    monkeypatch.setattr(harness, "play_source", play)
    monkeypatch.setattr(harness, "restore_services", lambda workdir: {"final": "restored"})
    with pytest.raises(RuntimeError, match="stale playback artifact"):
        harness.run_series(args)
    play.assert_not_called()
    assert json.loads(stale_path.read_text(encoding="utf-8")) == original


def active_state(value="active"):
    return {"ActiveState": value, "SubState": "running" if value == "active" else "dead"}


def active_environment():
    return {"mode": "mode:current A", "mute": {"text": "Mute: no"}, "pulse": {"text": "ok"}}


def active_frame_record(msg_id, monotonic, rate=16000, samples=480, zero=False):
    return {
        "redis_id": msg_id, "observed": {"monotonic": monotonic, "utc": "2026-12-25T00:00:00+00:00"},
        "rate": rate, "samples": samples, "zero": zero,
    }


def test_active_variants_reverse_long_order():
    assert [name for name, _, _ in harness.ACTIVE_VARIANTS] == ["wsl_smoke", "wsl_50ms", "wsl_none"]
    assert harness.ACTIVE_VARIANTS[1][2] == harness.RATE // 20
    assert harness.ACTIVE_VARIANTS[2][2] is None


def test_frame_continuity_accepts_dense_frames_and_rejects_gaps():
    records = [active_frame_record(f"{1000 + index * 30}-0", 10 + index * 0.03) for index in range(3)]
    result = harness.analyze_frame_records(records)
    assert result["continuity_ok"] is True
    assert result["frames"] == 3 and result["pcm_duration_s"] == pytest.approx(0.09)
    records.append(active_frame_record("1600-0", 10.8))
    result = harness.analyze_frame_records(records)
    assert result["continuity_ok"] is False
    assert result["max_observed_gap_s"] == pytest.approx(0.74)
    assert result["max_redis_id_gap_s"] == pytest.approx(0.54)


def test_frame_continuity_rejects_bad_rate_and_out_of_order_ids():
    records = [active_frame_record("1000-0", 1.0), active_frame_record("999-0", 1.03, rate=8000)]
    result = harness.analyze_frame_records(records)
    assert result["continuity_ok"] is False
    assert result["invalid_frames"] == [1]
    assert result["out_of_order_ids"] == [1]


def test_command_timeout_is_an_error(monkeypatch):
    monkeypatch.setattr(harness.subprocess, "run", Mock(side_effect=harness.subprocess.TimeoutExpired("cmd", 1)))
    with pytest.raises(RuntimeError, match="bounded command failed"):
        harness.active_command(("systemctl", "--user", "stop", "skull.target"), 1)


def test_prepare_active_stops_target_once_and_starts_only_capture(monkeypatch, tmp_path):
    states = {unit: active_state() for unit in (harness.ACTIVE_TARGET, *harness.ACTIVE_UNITS)}
    commands = []

    def fake_command(argv, timeout_s):
        nonlocal states
        commands.append(tuple(argv))
        if argv[:4] == ("systemctl", "--user", "stop", harness.ACTIVE_TARGET):
            states = {unit: active_state("inactive") for unit in states}
        elif argv[:4] == ("systemctl", "--user", "start", "skull-capture"):
            states["skull-capture"] = active_state()
        return {"argv": list(argv), "returncode": 0, "timed_out": False}

    monkeypatch.setattr(harness, "active_command", fake_command)
    monkeypatch.setattr(harness, "active_unit_states", lambda: {unit: dict(value) for unit, value in states.items()})
    monkeypatch.setattr(harness, "unit_state", lambda unit: dict(states[unit]))
    monkeypatch.setattr(harness, "mode_mute", active_environment)
    monkeypatch.setattr(harness, "last_mic_id", lambda: b"100-0")
    monkeypatch.setattr(harness, "wait_new_mic_frame", lambda last_id, timeout_s=15: b"130-0")
    args = SimpleNamespace(workdir=tmp_path)
    result = harness.prepare_active_services(args)

    assert commands == [
        ("systemctl", "--user", "stop", harness.ACTIVE_TARGET),
        ("systemctl", "--user", "start", "skull-capture"),
    ]
    assert result["current"]["skull-capture"]["ActiveState"] == "active"
    assert all(result["current"][unit]["ActiveState"] == "inactive" for unit in harness.ACTIVE_UNITS[1:])
    assert (tmp_path / "services_initial.json").exists()
    assert (tmp_path / "services_active_ready.json").exists()
    host_ready = json.loads((tmp_path / "services_ready.json").read_text())
    assert host_ready["current"]["skull-capture"]["ActiveState"] == "active"
    assert host_ready["current"]["skull-tts"]["ActiveState"] == "inactive"


def test_restore_active_starts_target_and_restores_initial_unit_intent(monkeypatch, tmp_path):
    initial_units = {unit: active_state() for unit in (harness.ACTIVE_TARGET, *harness.ACTIVE_UNITS)}
    initial_units["skull-vision"] = active_state("inactive")
    initial = {"units": initial_units, "environment": active_environment()}
    states = {unit: active_state("inactive") for unit in initial_units}
    states["skull-capture"] = active_state()
    commands = []

    def fake_command(argv, timeout_s):
        nonlocal states
        commands.append(tuple(argv))
        if argv[:4] == ("systemctl", "--user", "start", harness.ACTIVE_TARGET):
            states = {unit: active_state() for unit in states}
        elif argv[:4] == ("systemctl", "--user", "stop", "skull-vision"):
            states["skull-vision"] = active_state("inactive")
        return {"argv": list(argv), "returncode": 0, "timed_out": False}

    monkeypatch.setattr(harness, "active_command", fake_command)
    monkeypatch.setattr(harness, "active_unit_states", lambda: {unit: dict(value) for unit, value in states.items()})
    monkeypatch.setattr(harness, "unit_state", lambda unit: dict(states[unit]))
    monkeypatch.setattr(harness, "mode_mute", active_environment)
    monkeypatch.setattr(harness, "redis_client", lambda: SimpleNamespace(ping=lambda: True))
    monkeypatch.setattr(harness, "last_mic_id", lambda: b"100-0")
    monkeypatch.setattr(harness, "wait_new_mic_frame", lambda last_id, timeout_s=15: b"130-0")
    result = harness.restore_active_services(tmp_path, initial)

    assert commands[0] == ("systemctl", "--user", "start", harness.ACTIVE_TARGET)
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

    recorder = harness.MicRecorder(tmp_path, "wsl_smoke", client_factory=Client)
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



def test_shared_workdir_rejects_source_outside_run(monkeypatch, tmp_path):
    args, source_info = _series_args(tmp_path)
    source_info["path"] = str(tmp_path / "other-root" / "source.wav")
    (tmp_path / "source_ready.json").write_text(json.dumps(source_info), encoding="utf-8")
    play = Mock()
    monkeypatch.setattr(harness, "play_source", play)
    monkeypatch.setattr(harness, "restore_services", lambda workdir: {"final": "restored"})
    with pytest.raises(RuntimeError, match="same workdir"):
        harness.run_series(args)
    play.assert_not_called()


def test_active_capture_acceptance_and_inactive_rejection(monkeypatch):
    states = {harness.ACTIVE_TARGET: {"ActiveState": "inactive"}}
    states.update({unit: {"ActiveState": "inactive"} for unit in harness.ACTIVE_UNITS})
    states["skull-capture"] = {"ActiveState": "active"}
    monkeypatch.setattr(harness, "active_unit_states", lambda: states)
    assert harness.assert_capture_only()["skull-capture"]["ActiveState"] == "active"
    states["skull-capture"] = {"ActiveState": "inactive"}
    with pytest.raises(RuntimeError, match="capture-only contract violated"):
        harness.assert_capture_only()


def test_host_ready_workdir_accepts_matching_windows_path_and_rejects_split():
    workdir = Path("/mnt/c/work/run")
    ready = {"capture_start": {
        "capture_wav": "C:/work/run/wsl_smoke_capture.wav",
        "capture_timestamps_csv": "C:/work/run/wsl_smoke_capture_timestamps.csv",
    }}
    harness.assert_host_ready_workdir(ready, workdir)
    ready["capture_start"]["capture_wav"] = "C:/work/wsl_smoke_capture.wav"
    with pytest.raises(RuntimeError, match="same workdir"):
        harness.assert_host_ready_workdir(ready, workdir)
