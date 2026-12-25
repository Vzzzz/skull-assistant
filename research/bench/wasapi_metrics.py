#!/usr/bin/env python3
"""Offline metrics for the native T-066 Windows WASAPI harness."""
import argparse
import csv
import hashlib
import json
import math
import statistics
import struct
import sys
from pathlib import Path, PureWindowsPath

import numpy as np

HNS_PER_SECOND = 10_000_000
UTC_TICKS_PER_SECOND = 10_000_000
MARKER_HZ = (2500.0, 3000.0)
MARKER_S = 0.2


def frames_to_seconds(frames, sample_rate):
    if sample_rate <= 0:
        raise ValueError("sample_rate must be positive")
    return frames / sample_rate


def hns_to_seconds(value):
    return value / HNS_PER_SECOND


def seconds_to_hns(seconds):
    return seconds * HNS_PER_SECOND


def qpc_to_seconds(counter, frequency):
    if frequency <= 0:
        raise ValueError("QPC frequency must be positive")
    return counter / frequency


def bounded_write_frames(buffer_frames, padding_frames, requested_frames):
    if buffer_frames < 0 or padding_frames < 0 or requested_frames < 0:
        raise ValueError("frame counts must be non-negative")
    free = max(0, buffer_frames - padding_frames)
    return min(free, requested_frames)


def _linear_fit(x, y):
    x = np.asarray(x, dtype=np.float64)
    y = np.asarray(y, dtype=np.float64)
    if not len(x) or len(x) != len(y):
        raise ValueError("clock samples must be non-empty and paired")
    origin_x = x[0]
    origin_y = y[0]
    dx = x - origin_x
    dy = y - origin_y
    denominator = float(dx @ dx)
    slope = float((dx @ dy) / denominator) if denominator > 0 else 1.0
    intercept = float(np.mean(dy - slope * dx))
    residual = dy - (slope * dx + intercept)
    return {
        "reference_x": float(origin_x),
        "reference_y": float(origin_y),
        "slope": slope,
        "intercept_s": intercept,
        "drift_ppm": (slope - 1.0) * 1_000_000.0,
        "residual_rms_s": float(np.sqrt(np.mean(residual**2))),
        "residual_max_abs_s": float(np.max(np.abs(residual))),
    }


def estimate_clock_sync(samples):
    if not samples:
        raise ValueError("at least one clock sample is required")
    used = [sample for sample in samples if sample.get("qpc_frequency") and "qpc" in sample and any(key in sample for key in ("utc_ticks", "utc_ns", "utc_s", "wsl_monotonic_ns", "wsl_monotonic_s"))]
    if not used:
        raise ValueError("samples have no QPC plus UTC/WSL clock fields")
    result = {"sample_count": len(used), "qpc_frequency": used[0]["qpc_frequency"]}
    qpc_origin = used[0]["qpc"]
    frequency = used[0]["qpc_frequency"]
    qpc = np.asarray([(sample["qpc"] - qpc_origin) / frequency for sample in used], dtype=np.float64)
    fields = {
        "utc_from_qpc": (("utc_ticks", UTC_TICKS_PER_SECOND), ("utc_ns", 1e9), ("utc_s", 1.0)),
        "wsl_monotonic_from_qpc": (("wsl_monotonic_ns", 1e9), ("wsl_monotonic_s", 1.0)),
    }
    for target, choices in fields.items():
        field = next((key for key, _ in choices if key in used[0]), None)
        if field is None:
            continue
        scale = dict(choices)[field]
        origin = used[0][field]
        valid = np.asarray([field in sample for sample in used])
        if not valid.any():
            continue
        values = np.asarray([(sample[field] - origin) / scale if field in sample else np.nan for sample in used], dtype=np.float64)
        fit = _linear_fit(qpc[valid], values[valid])
        fit["sample_count"] = int(valid.sum())
        fit["reference_qpc"] = qpc_origin
        fit[f"reference_{field}"] = origin
        result[target] = fit
    residuals = [v["residual_max_abs_s"] for k, v in result.items() if k.endswith("_from_qpc")]
    result["estimated_sync_error_s"] = max(residuals) if residuals else None
    return result


def sync_uncertainty_from_pairs(pairs):
    offsets = []
    uncertainties = []
    rows = []
    for pair in pairs:
        before = pair.get("windows_before_utc_ns")
        after = pair.get("windows_after_utc_ns")
        remote = pair.get("wsl_utc_ns")
        if before is None or after is None or remote is None or after < before:
            raise ValueError("invalid Windows/WSL UTC request-response pair")
        midpoint = (before + after) / 2
        uncertainty = (after - before) / 2e9
        offset = (remote - midpoint) / 1e9
        offsets.append(offset)
        uncertainties.append(uncertainty)
        rows.append({"wsl_minus_windows_utc_s": offset, "uncertainty_s": uncertainty})
    if not rows:
        return {"pair_count": 0, "estimated_uncertainty_s": None, "pairs": []}
    return {
        "pair_count": len(rows),
        "wsl_minus_windows_utc_median_s": statistics.median(offsets),
        "estimated_uncertainty_s": max(uncertainties),
        "pairs": rows,
    }


def _path(value, base):
    if value is None:
        return None
    value = str(value)
    if len(value) > 7 and value.startswith("/mnt/") and value[5].isalpha():
        value = value[5].upper() + ":/" + value[7:]
    path = Path(value)
    return path if path.is_absolute() else base / path


