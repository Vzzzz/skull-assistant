#!/usr/bin/env python3
"""T-066 WSL-only PCM preparation, SoundCard playback and Windows-agent handshake.

The shared directory is passed explicitly or comes from SKULL_WASAPI_DIR. This module never invokes
PowerShell/WASAPI and never records a microphone. Raw WAV/PCM stays outside git; JSON writes are atomic.
"""
import argparse
import csv
import hashlib
import json
import os
import subprocess
import sys
import threading
import time
import uuid
import wave
from datetime import datetime, timezone
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[2]
RESULT = ROOT / "research/bench/results/i15_wasapi_wsl_2026-12-25.json"
SOURCE_JSON = ROOT / "research/bench/results/i15_dialog_2026-11-29.json"
RATE = 22050
FEED_CHUNK = RATE // 5
MARKER_HZ = (2500, 3000)
MARKER_S = 0.2
VARIANTS = (("wsl_smoke", 10, None), ("wsl_none", 600, None), ("wsl_50ms", 600, RATE // 20))
PREVIOUS_LONG_SHA256 = "082d9e38ab1883e99a82834c5be0d42d9b07f23146f5662bed8e724c4fd147d4"
CSV_FIELDS = (
    "variant", "chunk", "elapsed_s", "before_monotonic", "after_monotonic", "before_utc", "after_utc",
    "player_latency_s", "samples", "error",
)


def utc_now():
    return datetime.now(timezone.utc).isoformat()


def timestamp_pair(clock=time.monotonic):
    return {"utc": utc_now(), "monotonic": clock()}


def atomic_json(path, data, replace=True):
    path = Path(path)
    if path.exists() and not replace:
        raise FileExistsError(f"refusing to overwrite existing JSON artifact: {path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp")
    try:
        with tmp.open("w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2, default=str)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        if replace:
            os.replace(tmp, path)
        else:
            try:
                os.link(tmp, path)
            except FileExistsError:
                raise FileExistsError(f"refusing to overwrite existing JSON artifact: {path}") from None
    finally:
        if tmp.exists():
            tmp.unlink()


def read_wav(path, expected_sha256=None):
    with wave.open(str(path), "rb") as wav:
        meta = {"rate": wav.getframerate(), "channels": wav.getnchannels(), "sample_width": wav.getsampwidth()}
        raw = wav.readframes(wav.getnframes())
    if meta != {"rate": RATE, "channels": 1, "sample_width": 2}:
        raise ValueError(f"unexpected WAV format: {meta}")
    pcm = np.frombuffer(raw, dtype=np.int16)
    digest = hashlib.sha256(raw).hexdigest()
    if expected_sha256 is not None and digest != expected_sha256:
        raise ValueError(f"PCM SHA256 mismatch: {digest} != {expected_sha256}")
    return pcm, {"samples": len(pcm), "duration_s": len(pcm) / RATE, "pcm_sha256": digest, **meta}


def two_tone():
    t = np.arange(round(RATE * MARKER_S), dtype=np.float64) / RATE
    fade = np.minimum(np.minimum(t / 0.01, (MARKER_S - t) / 0.01), 1.0)
    signal = (np.sin(2 * np.pi * MARKER_HZ[0] * t) + np.sin(2 * np.pi * MARKER_HZ[1] * t)) * fade * 8000
    return signal.astype(np.int16)


def build_source(speech, repeat_count):
    marker = two_tone()
    return np.concatenate([item for _ in range(repeat_count) for item in (marker, speech)])


def marker_grid(repeat_count, unit_duration_s):
    return [{"index": index, "start_s": index * unit_duration_s, "end_s": index * unit_duration_s + MARKER_S}
            for index in range(repeat_count)]


def chunk_bounds(samples, rate=RATE):
    chunk = rate // 5
    return [(start, min(start + chunk, samples)) for start in range(0, samples, chunk)]


def wait_json(path, timeout_s, predicate=lambda data: True, clock=time.monotonic, sleep=time.sleep, failure_path=None,
              not_before=None):
    path = Path(path)
    deadline = clock() + timeout_s
    while clock() < deadline:
        if failure_path and Path(failure_path).exists():
            failure = json.loads(Path(failure_path).read_text(encoding="utf-8"))
            raise RuntimeError(f"shared failure: {failure}")
        try:
            if not_before is None or path.stat().st_mtime >= not_before:
                data = json.loads(path.read_text(encoding="utf-8"))
                if predicate(data):
                    return data
        except (FileNotFoundError, json.JSONDecodeError):
            pass
        sleep(min(0.1, max(0.0, deadline - clock())))
    raise TimeoutError(f"timed out after {timeout_s} s waiting for {path}")


def host_capture_ok(data):
    if data.get("status") == "done":
        analysis = data.get("marker_analysis") or {}
        return (analysis.get("count", 0) > 0 and analysis.get("missing_count") == 0
                and analysis.get("duplicate_count") == 0)
    return data.get("ok") is True or data.get("success") is True or data.get("status") == "ok"


def response_matches(data, variant, run_id, source_sha256, required_status=None):
    if data.get("variant") not in (None, variant):
        return False
    if data.get("run_id") is not None and data.get("run_id") != run_id:
        return False
    if data.get("source_sha256") is not None and data.get("source_sha256") != source_sha256:
        return False
    return required_status is None or data.get("status") == required_status


def guard_playback_artifacts(workdir, variant, run_id, not_before, stages=("start", "done")):
    for stage in stages:
        path = Path(workdir) / f"playback_{stage}_{variant}.json"
        try:
            modified = path.stat().st_mtime
        except FileNotFoundError:
            continue
        if modified < not_before:
            raise RuntimeError(
                f"stale playback artifact rejected: {path}; mtime {modified} precedes {not_before}")
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            data = {}
        if data.get("run_id") != run_id:
            raise RuntimeError(f"foreign playback artifact rejected: {path}; current run_id is {run_id}")
        raise FileExistsError(f"duplicate playback artifact rejected: {path}")


def pulse_metrics(player=None, log_offset=None):
    import soundcard_latency as base

    sinks = base.pactl("list", "sinks")
    inputs = base.pactl("list", "sink-inputs")
    parsed = base.sink_input_summaries(inputs["text"])
    own = [item for item in parsed if item["application"] == "wasapi_wsl_playback.py"]
    selected = own[0] if own else (parsed[0] if parsed else {})
    result = {
        "timestamp": utc_now(), "monotonic": time.monotonic(),
        "pactl_sinks_s": sinks["seconds"], "pactl_sink_inputs_s": inputs["seconds"],
        "pactl_timed_out": sinks["timed_out"] or inputs["timed_out"],
        "rdp_latency_us": None, "rdp_configured_latency_us": None,
        "sink_input_buffer_us": selected.get("buffer_latency_us"),
        "sink_input_sink_us": selected.get("sink_latency_us"),
    }
    result["rdp_latency_us"], result["rdp_configured_latency_us"] = base.sink_latencies(sinks["text"])
    if player is not None:
        result["player_latency_s"] = player.latency
    start_offset = base.log_offset() if log_offset is None else log_offset
    result["q"] = base.q_events(start_offset)
    result["log_offset"] = base.log_offset()
    return result


class MetricsMonitor:
    def __init__(self, workdir, variant, player, stop_event):
        self.path = Path(workdir) / f"metrics_{variant}.json"
        self.variant = variant
        self.player = player
        self.stop_event = stop_event
        self.samples = []
        self.log_offset = None
        self.thread = threading.Thread(target=self._run, daemon=True)

    def start(self):
        self.thread.start()

    def _run(self):
        while not self.stop_event.is_set():
            try:
                sample = pulse_metrics(self.player, self.log_offset)
                self.log_offset = sample["log_offset"]
                self.samples.append(sample)
                atomic_json(self.path, {"variant": self.variant, "samples": self.samples})
                if sample["pactl_timed_out"] or sample["q"]["overrun_count"] or sample["q"]["underrun_count"]:
                    self.stop_event.set()
                    break
            except Exception as exc:
                self.samples.append({"timestamp": utc_now(), "error": f"{type(exc).__name__}: {exc}"})
                self.stop_event.set()
                break
            self.stop_event.wait(5.0)

    def close(self):
        self.stop_event.set()
        self.thread.join(timeout=10)


def play_source(pcm, seconds, blocksize, player_factory=None, workdir=None, clock=time.monotonic, with_monitor=True,
                variant="unknown"):
    if pcm.dtype == np.int16:
        pcm = pcm.astype(np.float32) / 32768.0
    if player_factory is None:
        import soundcard as sc
        player_factory = lambda: sc.default_speaker().player(samplerate=RATE, channels=1, blocksize=blocksize)
    stop_event = threading.Event()
    record = {"variant": variant, "seconds": seconds, "blocksize": blocksize, "chunks": [], "metrics": [],
              "error": None, "completed": False}
    monitor = None
    started = clock()
    try:
        with player_factory() as player:
            if with_monitor and workdir is not None:
                monitor = MetricsMonitor(workdir, variant, player, stop_event)
                monitor.start()
            pos = 0
            while not stop_event.is_set() and clock() - started < seconds:
                if workdir is not None and (Path(workdir) / "failed.json").exists():
                    raise RuntimeError("shared failed.json appeared during playback")
                before = timestamp_pair(clock)
                player.play(pcm[pos:pos + FEED_CHUNK])
                after = timestamp_pair(clock)
                record["chunks"].append({
                    "index": len(record["chunks"]), "source_offset": pos, "samples": len(pcm[pos:pos + FEED_CHUNK]),
                    "before": before, "after": after, "player_latency_s": float(player.latency),
                    "elapsed_s": after["monotonic"] - started,
                })
                pos = (pos + FEED_CHUNK) % len(pcm)
            record["completed"] = not stop_event.is_set()
    except Exception as exc:
        record["error"] = f"{type(exc).__name__}: {exc}"
    finally:
        if monitor is not None:
            monitor.close()
            record["metrics"] = monitor.samples
    record["wall_s"] = clock() - started
    return record


def write_wav_atomic(path, pcm):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        with wave.open(str(tmp), "wb") as wav:
            wav.setnchannels(1)
            wav.setsampwidth(2)
            wav.setframerate(RATE)
            wav.writeframes(pcm.tobytes())
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            tmp.unlink()


def prepare_pcm_impl(args):
    from piper import PiperVoice
    import dialog_audio as dialog

    workdir = args.workdir
    ready_path = workdir / "source_ready.json"
    if ready_path.exists():
        raise SystemExit(f"source already prepared: {ready_path}")
    previous = json.loads(SOURCE_JSON.read_text(encoding="utf-8"))
    sentences = previous["replies"]["long"]["sentences"]
    voice = PiperVoice.load(str(dialog.VOICE))
    chunks = []
    synth_s = sox_s = 0.0
    for sentence in sentences:
        t0 = time.perf_counter()
        audio = np.concatenate([chunk.audio_int16_array for chunk in voice.synthesize(sentence)])
        synth_s += time.perf_counter() - t0
        t0 = time.perf_counter()
        out = subprocess.run([
            "sox", "-t", "raw", "-r", str(RATE), "-e", "signed", "-b", "16", "-c", "1", "-",
            "-t", "raw", "-r", str(RATE), "-e", "signed", "-b", "16", "-c", "1", "-", *dialog.FX,
        ], input=audio.tobytes(), capture_output=True, check=True, timeout=60).stdout
        sox_s += time.perf_counter() - t0
        chunks.append(np.frombuffer(out, dtype=np.int16))
    speech = np.concatenate(chunks)
    restored_previous = np.concatenate([dialog.marker("long"), speech])
    restored_sha = hashlib.sha256(restored_previous.tobytes()).hexdigest()
    unit = np.concatenate([two_tone(), speech])
    unit_s = len(unit) / RATE
    repeat_count = int(np.ceil(603.0 / unit_s))
    source = build_source(speech, repeat_count)
    source_path = workdir / "source.wav"
    write_wav_atomic(source_path, source)
    checked = read_wav(source_path)[1]
    data = {
        "status": "ready", "created_utc": utc_now(), "path": str(source_path), **checked,
        "repeat_count": repeat_count, "unit_duration_s": unit_s, "speech_duration_s": len(speech) / RATE,
        "marker_hz": list(MARKER_HZ), "marker_s": MARKER_S, "markers": marker_grid(repeat_count, unit_s),
        "feed_chunk_samples": FEED_CHUNK, "feed_chunk_s": FEED_CHUNK / RATE,
        "source_text": str(SOURCE_JSON), "sentence_count": len(sentences), "brain_called": False,
        "synth_s": synth_s, "sox_s": sox_s,
        "previous_pcm_sha256": PREVIOUS_LONG_SHA256,
        "restored_previous_layout_sha256": restored_sha,
        "matches_previous_pcm": restored_sha == PREVIOUS_LONG_SHA256,
        "source_differs_by_design": True,
    }
    atomic_json(ready_path, data, replace=False)
    print(json.dumps(data, ensure_ascii=False, indent=2))


def prepare_pcm(args):
    try:
        prepare_pcm_impl(args)
    except Exception as exc:
        if (args.workdir / "services_ready.json").exists():
            restore_services(args.workdir)
        if not (args.workdir / "failed.json").exists():
            atomic_json(args.workdir / "failed.json",
                        {"source": "wsl", "phase": "prepare-pcm", "timestamp": timestamp_pair(),
                         "error": f"{type(exc).__name__}: {exc}"}, replace=False)
        raise


def unit_state(unit):
    proc = subprocess.run(("systemctl", "--user", "show", unit, "-p", "ActiveState", "-p", "SubState"),
                          capture_output=True, text=True, timeout=10)
    if proc.returncode:
        raise RuntimeError(f"systemctl show {unit}: {proc.stderr.strip()}")
    return dict(line.split("=", 1) for line in proc.stdout.splitlines() if "=" in line)


def mode_mute():
    import soundcard_latency as base
    return {
        "mode": base.mode_status(),
        "mute": base.pactl("get-sink-mute", "@DEFAULT_SINK@"),
        "pulse": base.pactl("info"),
    }


def prepare_services(args):
    units = ("skull-capture", "skull-tts")
    initial = None
    data = {"created_utc": utc_now(), "initial": {}, "initial_environment": {}, "units_changed": []}
    try:
        initial = {unit: unit_state(unit) for unit in units}
        data["initial"] = initial
        data["initial_environment"] = mode_mute()
        active = [unit for unit in units if initial[unit]["ActiveState"] == "active"]
        if active:
            subprocess.run(("systemctl", "--user", "stop", *active), check=True, timeout=35)
            data["units_changed"].append({"operation": "stop", "units": active, "returncode": 0})
        data["current"] = {unit: unit_state(unit) for unit in units}
        if any(state["ActiveState"] != "inactive" for state in data["current"].values()):
            raise RuntimeError("capture/tts are not both inactive")
        data["current_environment"] = mode_mute()
        atomic_json(args.workdir / "services_ready.json", data, replace=False)
    except Exception as exc:
        data["error"] = f"{type(exc).__name__}: {exc}"
        if initial:
            restore_services(args.workdir, initial)
        if not (args.workdir / "failed.json").exists():
            atomic_json(args.workdir / "failed.json", data, replace=False)
        raise
    print(json.dumps(data, ensure_ascii=False, indent=2))


def restore_services(workdir, initial=None):
    if initial is None:
        initial = json.loads((Path(workdir) / "services_ready.json").read_text(encoding="utf-8"))["initial"]
    operations = []
    for unit, state in initial.items():
        if state["ActiveState"] == "active" and unit_state(unit)["ActiveState"] != "active":
            proc = subprocess.run(("systemctl", "--user", "start", unit), capture_output=True, text=True, timeout=35)
            operations.append({"operation": "start", "unit": unit, "returncode": proc.returncode, "stderr": proc.stderr})
    final = {unit: unit_state(unit) for unit in initial}
    result = {"restored_utc": utc_now(), "operations": operations, "final": final, "environment": mode_mute()}
    atomic_json(Path(workdir) / "services_restored.json", result, replace=False)
    if any(final[unit]["ActiveState"] != state["ActiveState"] for unit, state in initial.items()):
        raise RuntimeError(f"failed to restore unit states: {final}")
    return result


def save_results(args, data):
    data["validation"] = validate_series(data.get("runs", {}))
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(data, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8")
    with args.output.with_suffix(".csv").open("w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=CSV_FIELDS)
        writer.writeheader()
        for variant, run in data.get("runs", {}).items():
            for chunk in run.get("chunks", []):
                writer.writerow({
                    "variant": variant, "chunk": chunk["index"], "elapsed_s": chunk["elapsed_s"],
                    "before_monotonic": chunk["before"]["monotonic"], "after_monotonic": chunk["after"]["monotonic"],
                    "before_utc": chunk["before"]["utc"], "after_utc": chunk["after"]["utc"],
                    "player_latency_s": chunk["player_latency_s"], "samples": chunk["samples"], "error": run.get("error"),
                })
    write_report(args.output.with_suffix(".md"), data)


def validate_series(runs):
    expected = {name for name, _, _ in VARIANTS}
    errors = {name: run.get("error") for name, run in runs.items() if run.get("error")}
    completed = {name: run.get("completed") is True for name, run in runs.items()}
    return {"complete": set(runs) == expected and not errors and all(completed.values()),
            "missing": sorted(expected - set(runs)), "errors": errors, "completed": completed}


def write_report(path, data):
    lines = [
        "# T-066: WSL SoundCard часть WASAPI-этапа", "",
        "PowerShell/WASAPI из WSL не вызывались. Общий PCM и handshake находятся вне git.", "",
        "| Вариант | Запрошено, с | Фактически, с | Chunks | Completed | Capture OK | Ошибка |",
        "|---|---:|---:|---:|---|---|---|",
    ]
    for name, run in data.get("runs", {}).items():
        lines.append(f"| {name} | {run.get('seconds')} | {run.get('wall_s', 0):.3f} | {len(run.get('chunks', []))} | "
                     f"{run.get('completed')} | {run.get('capture_ok')} | {run.get('error') or ''} |")
    lines += ["", f"Полнота: `{json.dumps(data.get('validation', {}), ensure_ascii=False)}`.", "",
              f"Восстановление: `{json.dumps(data.get('restoration', {}), ensure_ascii=False, default=str)}`.", ""]
    path.write_text("\n".join(lines), encoding="utf-8")


def run_series(args):
    data = {
        "task": "T-066-wasapi-wsl", "created_utc": utc_now(), "base": args.base,
        "commands": [{"argv": sys.argv, "python": sys.executable, "cwd": os.getcwd()}],
        "runs": {}, "errors": [], "handshake_timeout_s": args.handshake_timeout,
    }
    failure_path = args.workdir / "failed.json"
    try:
        source_info = json.loads((args.workdir / "source_ready.json").read_text(encoding="utf-8"))
        pcm, checked = read_wav(source_info["path"], source_info["pcm_sha256"])
        data["source"] = source_info
        data["source_checked"] = checked
        wait_json(args.workdir / "host_direct_done.json", args.host_timeout, failure_path=failure_path)
        for variant, seconds, blocksize in VARIANTS:
            run_id = f"{variant}-{uuid.uuid4().hex[:12]}"
            request = {"variant": variant, "run_id": run_id, "seconds": seconds,
                       "source_sha256": checked["pcm_sha256"], "created": timestamp_pair()}
            request_wall = time.time()
            atomic_json(args.workdir / f"request_{variant}.json", request, replace=False)
            ready_path = args.workdir / f"host_ready_{variant}.json"
            wait_json(ready_path, args.handshake_timeout,
                      lambda item, rid=run_id, name=variant: response_matches(
                          item, name, rid, checked["pcm_sha256"], required_status="ready"), failure_path=failure_path,
                      not_before=request_wall)
            guard_playback_artifacts(args.workdir, variant, run_id,
                                     max(request_wall, ready_path.stat().st_mtime))
            start = timestamp_pair()
            start_path = args.workdir / f"playback_start_{variant}.json"
            atomic_json(start_path, {"variant": variant, "run_id": run_id, "started": start}, replace=False)
            run = play_source(pcm, seconds, blocksize, workdir=args.workdir, variant=variant)
            run.update({"run_id": run_id, "start": start, "pcm_sha256": checked["pcm_sha256"]})
            data["runs"][variant] = run
            guard_playback_artifacts(args.workdir, variant, run_id, start_path.stat().st_mtime, stages=("done",))
            atomic_json(args.workdir / f"playback_done_{variant}.json", {
                "variant": variant, "run_id": run_id, "finished": timestamp_pair(),
                "completed": run["completed"], "error": run["error"], "chunks": len(run["chunks"]),
            }, replace=False)
            if run["error"] or not run["completed"]:
                raise RuntimeError(f"playback {variant} failed: completed={run['completed']} error={run['error']}")
            capture = wait_json(args.workdir / f"capture_ok_{variant}.json", args.handshake_timeout,
                                lambda item, rid=run_id, name=variant: response_matches(
                                    item, name, rid, checked["pcm_sha256"]) and host_capture_ok(item),
                                failure_path=failure_path, not_before=request_wall)
            run["capture_ok"] = True
            run["capture_result"] = capture
            save_results(args, data)
    except Exception as exc:
        data["errors"].append(f"{type(exc).__name__}: {exc}")
        failure = {"source": "wsl", "timestamp": timestamp_pair(), "error": data["errors"][-1]}
        if not failure_path.exists():
            atomic_json(failure_path, failure, replace=False)
        save_results(args, data)
        raise
    finally:
        try:
            data["restoration"] = restore_services(args.workdir)
        except Exception as exc:
            data["errors"].append(f"restore: {type(exc).__name__}: {exc}")
            data["restoration"] = {"error": data["errors"][-1]}
        save_results(args, data)
    print(json.dumps({"validation": data["validation"], "runs": {name: {
        "wall_s": run["wall_s"], "chunks": len(run["chunks"]), "capture_ok": run.get("capture_ok"),
        "error": run["error"], "metrics": len(run.get("metrics", [])),
    } for name, run in data["runs"].items()}, "restoration": data.get("restoration")}, ensure_ascii=False, indent=2))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workdir", type=Path,
                        default=Path(os.environ["SKULL_WASAPI_DIR"]) if os.environ.get("SKULL_WASAPI_DIR") else None)
    parser.add_argument("--output", type=Path, default=RESULT)
    parser.add_argument("--base", default=subprocess.run(("git", "rev-parse", "HEAD"), cwd=ROOT,
                                                         capture_output=True, text=True).stdout.strip())
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("prepare-pcm")
    sub.add_parser("prepare-services")
    series = sub.add_parser("run-series")
    series.add_argument("--host-timeout", type=float, default=900)
    series.add_argument("--handshake-timeout", type=float, default=300)
    args = parser.parse_args()
    if args.workdir is None:
        parser.error("--workdir or SKULL_WASAPI_DIR is required")
    {"prepare-pcm": prepare_pcm, "prepare-services": prepare_services, "run-series": run_series}[args.command](args)


if __name__ == "__main__":
    main()
