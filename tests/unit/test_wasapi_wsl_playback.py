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
    ready = {"status": "ready", "variant": "wsl_smoke", "source_sha256": source_info["pcm_sha256"]}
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