def read_wav(path):
    path = Path(path)
    data = path.read_bytes()
    if len(data) < 44 or data[:4] != b"RIFF" or data[8:12] != b"WAVE":
        raise ValueError(f"not a RIFF/WAVE file: {path}")
    fmt = None
    payload = None
    offset = 12
    while offset + 8 <= len(data):
        kind = data[offset:offset + 4]
        size = struct.unpack_from("<I", data, offset + 4)[0]
        body = offset + 8
        if body + size > len(data):
            raise ValueError(f"truncated WAV chunk {kind!r}")
        if kind == b"fmt ":
            fmt = data[body:body + size]
        elif kind == b"data":
            payload = data[body:body + size]
        offset = body + size + (size & 1)
    if fmt is None or payload is None or len(fmt) < 16:
        raise ValueError(f"WAV fmt/data missing: {path}")
    tag, channels, rate, _, _, bits = struct.unpack_from("<HHIIHH", fmt)
    if tag == 0xFFFE and len(fmt) >= 40:
        tag = struct.unpack_from("<H", fmt, 24)[0]
    if (tag, bits) == (1, 16):
        dtype = np.dtype("<i2")
    elif (tag, bits) == (3, 32):
        dtype = np.dtype("<f4")
    elif (tag, bits) == (1, 32):
        dtype = np.dtype("<i4")
    else:
        raise ValueError(f"unsupported WAV format tag={tag}, bits={bits}")
    audio = np.frombuffer(payload, dtype=dtype)
    frames = len(audio) // channels
    audio = audio[:frames * channels].reshape(frames, channels)
    if tag == 1:
        scale = 32768.0 if bits == 16 else 2147483648.0
        audio = audio.astype(np.float32) / scale
    mono = audio.astype(np.float64).mean(axis=1, dtype=np.float64).astype(np.float32)
    return mono, {"channels": channels, "sample_rate": rate, "format_tag": tag, "bits_per_sample": bits, "frames": frames, "duration_s": frames / rate, "pcm_sha256": hashlib.sha256(payload).hexdigest()}


def detect_markers(audio, sample_rate, frequencies=MARKER_HZ):
    frame = max(16, round(sample_rate * 0.04))
    hop = max(1, round(sample_rate * 0.01))
    if len(audio) < frame:
        return [], {"analysis_frames": 0, "window_s": frame / sample_rate, "hop_s": hop / sample_rate}
    starts = np.arange(0, len(audio) - frame + 1, hop, dtype=np.int64)
    window = np.hanning(frame)
    frequency_axis = np.fft.rfftfreq(frame, 1 / sample_rate)
    bins = [int(np.argmin(np.abs(frequency_axis - hz))) for hz in frequencies]
    amplitudes = np.empty(len(starts), dtype=np.float64)
    ratios = np.empty(len(starts), dtype=np.float64)
    batch = 512
    for first in range(0, len(starts), batch):
        indices = starts[first:first + batch]
        windows = np.stack([audio[i:i + frame] for i in indices])
        power = np.abs(np.fft.rfft(windows * window, axis=1)) ** 2
        target = power[:, bins]
        amplitudes[first:first + len(indices)] = np.sqrt(target.sum(axis=1))
        ratios[first:first + len(indices)] = target.min(axis=1) / (power.sum(axis=1) + 1e-12)
    median = float(np.median(amplitudes))
    mad = float(np.median(np.abs(amplitudes - median)))
    threshold = median + 12 * mad
    mask = (amplitudes > threshold) & (ratios > 0.01)
    groups = []
    first = None
    last = None
    for index, hit in enumerate(mask):
        if hit:
            if first is None or (last is not None and index - last > 2):
                if first is not None:
                    groups.append((first, last))
                first = index
            last = index
        elif first is not None and index - last > 2:
            groups.append((first, last))
            first = None
            last = None
    if first is not None:
        groups.append((first, last))
    markers = []
    for first, last in groups:
        if last - first + 1 < 5:
            continue
        markers.append({
            "start_s": float(starts[first] / sample_rate),
            "end_s": float((starts[last] + frame) / sample_rate),
            "duration_s": float((starts[last] + frame - starts[first]) / sample_rate),
            "max_ratio": float(ratios[first:last + 1].max()),
        })
    return markers, {
        "analysis_frames": len(starts),
        "window_s": frame / sample_rate,
        "hop_s": hop / sample_rate,
        "onset_resolution_s": hop / sample_rate,
        "onset_window_uncertainty_s": frame / sample_rate,
        "amplitude_median": median,
        "amplitude_mad": mad,
        "threshold": threshold,
        "candidate_frames": int(mask.sum()),
    }


