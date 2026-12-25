import csv
import hashlib
import json
import struct
import sys
from pathlib import Path

import numpy as np
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "research/bench"))

import wasapi_metrics as metrics


def marker(rate, amplitude=0.35):
    t = np.arange(round(rate * metrics.MARKER_S)) / rate
    fade = np.minimum(np.minimum(t / 0.01, (metrics.MARKER_S - t) / 0.01), 1.0)
    signal = sum(np.sin(2 * np.pi * hz * t) for hz in metrics.MARKER_HZ)
    return (signal * fade * amplitude).astype(np.float32)


def put_marker(audio, rate, start_s):
    first = round(start_s * rate)
    tone = marker(rate)
    audio[first:first + len(tone)] += tone


def write_wav(path, audio, rate, float32=False):
    audio = np.asarray(audio)
    channels = 1 if audio.ndim == 1 else audio.shape[1]
    if float32:
        tag = 3
        bits = 32
        payload = audio.astype("<f4").tobytes()
    else:
        tag = 1
        bits = 16
        payload = (np.clip(audio, -1, 1) * 32767).astype("<i2").tobytes()
    align = channels * bits // 8
    fmt = struct.pack("<HHIIHHH", tag, channels, rate, rate * align, align, bits, 0)
    chunks = [(b"fmt ", fmt)]
    if float32:
        chunks.append((b"fact", struct.pack("<I", len(audio))))
    chunks.append((b"data", payload))
    body = b"WAVE"
    for kind, data in chunks:
        body += kind + struct.pack("<I", len(data)) + data + (b"\0" if len(data) & 1 else b"")
    path.write_bytes(b"RIFF" + struct.pack("<I", len(body)) + body)


def test_frames_hns_and_qpc_units():
    assert metrics.frames_to_seconds(48_000, 48_000) == 1.0
    assert metrics.frames_to_seconds(2_205, 22_050) == pytest.approx(0.1)
    assert metrics.hns_to_seconds(2_075_000) == pytest.approx(0.2075)
    assert metrics.seconds_to_hns(0.2) == 2_000_000
    assert metrics.qpc_to_seconds(25_000_000, 10_000_000) == 2.5
    with pytest.raises(ValueError):
        metrics.frames_to_seconds(1, 0)
    with pytest.raises(ValueError):
        metrics.qpc_to_seconds(1, 0)


@pytest.mark.parametrize("buffer,padding,requested,expected", [
    (4800, 0, 480, 480),
    (4800, 4320, 1000, 480),
    (4800, 4800, 1000, 0),
    (4800, 5000, 1000, 0),
    (4800, 100, 0, 0),
])
def test_bounded_render_queue(buffer, padding, requested, expected):
    assert metrics.bounded_write_frames(buffer, padding, requested) == expected


def test_bounded_render_queue_rejects_negative_counts():
    with pytest.raises(ValueError):
        metrics.bounded_write_frames(-1, 0, 1)


def test_marker_detection_and_grid_missing_and_drift():
    rate = 22_050
    audio = np.zeros(rate * 55, dtype=np.float32)
    expected_starts = (1.0, 11.0, 31.0, 51.0)
    for start in expected_starts:
        put_marker(audio, rate, start)

    detected, details = metrics.detect_markers(audio, rate)
    result = metrics.analyze_marker_grid(detected, expected_period=10.0, expected_count=6)

    assert len(detected) == 4
    assert [m["start_s"] for m in detected] == pytest.approx(expected_starts, abs=0.05)
    assert result["grid_indices"] == [0, 1, 3, 5]
    assert result["missing_count"] == 2
    assert result["duplicate_count"] == 0
    assert result["drift_s"] == pytest.approx(0.0, abs=0.02)
    assert details["onset_resolution_s"] == pytest.approx(0.01, abs=1 / rate)


def test_marker_grid_detects_duplicate_candidate():
    result = metrics.analyze_marker_grid([31.0, 1.0, 11.0, 31.2, 51.0], expected_period=10.0, expected_count=6)

    assert result["grid_indices"] == [0, 1, 3, 3, 5]
    assert result["missing_count"] == 2
    assert result["duplicate_count"] == 1
    assert result["duplicate_interval_indices"] == [2]


