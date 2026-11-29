#!/usr/bin/env python3
"""T-066: paired SoundCard long runs with an independent acoustic recording.

Raw WAV and phone recordings stay outside git. SoundCard variants differ only in the
player blocksize; the same PCM bytes are fed in 200 ms chunks. Hearing notes are saved
separately from automatic acoustic candidates.
"""
import argparse
import csv
import hashlib
import json
import subprocess
import time
import wave
from pathlib import Path

import numpy as np
import soundcard as sc
from piper import PiperVoice

import soundcard_latency as base
import startup_audio as prior

ROOT = Path(__file__).resolve().parents[2]
RATE = 22050
OUT_DIR = Path("/tmp/skull-t066-paired")
DEFAULT_OUTPUT = ROOT / "research/bench/results/i15_paired_2026-11-29.json"
BLOCKSIZES = {"none": None, "small": RATE // 20}
FEED_CHUNK = RATE // 5
MARKER_HZ = (2500, 3000)
MARKER_S = 0.2
SOURCE_JSON = ROOT / "research/bench/results/i15_dialog_2026-11-29.json"
FX = ["pitch", "-300", "reverb", "30", "50", "100"]
CSV_FIELDS = (
    "variant", "elapsed_s", "player_latency_s", "rdp_latency_us", "rdp_configured_latency_us",
    "sink_input_buffer_us", "sink_input_sink_us", "pactl_sinks_s", "pactl_sink_inputs_s",
    "q_overrun_count", "q_underrun_count", "chunks", "capture_state", "error",
)


def new_data():
    return {
        "task": "T-066",
        "created": base.stamp(),
        "environment": {},
        "initial": {},
        "pcm": {},
        "calibration": {},
        "runs": {},
        "acoustic": {},
        "notes": [],
    }


def load_data(path):
    if not path.exists():
        raise SystemExit(f"run snapshot first: {path}")
    return json.loads(path.read_text(encoding="utf-8"))


def save(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    rows = []
    for variant, run in data["runs"].items():
        for sample in run.get("samples", []):
            rows.append({
                "variant": variant,
                "elapsed_s": sample.get("elapsed_s"),
                "player_latency_s": sample.get("player_latency_s"),
                "rdp_latency_us": sample.get("rdp_latency_us"),
                "rdp_configured_latency_us": sample.get("rdp_configured_latency_us"),
                "sink_input_buffer_us": sample.get("sink_input_buffer_us"),
                "sink_input_sink_us": sample.get("sink_input_sink_us"),
                "pactl_sinks_s": sample.get("pactl_sinks_s"),
                "pactl_sink_inputs_s": sample.get("pactl_sink_inputs_s"),
                "q_overrun_count": sample.get("q_overrun_count"),
                "q_underrun_count": sample.get("q_underrun_count"),
                "chunks": sample.get("chunks"),
                "capture_state": sample.get("capture_state"),
                "error": sample.get("error"),
            })
    with path.with_suffix(".csv").open("w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=CSV_FIELDS)
        writer.writeheader()
        writer.writerows(rows)


def snapshot(args):
    if args.output.exists():
        raise SystemExit(f"refusing to overwrite existing results: {args.output}")
    data = new_data()
    data["environment"] = prior.environment()
    data["initial"] = {
        "timestamp": base.stamp(),
        "capture_state": base.capture_state(),
        "mode": base.mode_status(),
        "mute": base.pactl("get-sink-mute", "@DEFAULT_SINK@"),
        "volume": base.pactl("get-sink-volume", "@DEFAULT_SINK@"),
        "pactl_info": base.pactl("info"),
        "sinks": base.pactl("list", "sinks"),
        "sink_inputs": base.pactl("list", "sink-inputs"),
        "mic_realtime_x": base.mic_realtime(),
        "pulse_log_tail": base.LOG.read_text(encoding="utf-8", errors="replace").splitlines()[-200:],
    }
    save(args.output, data)
    print(json.dumps(data["initial"], ensure_ascii=False, indent=2))


def two_tone():
    t = np.arange(round(RATE * MARKER_S), dtype=np.float64) / RATE
    fade = np.minimum(np.minimum(t / 0.01, (MARKER_S - t) / 0.01), 1.0)
    signal = (np.sin(2 * np.pi * MARKER_HZ[0] * t) + np.sin(2 * np.pi * MARKER_HZ[1] * t)) * fade * 8000
    return signal.astype(np.int16)


def write_wav(path, pcm):
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(RATE)
        w.writeframes(pcm.tobytes())
    info = base.run_cmd(("sox", "--i", str(path)))
    if info["returncode"] != 0:
        raise RuntimeError(f"invalid WAV {path}: {info}")
    return {
        "path": str(path),
        "pcm_sha256": hashlib.sha256(pcm.tobytes()).hexdigest(),
        "samples": len(pcm),
        "duration_s": len(pcm) / RATE,
        "sox_info": info,
    }


def prepare(args):
    data = load_data(args.output)
    if data["pcm"]:
        raise SystemExit("PCM already prepared")
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    previous = json.loads(SOURCE_JSON.read_text(encoding="utf-8"))
    sentences = previous["replies"]["long"]["sentences"]
    voice = PiperVoice.load(str(ROOT / "models/tts/ru_RU-dmitri-medium.onnx"))
    speech = []
    synth_s = 0.0
    sox_s = 0.0
    for sentence in sentences:
        t0 = time.perf_counter()
        audio = np.concatenate([c.audio_int16_array for c in voice.synthesize(sentence)])
        synth_s += time.perf_counter() - t0
        t0 = time.perf_counter()
        out = subprocess.run([
            "sox", "-t", "raw", "-r", str(RATE), "-e", "signed", "-b", "16", "-c", "1", "-",
            "-t", "raw", "-r", str(RATE), "-e", "signed", "-b", "16", "-c", "1", "-", *FX,
        ], input=audio.tobytes(), capture_output=True, check=True).stdout
        sox_s += time.perf_counter() - t0
        speech.append(np.frombuffer(out, dtype=np.int16))
    unit = np.concatenate([two_tone(), *speech])
    calibration = np.concatenate([
        item for _ in range(4) for item in (two_tone(), np.zeros(RATE, dtype=np.int16))
    ])
    data["pcm"] = {
        "unit": write_wav(OUT_DIR / "unit.wav", unit),
        "calibration": write_wav(OUT_DIR / "calibration.wav", calibration),
        "source": {
            "path": str(SOURCE_JSON),
            "reply_kind": "long",
            "sentence_count": len(sentences),
            "restored_with_piper_sox": True,
            "brain_called": False,
        },
        "synth_s": round(synth_s, 6),
        "sox_s": round(sox_s, 6),
        "marker_hz": list(MARKER_HZ),
        "marker_s": MARKER_S,
        "feed_chunk_samples": FEED_CHUNK,
        "feed_chunk_s": FEED_CHUNK / RATE,
    }
    save(args.output, data)
    print(json.dumps(data["pcm"], ensure_ascii=False, indent=2))


def calibration_play(args):
    data = load_data(args.output)
    path = data["pcm"]["calibration"]["path"]
    record = {
        "command": ["paplay", path],
        "started_at": base.stamp(),
        "expected_markers": 4,
        "capture_state": base.capture_state(),
    }
    p = base.run_cmd(("paplay", path), timeout=15)
    record["result"] = p
    data["calibration"]["playback"] = record
    save(args.output, data)
    print(json.dumps(record, ensure_ascii=False, indent=2))


def current_metrics(player=None):
    sinks = base.pactl("list", "sinks")
    inputs = base.pactl("list", "sink-inputs")
    result = {
        "pactl_sinks_s": sinks["seconds"],
        "pactl_sink_inputs_s": inputs["seconds"],
        "pactl_timed_out": sinks["timed_out"] or inputs["timed_out"],
        "capture_state": base.capture_state(),
        "mic_realtime_x": base.mic_realtime(),
    }
    if player is not None:
        result["player_latency_s"] = player.latency
    result["rdp_latency_us"], result["rdp_configured_latency_us"] = base.sink_latencies(sinks["text"])
    parsed = base.sink_input_summaries(inputs["text"])
    own = [x for x in parsed if x["application"] in ("paired_audio.py", "paplay")]
    selected = own[0] if own else (parsed[0] if parsed else {})
    result["sink_input_buffer_us"] = selected.get("buffer_latency_us")
    result["sink_input_sink_us"] = selected.get("sink_latency_us")
    result["sink_inputs"] = parsed
    return result


def run(args):
    data = load_data(args.output)
    variant = args.variant
    if variant in data["runs"]:
        raise SystemExit(f"variant already recorded: {variant}")
    blocksize = None if variant.startswith("none") else RATE // 20
    audio, digest = load_unit(data)
    record = {
        "variant": variant,
        "blocksize": blocksize,
        "pcm_sha256": digest,
        "started_at": base.stamp(),
        "started_ts": time.time(),
        "requested_s": args.seconds,
        "feed_chunk_samples": FEED_CHUNK,
        "chunks": 0,
        "samples": [],
        "degradation": None,
        "error": None,
    }
    data["runs"][variant] = record
    save(args.output, data)
    total_offset = base.log_offset()
    offset = total_offset
    pos = 0
    next_probe = 0.0
    try:
        with sc.default_speaker().player(samplerate=RATE, channels=1, blocksize=blocksize) as player:
            while time.time() - record["started_ts"] < args.seconds:
                player.play(audio[pos:pos + FEED_CHUNK])
                record["chunks"] += 1
                pos = (pos + FEED_CHUNK) % len(audio)
                elapsed = time.time() - record["started_ts"]
                if elapsed < next_probe:
                    continue
                next_probe = elapsed + 5.0
                sample = {
                    "elapsed_s": round(elapsed, 3),
                    "timestamp": base.stamp(),
                    "chunks": record["chunks"],
                    **current_metrics(player),
                }
                q = base.q_events(offset)
                offset = base.log_offset()
                sample["q_overrun_count"] = q["overrun_count"]
                sample["q_underrun_count"] = q["underrun_count"]
                record["samples"].append(sample)
                save(args.output, data)
                if sample["pactl_timed_out"] or q["overrun_count"] or q["underrun_count"]:
                    record["degradation"] = sample
                    print(f"DEGRADATION {variant} at {elapsed:.1f} s; stop PCM", flush=True)
                    break
                if round(elapsed) % 30 < 5:
                    print(f"RUN {variant}: {elapsed:.0f}/{args.seconds} s", flush=True)
    except Exception as e:
        record["error"] = f"{type(e).__name__}: {e}"
        record["degradation"] = record["degradation"] or {"error": record["error"]}
    record["finished_at"] = base.stamp()
    record["wall_s"] = time.time() - record["started_ts"]
    record["q_total"] = base.q_events(total_offset)
    save(args.output, data)
    print(json.dumps({k: v for k, v in record.items() if k not in ("samples",)}, ensure_ascii=False, indent=2))


def load_unit(data):
    path = data["pcm"]["unit"]["path"]
    with wave.open(path, "rb") as w:
        if (w.getframerate(), w.getnchannels(), w.getsampwidth()) != (RATE, 1, 2):
            raise RuntimeError("unexpected unit WAV")
        pcm = np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16)
    if hashlib.sha256(pcm.tobytes()).hexdigest() != data["pcm"]["unit"]["pcm_sha256"]:
        raise RuntimeError("unit PCM hash mismatch")
    return pcm.astype(np.float32) / 32768.0, data["pcm"]["unit"]["pcm_sha256"]


def control(args):
    data = load_data(args.output)
    if "paplay" in data["runs"]:
        raise SystemExit("paplay control already recorded")
    unit, digest = load_unit(data)
    count = int(np.ceil(args.seconds / data["pcm"]["unit"]["duration_s"])) + 1
    path = OUT_DIR / "control.wav"
    pcm = np.tile(unit, count)
    write_wav(path, pcm)
    record = {
        "variant": "paplay",
        "pcm_sha256": digest,
        "started_at": base.stamp(),
        "started_ts": time.time(),
        "requested_s": args.seconds,
        "chunks": 0,
        "samples": [],
        "degradation": None,
        "error": None,
        "command": ["paplay", str(path)],
    }
    data["runs"]["paplay"] = record
    save(args.output, data)
    total_offset = base.log_offset()
    p = None
    try:
        p = subprocess.Popen(record["command"], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        while time.time() - record["started_ts"] < args.seconds and p.poll() is None:
            time.sleep(5.0)
            elapsed = time.time() - record["started_ts"]
            sample = {"elapsed_s": round(elapsed, 3), "timestamp": base.stamp(), **current_metrics()}
            q = base.q_events(base.log_offset() - 100)
            sample["q_overrun_count"] = q["overrun_count"]
            sample["q_underrun_count"] = q["underrun_count"]
            record["samples"].append(sample)
            save(args.output, data)
            if sample["pactl_timed_out"] or q["overrun_count"] or q["underrun_count"]:
                record["degradation"] = sample
                p.terminate()
                break
        out, err = p.communicate(timeout=15)
        record["returncode"] = p.returncode
        record["stdout"] = out.decode(errors="replace")
        record["stderr"] = err.decode(errors="replace")
    except Exception as e:
        record["error"] = f"{type(e).__name__}: {e}"
        record["degradation"] = record["degradation"] or {"error": record["error"]}
        if p is not None and p.poll() is None:
            p.kill()
            p.wait()
    record["finished_at"] = base.stamp()
    record["wall_s"] = time.time() - record["started_ts"]
    record["q_total"] = base.q_events(total_offset)
    save(args.output, data)
    print(json.dumps({k: v for k, v in record.items() if k != "samples"}, ensure_ascii=False, indent=2))


def read_external(path):
    suffix = path.suffix.lower()
    if suffix == ".wav":
        with wave.open(str(path), "rb") as w:
            pcm = np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16)
            rate = w.getframerate()
    else:
        import av
        container = av.open(str(path))
        resampler = av.AudioResampler(format="s16", layout="mono", rate=RATE)
        chunks = []
        for frame in container.decode(container.streams.audio[0]):
            for converted in resampler.resample(frame):
                chunks.append(np.asarray(converted.to_ndarray()).reshape(-1))
        for converted in resampler.resample(None):
            chunks.append(np.asarray(converted.to_ndarray()).reshape(-1))
        pcm = np.concatenate(chunks).astype(np.int16)
        rate = RATE
    if rate != RATE:
        raise RuntimeError(f"external WAV rate {rate}, need {RATE}; convert outside git first")
    return pcm.astype(np.float32) / 32768.0


def marker_candidates(audio):
    frame = round(RATE * 0.02)
    hop = round(RATE * 0.01)
    window = np.hanning(frame)
    frequencies = np.fft.rfftfreq(frame, 1 / RATE)
    bins = [int(np.argmin(np.abs(frequencies - hz))) for hz in MARKER_HZ]
    amplitudes = []
    ratios = []
    for start in range(0, max(0, len(audio) - frame), hop):
        spectrum = np.fft.rfft(audio[start:start + frame] * window)
        power = np.abs(spectrum) ** 2
        target = [power[i] for i in bins]
        amplitudes.append(float(np.sqrt(sum(target))))
        ratios.append(float(min(target) / (power.sum() + 1e-9)))
    amp = np.asarray(amplitudes)
    ratio = np.asarray(ratios)
    if not len(amp):
        return [], {"frames": 0}
    median = float(np.median(amp))
    mad = float(np.median(np.abs(amp - median)))
    threshold = median + 12 * mad
    mask = (amp > threshold) & (ratio > 0.01)
    groups = []
    start = None
    last = None
    for i, hit in enumerate(mask):
        if hit:
            if start is None or (last is not None and i - last > 2):
                if start is not None:
                    groups.append((start, last))
                start = i
            last = i
        elif start is not None and i - last > 2:
            groups.append((start, last))
            start = None
            last = None
    if start is not None:
        groups.append((start, last))
    markers = []
    for first, last in groups:
        if last - first + 1 < 5:
            continue
        markers.append({
            "start_s": round(first * hop / RATE, 4),
            "end_s": round((last * hop + frame) / RATE, 4),
            "duration_s": round((last * hop + frame - first * hop) / RATE, 4),
            "max_ratio": round(float(ratio[first:last + 1].max()), 6),
        })
    return markers, {
        "frames": len(amp),
        "amplitude_median": median,
        "amplitude_mad": mad,
        "threshold": threshold,
        "candidate_frames": int(mask.sum()),
    }


def acoustic_analysis(audio, expected_period):
    markers, detection = marker_candidates(audio)
    intervals = [round(markers[i + 1]["start_s"] - m["start_s"], 4) for i, m in enumerate(markers[:-1])]
    offsets = [round(m["start_s"] - markers[0]["start_s"] - i * expected_period, 4) for i, m in enumerate(markers)] if markers else []
    missing = sum(max(0, round(x / expected_period) - 1) for x in intervals if x > expected_period * 1.5)
    duplicates = [i for i, x in enumerate(intervals) if x < expected_period * 0.5]
    candidates = []
    if intervals:
        normal_i = min(range(len(intervals)), key=lambda i: abs(intervals[i] - expected_period))
        defect_i = max(range(len(intervals)), key=lambda i: abs(intervals[i] - expected_period))
        for kind, i in (("normal", normal_i), ("max_interval_deviation", defect_i)):
            start = max(0.0, markers[i]["start_s"] - 5.0)
            candidates.append({
                "kind": kind,
                "start_s": round(start, 3),
                "end_s": round(min(len(audio) / RATE, start + 30.0), 3),
                "marker_index": i,
                "interval_s": intervals[i],
                "interval_deviation_s": round(intervals[i] - expected_period, 4),
            })
    elif markers:
        candidates.append({"kind": "single_marker", "start_s": max(0.0, markers[0]["start_s"] - 5.0), "end_s": min(len(audio) / RATE, markers[0]["start_s"] + 25.0)})
    return {
        "markers": markers,
        "detection": detection,
        "count": len(markers),
        "intervals_s": intervals,
        "grid_offsets_s": offsets,
        "drift_s": round(offsets[-1] - offsets[0], 4) if offsets else None,
        "missing_count": missing,
        "duplicate_interval_indices": duplicates,
        "candidates": candidates,
    }


def analyze(args):
    data = load_data(args.output)
    source = Path(args.record)
    original_sha = hashlib.sha256(source.read_bytes()).hexdigest()
    audio = read_external(source)
    result = {
        "label": args.label,
        "source_name": source.name,
        "source_sha256": original_sha,
        "source_duration_s": len(audio) / RATE,
        "source_rate": RATE,
        **acoustic_analysis(audio, 1.2 if args.label == "calibration" else data["pcm"]["unit"]["duration_s"]),
    }
    data["acoustic"][args.label] = result
    save(args.output, data)
    print(json.dumps(result, ensure_ascii=False, indent=2))


def mark_degraded(args):
    data = load_data(args.output)
    record = data["runs"][args.variant]
    record["degradation"] = {
        "last_sample_s": args.last_sample,
        "stop_s": args.stop,
        "reason": args.reason,
        "source": "owner",
    }
    record["wall_s"] = args.stop
    record["stopped_early"] = True
    record["q_total"] = {
        "overrun_count": sum(x.get("q_overrun_count", 0) for x in record.get("samples", [])),
        "underrun_count": sum(x.get("q_underrun_count", 0) for x in record.get("samples", [])),
        "lines": [],
    }
    save(args.output, data)


def note(args):
    data = load_data(args.output)
    data["notes"].append({"timestamp": base.stamp(), "phase": args.phase, "kind": args.kind, "text": args.text})
    save(args.output, data)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("snapshot")
    sub.add_parser("prepare")
    sub.add_parser("calibrate-play")
    run_cmd = sub.add_parser("run")
    run_cmd.add_argument("--variant", required=True)
    run_cmd.add_argument("--seconds", type=int, default=600)
    ctl = sub.add_parser("control")
    ctl.add_argument("--seconds", type=int, default=600)
    an = sub.add_parser("analyze")
    an.add_argument("--record", required=True)
    an.add_argument("--label", required=True)
    md = sub.add_parser("mark-degraded")
    md.add_argument("--variant", required=True)
    md.add_argument("--last-sample", type=float, required=True)
    md.add_argument("--stop", type=float, required=True)
    md.add_argument("--reason", required=True)
    nt = sub.add_parser("note")
    nt.add_argument("--phase", required=True)
    nt.add_argument("--kind", default="owner_hearing")
    nt.add_argument("--text", required=True)
    args = parser.parse_args()
    {
        "snapshot": snapshot,
        "prepare": prepare,
        "calibrate-play": calibration_play,
        "run": run,
        "control": control,
        "analyze": analyze,
        "mark-degraded": mark_degraded,
        "note": note,
    }[args.command](args)


if __name__ == "__main__":
    main()