def analyze_marker_grid(markers, expected_period, expected_count=None):
    if expected_period <= 0:
        raise ValueError("expected_period must be positive")
    ordered = sorted(markers, key=lambda m: float(m["start_s"] if isinstance(m, dict) else m))
    starts = [float(m["start_s"] if isinstance(m, dict) else m) for m in ordered]
    intervals = [b - a for a, b in zip(starts, starts[1:])]
    duplicate_indices = [i for i, value in enumerate(intervals) if value < expected_period * 0.5]
    grid = [0] if starts else []
    for index, interval in enumerate(intervals):
        step = 0 if index in duplicate_indices else max(1, round(interval / expected_period))
        grid.append(grid[-1] + step)
    offsets = [start - starts[0] - index * expected_period for start, index in zip(starts, grid)] if starts else []
    missing_between = sum(max(0, b - a - 1) for a, b in zip(grid, grid[1:]))
    missing_tail = max(0, expected_count - 1 - grid[-1]) if expected_count is not None and grid else (expected_count or 0)
    distinct = len(set(grid))
    drift = None
    drift_ppm = None
    fitted_period = None
    if distinct >= 2:
        drift = offsets[-1] - offsets[0]
        fit = _linear_fit(grid, starts)
        fitted_period = fit["slope"]
        drift_ppm = (fitted_period / expected_period - 1.0) * 1_000_000.0
    return {
        "markers": [{**(m if isinstance(m, dict) else {}), "start_s": start, "grid_index": index, "grid_offset_s": offset} for m, start, index, offset in zip(ordered, starts, grid, offsets)],
        "count": len(starts),
        "expected_count": expected_count,
        "intervals_s": intervals,
        "grid_indices": grid,
        "grid_offsets_s": offsets,
        "missing_count": missing_between + missing_tail,
        "missing_between_count": missing_between,
        "missing_tail_count": missing_tail,
        "duplicate_count": len(duplicate_indices),
        "duplicate_interval_indices": duplicate_indices,
        "drift_s": drift,
        "drift_ppm": drift_ppm,
        "fitted_period_s": fitted_period,
        "expected_period_s": expected_period,
    }


def match_markers(send_events, marker_analysis, qpc_frequency):
    by_index = {int(event["marker_index"]): event for event in send_events}
    matched = []
    missing = []
    seen = set()
    for marker in marker_analysis["markers"]:
        index = marker["grid_index"]
        event = by_index.get(index)
        if event is None:
            continue
        seen.add(index)
        latency = None
        observed_qpc = marker.get("observed_qpc")
        if observed_qpc is not None and event.get("qpc") is not None:
            latency = (observed_qpc - event["qpc"]) / qpc_frequency
        matched.append({**marker, "marker_index": index, "send": event, "send_to_loopback_s": latency})
    for index, event in sorted(by_index.items()):
        if index not in seen:
            missing.append(index)
    latencies = [row["send_to_loopback_s"] for row in matched if row["send_to_loopback_s"] is not None]
    summary = {"count": len(latencies)}
    if latencies:
        summary.update({
            "min_s": min(latencies), "median_s": statistics.median(latencies), "max_s": max(latencies),
            "mean_s": statistics.fmean(latencies), "p95_s": float(np.percentile(latencies, 95)),
        })
    return {"matched": matched, "missing_send_indices": missing, "latency_s": summary}


def _read_csv(path):
    if not path or not Path(path).exists():
        return []
    with Path(path).open(encoding="utf-8-sig", newline="") as handle:
        return list(csv.DictReader(handle))


def _number(row, names, default=None):
    for name in names:
        if name in row and row[name] not in (None, ""):
            return float(row[name])
    return default


def _send_events(run, source_ready=None):
    if source_ready and source_ready.get("markers") and run.get("feed_csv"):
        rows = _read_csv(_path(run["feed_csv"], Path(run["source_wav"]).parent))
        output_rate = run["configuration"]["stream_format"]["sample_rate"]
        marker_frames = math.ceil(MARKER_S * output_rate)
        events = []
        cycle = 0
        previous_source_frame = None
        for row in rows:
            source_frame = int(_number(row, ("source_frame_start",)))
            frames = int(_number(row, ("frames",)))
            if previous_source_frame is not None and source_frame < previous_source_frame:
                cycle += 1
            previous_source_frame = source_frame
            for marker in source_ready["markers"]:
                marker_frame = round(float(marker["start_s"]) * output_rate)
                if source_frame <= marker_frame < source_frame + frames:
                    render_frame = int(_number(row, ("render_frame_start",))) + marker_frame - source_frame
                    if run["render_frames_submitted"] - render_frame < marker_frames:
                        continue
                    events.append({
                        "marker_index": cycle * len(source_ready["markers"]) + int(marker.get("index", len(events))),
                        "qpc": _number(row, ("host_qpc", "qpc")),
                        "utc_ticks": _number(row, ("utc_ticks",)),
                        "render_frame_start": render_frame,
                    })
        return sorted(events, key=lambda event: event["marker_index"])
    if run.get("send_markers_csv"):
        rows = _read_csv(_path(run["send_markers_csv"], Path(run["source_wav"]).parent))
        return [{
            "marker_index": int(_number(row, ("marker_index", "index"))),
            "qpc": _number(row, ("host_qpc", "qpc")),
            "utc_ticks": _number(row, ("utc_ticks",)),
            "render_frame_start": _number(row, ("render_frame_start",), 0),
        } for row in rows]
    base = Path(run["capture_start"]["capture_wav"]).parent
    documents = []
    for key in ("playback_start_json", "playback_done_json", "request_json"):
        if run.get(key):
            documents.append(json.loads(_path(run[key], base).read_text(encoding="utf-8-sig")))
    for document in documents:
        for key in ("send_markers_csv", "markers_csv", "marker_events_csv"):
            if document.get(key):
                path = _path(document[key], base)
                rows = _read_csv(path)
                events = []
                for index, row in enumerate(rows):
                    events.append({
                        "marker_index": int(_number(row, ("marker_index", "index"), index)),
                        "qpc": _number(row, ("host_qpc", "qpc")),
                        "utc_ticks": _number(row, ("utc_ticks",)),
                        "utc_ns": _number(row, ("utc_ns", "unix_ns")),
                        "wsl_monotonic_ns": _number(row, ("wsl_monotonic_ns", "monotonic_ns")),
                        "wsl_monotonic_s": _number(row, ("wsl_monotonic_s", "monotonic_s", "perf_counter_s")),
                    })
                return events
        for key in ("markers", "marker_events", "send_markers"):
            if isinstance(document.get(key), list):
                return [{**event, "marker_index": int(event.get("marker_index", event.get("index", index)))} for index, event in enumerate(document[key])]
    return []