def test_marker_grid_single_marker_has_no_drift():
    result = metrics.analyze_marker_grid([0.3], expected_period=10.0, expected_count=1)

    assert result["count"] == 1
    assert result["missing_count"] == 0
    assert result["drift_s"] is None
    assert result["drift_ppm"] is None


def test_marker_grid_reports_linear_drift():
    result = metrics.analyze_marker_grid([0.0, 10.0, 20.001, 30.003], expected_period=10.0)

    assert result["drift_s"] == pytest.approx(0.003)
    assert result["drift_ppm"] == pytest.approx(78.5714, abs=0.001)
    assert result["fitted_period_s"] == pytest.approx(10.0007857, abs=0.000001)


def test_match_markers_reports_send_to_loopback_latency():
    analysis = metrics.analyze_marker_grid([
        {"start_s": 0.3, "observed_qpc": 13_000_000},
        {"start_s": 10.3, "observed_qpc": 113_000_000},
    ], 10.0, 2)
    sends = [
        {"marker_index": 0, "qpc": 10_000_000},
        {"marker_index": 1, "qpc": 110_000_000},
    ]

    result = metrics.match_markers(sends, analysis, 10_000_000)

    assert result["missing_send_indices"] == []
    assert [row["send_to_loopback_s"] for row in result["matched"]] == pytest.approx([0.3, 0.3])
    assert result["latency_s"]["median_s"] == pytest.approx(0.3)


def test_reconstructs_all_marker_sends_from_multi_marker_source(tmp_path):
    feed_path = tmp_path / "feed.csv"
    feed_path.write_text(
        "sequence,host_qpc,utc_ticks,source_frame_start,frames,render_frame_start\n"
        "0,1000,1,0,1000,0\n"
        "1,2000,2,1000,1000,1000\n"
        "2,3000,3,2000,1000,2000\n",
        encoding="utf-8",
    )
    run = {
        "source_wav": str(tmp_path / "source.wav"),
        "feed_csv": str(feed_path),
        "render_frames_submitted": 3000,
        "configuration": {"stream_format": {"sample_rate": 100}},
    }
    ready = {"markers": [{"index": 0, "start_s": 0.0}, {"index": 1, "start_s": 25.8}]}

    events = metrics._send_events(run, ready)

    assert [event["marker_index"] for event in events] == [0, 1]
    assert [event["qpc"] for event in events] == [1000, 3000]
    assert events[1]["render_frame_start"] == 2580


def test_qpc_utc_and_wsl_monotonic_synchronization():
    frequency = 10_000_000
    base_qpc = 500_000_000_000
    base_utc_ticks = 639_000_000_000_000_000
    base_wsl_ns = 123_456_789_000_000_000
    samples = []
    for index in range(6):
        elapsed = index * 2.0
        qpc = base_qpc + round(elapsed * frequency)
        utc_s = elapsed * 1.000002
        wsl_s = elapsed * 0.999998
        samples.append({
            "qpc": qpc,
            "qpc_frequency": frequency,
            "utc_ticks": base_utc_ticks + round(utc_s * 10_000_000),
            "wsl_monotonic_ns": base_wsl_ns + round(wsl_s * 1e9),
        })

    result = metrics.estimate_clock_sync(samples)

    assert result["sample_count"] == 6
    assert result["utc_from_qpc"]["drift_ppm"] == pytest.approx(2.0, abs=0.01)
    assert result["wsl_monotonic_from_qpc"]["drift_ppm"] == pytest.approx(-2.0, abs=0.01)
    assert result["estimated_sync_error_s"] < 1e-6


def test_sync_request_response_uncertainty():
    result = metrics.sync_uncertainty_from_pairs([
        {"windows_before_utc_ns": 1_000_000_000, "windows_after_utc_ns": 1_020_000_000, "wsl_utc_ns": 1_014_000_000},
        {"windows_before_utc_ns": 2_000_000_000, "windows_after_utc_ns": 2_010_000_000, "wsl_utc_ns": 2_006_000_000},
    ])

    assert result["pair_count"] == 2
    assert result["wsl_minus_windows_utc_median_s"] == pytest.approx(0.0025)
    assert result["estimated_uncertainty_s"] == pytest.approx(0.010)


@pytest.mark.parametrize("float32", [False, True])
def test_read_pcm16_and_float32_wav(tmp_path, float32):
    path = tmp_path / ("float.wav" if float32 else "pcm.wav")
    audio = np.zeros((8820, 2), dtype=np.float32)
    put_marker(audio[:, 0], 22_050, 0.1)
    audio[:, 1] = audio[:, 0]
    write_wav(path, audio, 22_050, float32=float32)

    decoded, info = metrics.read_wav(path)

    assert info["channels"] == 2
    assert info["sample_rate"] == 22_050
    assert info["format_tag"] == (3 if float32 else 1)
    assert len(decoded) == 8820
    assert np.max(np.abs(decoded)) > 0.2


def test_capture_jsonl_telemetry_summary(tmp_path):
    telemetry_path = tmp_path / "wsl_smoke_telemetry.jsonl"
    telemetry_path.write_text(
        json.dumps({"capture_padding_frames": 0, "capture_stream_latency_hns": 0}) + "\n"
        + json.dumps({"capture_padding_frames": 480, "capture_stream_latency_hns": 100000}) + "\n",
        encoding="utf-8",
    )
    run = {"source_wav": str(tmp_path / "source.wav"), "telemetry_jsonl": str(telemetry_path)}

    result = metrics._telemetry_summary(run)

    assert result["capture_padding_frames"] == {"min": 0.0, "median": 240.0, "max": 480.0}
    assert result["capture_stream_latency_hns"] == {"min": 0.0, "median": 50000.0, "max": 100000.0}
    assert result["telemetry_samples"] == 2