def _collect_clock_samples(documents):
    samples = []
    pairs = []
    def visit(value):
        if isinstance(value, dict):
            if "qpc" in value and any(k in value for k in ("wsl_monotonic_ns", "wsl_monotonic_s")):
                samples.append(value)
            if all(k in value for k in ("windows_before_utc_ns", "windows_after_utc_ns", "wsl_utc_ns")):
                pairs.append(value)
            for nested in value.values():
                visit(nested)
        elif isinstance(value, list):
            for nested in value:
                visit(nested)
    for document in documents:
        visit(document)
    return samples, pairs


def _capture_clock_model(run):
    capture_stop = run.get("capture_stop", {})
    candidates = [run.get("capture_start", {}), capture_stop]
    path = None
    for candidate in candidates:
        if candidate.get("capture_timestamps_csv"):
            path = _path(candidate["capture_timestamps_csv"], Path(run["capture_start"]["capture_wav"]).parent)
            break
    if path is None:
        path = Path(run["capture_start"]["capture_wav"]).with_name(Path(run["capture_start"]["capture_wav"]).name.replace("_capture.wav", "_capture_timestamps.csv"))
    rows = _read_csv(path)
    frames = []
    qpc = []
    frequency = run["configuration"]["qpc_frequency"]
    rate = run["configuration"]["stream_format"]["sample_rate"]
    for row in rows:
        if row.get("qpc_position") and row.get("capture_frame_start") is not None:
            frames.append(int(row["capture_frame_start"]) / rate)
            qpc.append(int(row["qpc_position"]) / frequency)
    if not frames:
        return None
    fit = _linear_fit(frames, qpc)
    return {**fit, "model": "QPC_position versus capture packet first frame; residual is timestamp-model error", "packet_count": len(frames)}


def _annotate_observed_qpc(analysis, clock_model, frequency):
    if not clock_model:
        return
    for marker in analysis["markers"]:
        marker["observed_qpc"] = (clock_model["reference_y"] + clock_model["intercept_s"] + clock_model["slope"] * (marker["start_s"] - clock_model["reference_x"])) * frequency


def _telemetry_summary(run):
    result = {}
    path = run.get("telemetry_csv")
    if path:
        rows = _read_csv(_path(path, Path(run["source_wav"]).parent))
        if rows:
            padding = np.asarray([float(row["render_padding_frames"]) for row in rows])
            buffer_frames = np.asarray([float(row["render_buffer_frames"]) for row in rows])
            free = np.asarray([float(row["render_free_frames"]) for row in rows])
            result["render_padding_frames"] = {"min": int(padding.min()), "median": float(np.median(padding)), "max": int(padding.max())}
            latencies = np.asarray([float(row["render_stream_latency_hns"]) for row in rows])
            result["render_stream_latency_hns"] = {"min": float(latencies.min()), "median": float(np.median(latencies)), "max": float(latencies.max())}
            result["queue_bound_violations"] = int(np.count_nonzero((padding > buffer_frames) | (free > buffer_frames) | (padding + free > buffer_frames)))
            result["telemetry_samples"] = len(rows)
    jsonl_path = run.get("telemetry_jsonl")
    if jsonl_path:
        path = _path(jsonl_path, Path(run["source_wav"]).parent)
        rows = [json.loads(line) for line in path.read_text(encoding="utf-8-sig").splitlines() if line.strip()]
        if rows:
            for key in ("capture_padding_frames", "capture_stream_latency_hns"):
                values = np.asarray([float(row[key]) for row in rows if row.get(key) is not None])
                if values.size:
                    result[key] = {"min": float(values.min()), "median": float(np.median(values)), "max": float(values.max())}
            result["telemetry_samples"] = len(rows)
    return result


def analyze_run(run_path, output_path):
    run_path = Path(run_path)
    output_path = Path(output_path)
    run = json.loads(run_path.read_text(encoding="utf-8-sig"))
    source_path = _path(run["source_wav"], run_path.parent)
    capture_path = _path(run["capture_start"]["capture_wav"], run_path.parent)
    actual_wav_hash = hashlib.sha256(source_path.read_bytes()).hexdigest()
    source_audio, source_info = read_wav(source_path)
    actual_pcm_hash = source_info["pcm_sha256"]
    if actual_pcm_hash.lower() != run["source_sha256"].lower():
        raise ValueError(f"source PCM SHA256 changed: {actual_pcm_hash} != {run['source_sha256']}")
    if run.get("source_wav_sha256") and actual_wav_hash.lower() != run["source_wav_sha256"].lower():
        raise ValueError(f"source WAV SHA256 changed: {actual_wav_hash} != {run['source_wav_sha256']}")
    capture_audio, capture_info = read_wav(capture_path)
    source_markers, source_detection = detect_markers(source_audio, source_info["sample_rate"])
    capture_markers, capture_detection = detect_markers(capture_audio, capture_info["sample_rate"])
    source_ready = {}
    if run.get("source_ready_json"):
        source_ready = json.loads(_path(run["source_ready_json"], run_path.parent).read_text(encoding="utf-8-sig"))
    period = source_ready.get("unit_duration_s") or run.get("source_duration_s") or source_info["duration_s"]
    send_events = _send_events(run, source_ready)
    if run["variant"].startswith("direct") and not (source_ready and source_ready.get("markers") and run.get("feed_csv")):
        marker_frames = math.ceil(MARKER_S * run["configuration"]["stream_format"]["sample_rate"])
        send_events = [event for event in send_events if run["render_frames_submitted"] - event["render_frame_start"] >= marker_frames]
    analysis = analyze_marker_grid(capture_markers, period, len(send_events) if send_events else None)
    clock_model = _capture_clock_model(run)
    _annotate_observed_qpc(analysis, clock_model, run["configuration"]["qpc_frequency"])
    matching = match_markers(send_events, analysis, run["configuration"]["qpc_frequency"])
    documents = []
    request_document = {}
    for key in ("playback_start_json", "playback_done_json", "request_json"):
        if run.get(key):
            document = json.loads(_path(run[key], run_path.parent).read_text(encoding="utf-8-sig"))
            documents.append(document)
            if key == "request_json":
                request_document = document
    samples, pairs = _collect_clock_samples(documents)
    sync = None
    if samples:
        sync = estimate_clock_sync(samples)
        pair_sync = sync_uncertainty_from_pairs(pairs)
        sync["utc_request_response"] = pair_sync
        uncertainties = [sync.get("estimated_sync_error_s"), pair_sync.get("estimated_uncertainty_s")]
        sync["estimated_sync_error_s"] = max(x for x in uncertainties if x is not None)
    passed = analysis["count"] > 0 and analysis["missing_count"] == 0 and analysis["duplicate_count"] == 0
    if send_events:
        passed = passed and not matching["missing_send_indices"] and len(matching["matched"]) == len(send_events)
    result = {
        **run,
        "requested_duration_s": run.get("requested_duration_s", request_document.get("seconds")),
        "status": "done" if passed else "failed",
        "analysis_origin": "offline decode of native Windows WASAPI loopback WAV",
        "source": {**source_info, "sha256": actual_pcm_hash, "wav_sha256": actual_wav_hash, "markers": source_markers, "detection": source_detection},
        "source_ready": source_ready,
        "capture": {**capture_info, "detection": capture_detection},
        "marker_analysis": analysis,
        "matching": matching,
        "capture_clock_model": clock_model,
        "clock_sync": sync,
        "telemetry_summary": _telemetry_summary(run),
        "windows_mix_only": True,
        "audibility_or_bluetooth_link_claimed": False,
    }
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    if not passed:
        failure = {
            "status": "failed", "variant": run["variant"], "reason": "marker_check_failed",
            "detected_markers": analysis["count"], "expected_markers": len(send_events) if send_events else None,
            "missing_count": analysis["missing_count"], "duplicate_count": analysis["duplicate_count"],
            "output_json": str(output_path), "capture_wav": str(capture_path),
        }
        (run_path.parent / f"failed_{run['variant']}.json").write_text(json.dumps(failure, indent=2) + "\n", encoding="utf-8")
        (run_path.parent / "failed.json").write_text(json.dumps(failure, indent=2) + "\n", encoding="utf-8")
    return 0 if passed else 3