def test_analyze_direct_run_end_to_end(tmp_path):
    rate = 22_050
    frequency = 10_000_000
    source = np.zeros(rate * 2, dtype=np.float32)
    put_marker(source, rate, 0.0)
    source_path = tmp_path / "source.wav"
    write_wav(source_path, source, rate)

    capture = np.zeros((round(rate * 4.6), 2), dtype=np.float32)
    put_marker(capture[:, 0], rate, 0.3)
    put_marker(capture[:, 0], rate, 2.3)
    capture[:, 1] = capture[:, 0]
    capture_path = tmp_path / "direct_capture.wav"
    write_wav(capture_path, capture, rate, float32=True)

    origin_qpc = 1_000_000_000_000
    timestamps_path = tmp_path / "direct_capture_timestamps.csv"
    timestamps_path.write_text(
        "packet_index,capture_frame_start,frames,flags,device_position,qpc_position,host_qpc,utc_ticks\n"
        f"0,0,{len(capture)},0,0,{origin_qpc},{origin_qpc},639000000000000000\n",
        encoding="utf-8",
    )
    sends_path = tmp_path / "direct_send_markers.csv"
    sends_path.write_text(
        "marker_index,host_qpc,utc_ticks,render_frame_start,source_frame_start\n"
        f"0,{origin_qpc + 2_000_000},639000000000000000,0,0\n"
        f"1,{origin_qpc + 22_000_000},639000000002000000,{2 * rate},0\n",
        encoding="utf-8",
    )
    telemetry_path = tmp_path / "direct_smoke_telemetry.csv"
    telemetry_path.write_text(
        "render_padding_frames,render_free_frames,render_buffer_frames,render_stream_latency_hns\n"
        "1102,1103,2205,0\n",
        encoding="utf-8",
    )
    run = {
        "variant": "direct_smoke",
        "status": "capture_complete",
        "source_wav": str(source_path),
        "source_sha256": metrics.read_wav(source_path)[1]["pcm_sha256"],
        "source_wav_sha256": hashlib.sha256(source_path.read_bytes()).hexdigest(),
        "source_duration_s": 2.0,
        "render_frames_submitted": 4 * rate,
        "send_markers_csv": str(sends_path),
        "telemetry_csv": str(telemetry_path),
        "capture_start": {"capture_wav": str(capture_path), "capture_timestamps_csv": str(timestamps_path)},
        "capture_stop": {"capture_duration_s": 4.6, "capture_discontinuities": 0, "capture_timestamp_errors": 0},
        "configuration": {
            "qpc_frequency": frequency,
            "stream_format": {"sample_rate": rate, "channels": 2, "format_tag_name": "IEEE_FLOAT"},
            "endpoint": {"name": "synthetic", "id": "synthetic-id", "state_name": "ACTIVE"},
            "render": {
                "requested_buffer_hns": 1_000_000, "actual_buffer_frames": 2205,
                "actual_buffer_s": 0.1, "stream_latency_hns": 0,
            },
            "capture": {
                "requested_buffer_hns": 2_000_000, "actual_buffer_frames": 4410,
                "actual_buffer_s": 0.2, "stream_latency_hns": 0,
            },
        },
    }
    run_path = tmp_path / "direct_smoke_run.json"
    run_path.write_text(json.dumps(run), encoding="utf-8")
    output_path = tmp_path / "direct_smoke_done.json"

    assert metrics.analyze_run(run_path, output_path) == 0
    result = json.loads(output_path.read_text(encoding="utf-8"))

    assert result["status"] == "done"
    assert result["marker_analysis"]["count"] == 2
    assert result["marker_analysis"]["missing_count"] == 0
    assert len(result["matching"]["matched"]) == 2
    assert result["matching"]["latency_s"]["median_s"] == pytest.approx(0.1, abs=0.06)
    assert result["windows_mix_only"] is True

    prefix = tmp_path / "published"
    assert metrics.publish([output_path], prefix) == 0
    assert json.loads(prefix.with_suffix(".json").read_text(encoding="utf-8"))["runs"]["direct_smoke"]["status"] == "done"
    with prefix.with_suffix(".csv").open(encoding="utf-8", newline="") as handle:
        rows = list(csv.DictReader(handle))
    assert rows[0]["markers_detected"] == "2"
    assert rows[0]["actual_render_buffer_frames"] == "2205"
    assert rows[0]["actual_capture_buffer_frames"] == "4410"
    assert rows[0]["queue_bound_violations"] == "0"
    assert float(rows[0]["latency_p95_s"]) == pytest.approx(0.1, abs=0.06)
    markdown = prefix.with_suffix(".md").read_text(encoding="utf-8")
    assert "synthetic" in markdown
    assert "p95" in markdown
    assert "Windows mix" in markdown

    failure_path = tmp_path / "failed_smoke_analysis.json"
    failure_path.write_text(json.dumps({
        "variant": "direct_smoke",
        "status": "failed",
        "source_duration_s": 10.0000416667,
        "marker_analysis": {
            "count": 2,
            "expected_count": 1,
            "missing_count": 0,
            "duplicate_count": 1,
            "markers": [{"start_s": 0.1}, {"start_s": 10.1, "duration_s": 0.14}],
        },
    }), encoding="utf-8")
    failure_prefix = tmp_path / "published_with_failure"
    verification_path = tmp_path / "verification.json"
    verification_path.write_text(json.dumps({"checks": [{"command": "pytest", "exit_code": 0, "result": "629 passed"}]}), encoding="utf-8")
    assert metrics.publish([output_path], failure_prefix, [failure_path], skipped=("wsl_none",), verification=verification_path) == 0
    published = json.loads(failure_prefix.with_suffix(".json").read_text(encoding="utf-8"))
    assert published["unprocessed_failures"][0]["marker_analysis"]["duplicate_count"] == 1
    with failure_prefix.with_suffix(".csv").open(encoding="utf-8", newline="") as handle:
        failure_row = list(csv.DictReader(handle))[1]
    assert failure_row["status"] == "failed"
    assert failure_row["duplicates"] == "1"
    assert "attempts/direct_smoke_wrap" in failure_prefix.with_suffix(".md").read_text(encoding="utf-8")
    assert published["not_run"][0]["variant"] == "wsl_none"
    assert published["verification"]["checks"][0]["exit_code"] == 0
    assert "wsl_none" in failure_prefix.with_suffix(".md").read_text(encoding="utf-8")
    assert "629 passed" in failure_prefix.with_suffix(".md").read_text(encoding="utf-8")