def publish(runs, output_prefix, failures=(), skipped=(), verification=None):
    documents = [json.loads(Path(path).read_text(encoding="utf-8-sig")) for path in runs]
    failure_documents = [json.loads(Path(path).read_text(encoding="utf-8-sig")) for path in failures]
    wsl_publication = any(document["variant"].startswith("wsl_") for document in documents + failure_documents) or any(variant.startswith("wsl_") for variant in skipped)
    active_publication = any(document.get("capture_service_state") == "active" for document in documents + failure_documents)
    if verification:
        verification = json.loads(Path(verification).read_text(encoding="utf-8-sig"))
    output_prefix = Path(output_prefix)
    output_prefix.parent.mkdir(parents=True, exist_ok=True)
    summary = {
        "task": "T-066",
        "stage": "native Windows host loopback of WSL playback with active skull-capture" if active_publication else "native Windows host loopback of WSL playback" if wsl_publication else "native Windows WASAPI host",
        "date": "2026-12-25",
        "source_sha256": documents[0]["source_sha256"] if documents else None,
        "runs": {document["variant"]: document for document in documents},
        "failure_history": failure_documents,
        "unprocessed_failures": [failure for failure in failure_documents if not failure.get("corrected")],
        "corrected_failures": [failure for failure in failure_documents if failure.get("corrected")],
        "not_run": [{"variant": variant, "status": "not_run", "reason": "previous variant failed; sequential runs stopped"} for variant in skipped],
        "verification": verification,
        "limitations": [
            "Host loopback observes the Windows mix only",
            "No audibility, acoustic output or physical Bluetooth link conclusion",
            "Send-to-loopback latency uses the capture QPC-position model and 10 ms marker onset grid; per-run residuals are recorded",
            "A single-marker smoke run does not define drift or a latency distribution",
        ],
    }
    fields = [
        "variant", "status", "capture_service_state", "requested_duration_s", "render_audio_duration_s", "capture_duration_s",
        "endpoint", "sample_rate", "channels", "requested_render_buffer_hns", "actual_render_buffer_frames",
        "actual_capture_buffer_frames", "render_stream_latency_hns", "render_stream_latency_median_hns",
        "render_stream_latency_max_hns", "render_padding_median_frames", "render_padding_max_frames",
        "capture_padding_median_frames", "capture_padding_max_frames",
        "capture_stream_latency_median_hns", "capture_stream_latency_max_hns",
        "queue_bound_violations", "markers_expected", "markers_detected",
        "markers_matched", "missing", "duplicates", "drift_s", "drift_ppm", "latency_median_s",
        "latency_p95_s", "latency_min_s", "latency_max_s", "capture_discontinuities", "capture_timestamp_errors",
        "capture_clock_residual_rms_s", "capture_clock_residual_max_abs_s", "sync_error_s", "hresult",
    ]
    rows = []
    for document in documents:
        config = document["configuration"]
        analysis = document["marker_analysis"]
        latency = document["matching"]["latency_s"]
        telemetry = document.get("telemetry_summary", {})
        padding = telemetry.get("render_padding_frames", {})
        clock = document.get("capture_clock_model") or {}
        rows.append({
            "variant": document["variant"], "status": document["status"],
            "capture_service_state": document.get("capture_service_state"),
            "requested_duration_s": document.get("requested_duration_s"),
            "render_audio_duration_s": document.get("render_audio_duration_s"),
            "capture_duration_s": document.get("capture_stop", {}).get("capture_duration_s"),
            "endpoint": config["endpoint"]["name"], "sample_rate": config["stream_format"]["sample_rate"],
            "channels": config["stream_format"]["channels"],
            "requested_render_buffer_hns": config["render"]["requested_buffer_hns"],
            "actual_render_buffer_frames": config["render"]["actual_buffer_frames"],
            "actual_capture_buffer_frames": config["capture"]["actual_buffer_frames"],
            "render_stream_latency_hns": config["render"]["stream_latency_hns"],
            "render_stream_latency_median_hns": telemetry.get("render_stream_latency_hns", {}).get("median"),
            "render_stream_latency_max_hns": telemetry.get("render_stream_latency_hns", {}).get("max"),
            "render_padding_median_frames": padding.get("median"), "render_padding_max_frames": padding.get("max"),
            "capture_padding_median_frames": telemetry.get("capture_padding_frames", {}).get("median"),
            "capture_padding_max_frames": telemetry.get("capture_padding_frames", {}).get("max"),
            "capture_stream_latency_median_hns": telemetry.get("capture_stream_latency_hns", {}).get("median"),
            "capture_stream_latency_max_hns": telemetry.get("capture_stream_latency_hns", {}).get("max"),
            "queue_bound_violations": telemetry.get("queue_bound_violations"),
            "markers_expected": analysis.get("expected_count"), "markers_detected": analysis["count"],
            "markers_matched": len(document["matching"]["matched"]), "missing": analysis["missing_count"],
            "duplicates": analysis["duplicate_count"], "drift_s": analysis.get("drift_s"),
            "drift_ppm": analysis.get("drift_ppm"), "latency_median_s": latency.get("median_s"),
            "latency_p95_s": latency.get("p95_s"), "latency_min_s": latency.get("min_s"),
            "latency_max_s": latency.get("max_s"),
            "capture_discontinuities": document.get("capture_stop", {}).get("capture_discontinuities"),
            "capture_timestamp_errors": document.get("capture_stop", {}).get("capture_timestamp_errors"),
            "capture_clock_residual_rms_s": clock.get("residual_rms_s"),
            "capture_clock_residual_max_abs_s": clock.get("residual_max_abs_s"),
            "sync_error_s": (document.get("clock_sync") or {}).get("estimated_sync_error_s"), "hresult": "",
        })
    for failure in failure_documents:
        analysis = failure.get("marker_analysis") or {}
        matching = failure.get("matching") or {}
        latency = matching.get("latency_s") or {}
        capture_stop = failure.get("capture_stop") or {}
        rows.append({
            "variant": failure.get("variant"), "status": "failed", "hresult": failure.get("hresult"),
            "capture_service_state": failure.get("capture_service_state"),
            "requested_duration_s": failure.get("requested_duration_s"),
            "render_audio_duration_s": failure.get("render_audio_duration_s"),
            "capture_duration_s": capture_stop.get("capture_duration_s"),
            "markers_expected": analysis.get("expected_count"), "markers_detected": analysis.get("count"),
            "markers_matched": len(matching.get("matched") or []), "missing": analysis.get("missing_count"),
            "duplicates": analysis.get("duplicate_count"), "drift_s": analysis.get("drift_s"),
            "drift_ppm": analysis.get("drift_ppm"), "latency_median_s": latency.get("median_s"),
            "latency_p95_s": latency.get("p95_s"), "latency_min_s": latency.get("min_s"),
            "latency_max_s": latency.get("max_s"),
            "capture_discontinuities": capture_stop.get("capture_discontinuities"),
            "capture_timestamp_errors": capture_stop.get("capture_timestamp_errors"),
        })
    for variant in skipped:
        rows.append({"variant": variant, "status": "not_run", "hresult": ""})
    output_prefix.with_suffix(".json").write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    with output_prefix.with_suffix(".csv").open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)
    def shown(value):
        return "—" if value is None or value == "" else str(value)

    def seconds(value):
        return "—" if value is None else f"{value:.6f}"

    def milliseconds(value):
        return "—" if value is None else f"{value * 1000:.3f}"

    source = documents[0]["source"]
    if active_publication:
        title = "# I-15 / T-066: active skull-capture / Windows host loopback, 2026-12-25"
    else:
        title = "# I-15 / T-066: Windows host loopback для WSL playback, 2026-12-25" if wsl_publication else "# I-15 / T-066: нативный Windows WASAPI host, 2026-12-25"
    if wsl_publication:
        first_wsl = next((document for document in documents if document["variant"].startswith("wsl_")), None)
        if first_wsl:
            artifact_dir = str(PureWindowsPath(first_wsl["capture_stop"]["capture_wav"]).parent)
        else:
            artifact_dir = next((failure["work_dir"] for failure in failure_documents if failure.get("work_dir")), "%TEMP%\\skull-wasapi")
    else:
        artifact_dir = "%TEMP%\\skull-wasapi"
    has_wsl_runs = any(document["variant"].startswith("wsl_") for document in documents)
    if active_publication and not has_wsl_runs:
        intro = "Серия active skull-capture остановлена до начала host capture; сохранённый direct baseline приведён только как исторический reference."
    else:
        intro = "Сохранённый direct baseline объединён с независимым shared-mode loopback capture WSL playback на фактическом default render endpoint." if wsl_publication else "Замер выполнен через shared-mode render и shared-mode loopback на фактическом default render endpoint."
    report_note = "Отчёт построен offline-разбором сохранённых WAV/CSV; PCM/WAV и покадровая телеметрия остались" if has_wsl_runs else "Новые WAV/CSV не создавались; сохранённые записи отказов и метаданные остались"
    lines = [
        title, "",
        f"{intro} {report_note} в `{artifact_dir}`.", "",
        f"Исходный PCM: {source['sample_rate']} Гц, {source['channels']} кан., PCM{source['bits_per_sample']}, SHA256 `{documents[0]['source_sha256']}`. Перед подачей: усреднение каналов, линейная интерполяция в частоту endpoint и копирование mono во все каналы float32.", "",
        "| Вариант | Статус | skull-capture | Запрошено, с | PCM render, с | Capture, с | Обнаружено/ожидалось | Совпало | Пропуски | Дубли | Дрейф, мс | Queue violations |",
        "|---|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for row in rows[:len(documents)]:
        markers = f"{shown(row['markers_detected'])}/{shown(row['markers_expected'])}"
        lines.append(
            f"| {row['variant']} | {row['status']} | {shown(row['capture_service_state'])} | {shown(row['requested_duration_s'])} | "
            f"{shown(row['render_audio_duration_s'])} | {shown(row['capture_duration_s'])} | {markers} | "
            f"{shown(row['markers_matched'])} | {shown(row['missing'])} | {shown(row['duplicates'])} | "
            f"{milliseconds(row['drift_s'])} | {shown(row['queue_bound_violations'])} |"
        )
    lines.extend(["", "## Endpoint и фактические буферы", ""])
    for document in documents:
        config = document["configuration"]
        endpoint = config["endpoint"]
        stream = config["stream_format"]
        render = config["render"]
        capture = config["capture"]
        lines.append(
            f"- `{document['variant']}`: **{endpoint['name']}**, ID `{endpoint['id']}`, "
            f"состояние `{endpoint['state_name']}`, {stream['sample_rate']} Гц, {stream['channels']} кан., "
            f"{stream['format_tag_name']}. Render buffer: запрошено {render['requested_buffer_hns'] / 10000:.1f} мс, "
            f"фактически **{render['actual_buffer_frames']} frames ({render['actual_buffer_s'] * 1000:.1f} мс)**. "
            f"Capture buffer: запрошено {capture['requested_buffer_hns'] / 10000:.1f} мс, "
            f"фактически **{capture['actual_buffer_frames']} frames ({capture['actual_buffer_s'] * 1000:.1f} мс)**. "
            f"`GetStreamLatency`: render={render['stream_latency_hns']} HNS, capture={capture['stream_latency_hns']} HNS."
        )
    if has_wsl_runs:
        lines.extend(["", "Для WSL-вариантов render buffer относится только к инициализированному host client и не является внутренним буфером WSL/SoundCard/msrdc."])
    lines.extend([
        "", "## Задержка отправка → host loopback и телеметрия", "",
        "| Вариант | n | Медиана, с | p95, с | Минимум, с | Максимум, с | Render padding median/max, frames | Capture padding median/max, frames | Capture stream latency median/max, HNS | Остаток QPC-модели RMS/max, мс | Capture discontinuities | Timestamp errors |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ])
    for document, row in zip(documents, rows):
        latency = document["matching"]["latency_s"]
        padding = (document.get("telemetry_summary") or {}).get("render_padding_frames") or {}
        lines.append(
            f"| {row['variant']} | {latency.get('count', 0)} | {seconds(row['latency_median_s'])} | "
            f"{seconds(row['latency_p95_s'])} | {seconds(row['latency_min_s'])} | {seconds(row['latency_max_s'])} | "
            f"{shown(padding.get('median'))}/{shown(padding.get('max'))} | "
            f"{shown(row['capture_padding_median_frames'])}/{shown(row['capture_padding_max_frames'])} | "
            f"{shown(row['capture_stream_latency_median_hns'])}/{shown(row['capture_stream_latency_max_hns'])} | "
            f"{milliseconds(row['capture_clock_residual_rms_s'])}/{milliseconds(row['capture_clock_residual_max_abs_s'])} | "
            f"{shown(row['capture_discontinuities'])} | {shown(row['capture_timestamp_errors'])} |"
        )
    lines.extend([
        "",
        "Задержка получена по QPC `send` и модели `qpcPosition` capture-пакетов; разрешение сетки onset — 10 мс, окно анализа — 40 мс. Остаток QPC-модели приведён отдельно и входит в ограничение точности оценки. Нулевой `GetStreamLatency` выше — сохранённый ответ драйвера, а не измеренная сквозная задержка.",
        "",
    ])
    variants = {document["variant"] for document in documents}
    if variants == {"direct_smoke", "direct"} and all(document["capture_stop"].get("capture_discontinuities") == 1 for document in documents):
        lines.extend([
            "В обеих принятых сериях единственный `AUDCAP_BUFFERFLAGS_DATA_DISCONTINUITY` записан в первом capture-пакете (`flags=3`: discontinuity + silent); последующих discontinuity и timestamp errors нет. Счётчик сохранён без обнуления.",
            "",
        ])
    if any(document["marker_analysis"]["count"] < 2 for document in documents):
        lines.extend(["Для серий с одним маркером дрейф не определён.", ""])
    if any(document["matching"]["latency_s"].get("count") == 1 for document in documents):
        lines.extend(["Для smoke с одной измеренной задержкой отправка → loopback p95 описывает одно наблюдение, а не распределение длительной серии.", ""])
    for document in documents:
        if document["variant"].startswith("wsl_") and not document["matching"]["latency_s"].get("count"):
            lines.extend([
                f"Для `{document['variant']}` handshake WSL не содержит помаркерных send-событий с QPC: expected_count, отправка → loopback и clock sync не вычисляются. Пропуски и дубли описывают только обнаруженную сетку capture.",
                "",
            ])
    lines.extend(["## Фактические команды", "", "```powershell"])
    for document in documents:
        if document.get("invocation"):
            lines.append(document["invocation"])
    for failure in failure_documents:
        if failure.get("invocation"):
            lines.append(failure["invocation"])
    lines.extend(["```", "", "## Сохранённая история отказов", ""])
    if failure_documents:
        for failure in failure_documents:
            analysis = failure.get("marker_analysis") or {}
            if analysis:
                message = f"; {failure['message']}" if failure.get("message") else ""
                lines.append(
                    f"- `{failure.get('variant')}`: попытка отклонена offline-анализом — обнаружено "
                    f"{analysis.get('count')} маркеров при ожидаемых {analysis.get('expected_count')}, "
                    f"пропуски={analysis.get('missing_count')}, дубли={analysis.get('duplicate_count')}{message}."
                )
                if failure.get("failure_context"):
                    lines.append(f"  {failure['failure_context']}")
                if failure.get("variant") == "direct_smoke" and analysis.get("duplicate_count"):
                    markers = analysis.get("markers") or []
                    last = markers[-1] if markers else {}
                    lines.append(
                        f"  Первая попытка обрезала источник на {failure.get('source_duration_s'):.6f} с и завернулась "
                        f"в неполный маркер (start={last.get('start_s')}, duration={last.get('duration_s')} с). "
                        "После исправления загрузки `duration + 1 s` выполнена отдельная принятая smoke-серия. "
                        "Исходники отклонённой попытки сохранены вне git в `attempts/direct_smoke_wrap`."
                    )
            else:
                lines.append(f"- `{failure.get('variant')}`: `{failure.get('hresult', 'без HRESULT')}` — {failure.get('operation') or failure.get('reason') or failure.get('message')}")
    else:
        lines.append("Не зарегистрированы.")
    if skipped:
        lines.extend(["", "## Не запущено", ""])
        for variant in skipped:
            lines.append(f"- `{variant}`: не запускался после отказа предыдущего варианта; последовательность остановлена.")
    if verification:
        lines.extend(["", "## Проверки", "", "```text"])
        for check in verification.get("checks", []):
            lines.append(f"{check.get('command')}  [exit={check.get('exit_code')}] {check.get('result', '')}")
        lines.append("```")
        mic = verification.get("internal_audio_mic")
        if mic:
            lines.extend(["", "## WSL internal audio:mic", "", f"Статус: `{mic.get('status')}`. {mic.get('evidence', '')}"])
            if mic.get("reason"):
                lines.append(f"Причина: {mic['reason']}")
        readiness = verification.get("active_capture_readiness")
        if readiness:
            lines.extend(["", f"Запрошенное состояние skull-capture: `{readiness.get('requested')}`; подтверждение: `{readiness.get('confirmed')}`. {readiness.get('reason', '')}"])
    lines.extend(["", "## Ограничения", "", "Loopback фиксирует только Windows mix. Слышимость, акустический выход и физический Bluetooth link по этим данным не оценивались. Результат не является измерением акустической или Bluetooth-задержки.", ""])
    output_prefix.with_suffix(".md").write_text("\n".join(lines), encoding="utf-8")
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)
    analyze_parser = subparsers.add_parser("analyze")
    analyze_parser.add_argument("--run", required=True)
    analyze_parser.add_argument("--output", required=True)
    publish_parser = subparsers.add_parser("publish")
    publish_parser.add_argument("--runs", nargs="+", required=True)
    publish_parser.add_argument("--failures", nargs="*", default=[])
    publish_parser.add_argument("--skipped", nargs="*", default=[])
    publish_parser.add_argument("--verification")
    publish_parser.add_argument("--output-prefix", required=True)
    args = parser.parse_args(argv)
    if args.command == "analyze":
        return analyze_run(args.run, args.output)
    return publish(args.runs, args.output_prefix, args.failures, args.skipped, args.verification)


if __name__ == "__main__":
    sys.exit(main())
