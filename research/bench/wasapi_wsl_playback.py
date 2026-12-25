#!/usr/bin/env python3
"""T-066 WSL-only PCM preparation, SoundCard playback and Windows-agent handshake.

The shared directory is passed explicitly or comes from SKULL_WASAPI_DIR. This module never invokes
PowerShell/WASAPI. Active mode reads audio:mic; raw WAV/PCM stays outside git and JSON writes are atomic.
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
import wasapi_metrics as metrics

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
    own = [item for item in parsed if item["application"] == "wasapi_wsl_py"]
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


def workdir_path(workdir, value, label):
    root = Path(workdir).resolve()
    text = str(value)
    if len(text) >= 3 and text[1] == ":" and text[2] in ("/", "\\"):
        candidate = Path("/mnt") / text[0].lower() / text[2:].replace("\\", "/").lstrip("/")
    else:
        candidate = Path(text)
        if not candidate.is_absolute():
            candidate = root / candidate
    resolved = candidate.resolve()
    if resolved.parent != root:
        raise RuntimeError(f"{label} must use the same workdir {root}; got {resolved}")
    return resolved


def assert_shared_workdir(workdir, source_info, required_capture_state):
    root = Path(workdir).resolve()
    if not root.is_dir():
        raise RuntimeError(f"shared workdir does not exist: {root}")
    for name in ("source_ready.json", "services_ready.json", "host_direct_done.json"):
        workdir_path(root, name, name)
    source_path = workdir_path(root, source_info["path"], "source WAV")
    services = json.loads(workdir_path(root, "services_ready.json", "services_ready.json").read_text(encoding="utf-8"))
    current = services.get("current") or {}
    capture_state = (current.get("skull-capture") or {}).get("ActiveState")
    tts_state = (current.get("skull-tts") or {}).get("ActiveState")
    if capture_state != required_capture_state or tts_state != "inactive":
        raise RuntimeError(
            f"service readiness mismatch in {root}: skull-capture={capture_state} "
            f"(expected {required_capture_state}), skull-tts={tts_state} (expected inactive)")
    return source_path


def assert_host_ready_workdir(data, workdir):
    capture = data.get("capture_start") or {}
    for key in ("capture_wav", "capture_timestamps_csv"):
        if key not in capture:
            raise RuntimeError(f"host ready is missing capture_start.{key} for shared-workdir validation")
        workdir_path(workdir, capture[key], f"host ready {key}")


def assert_capture_workdir(data, workdir):
    for key in ("source_wav", "source_ready_json", "services_ready_json", "request_json",
                "playback_start_json", "playback_done_json", "host_ready_json"):
        if data.get(key):
            workdir_path(workdir, data[key], f"capture {key}")
    for section_name in ("capture_start", "capture_stop"):
        section = data.get(section_name) or {}
        for key in ("capture_wav", "capture_timestamps_csv"):
            if section.get(key):
                workdir_path(workdir, section[key], f"{section_name}.{key}")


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
        source_path = assert_shared_workdir(args.workdir, source_info, "inactive")
        pcm, checked = read_wav(source_path, source_info["pcm_sha256"])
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
            ready = wait_json(ready_path, args.handshake_timeout,
                      lambda item, rid=run_id, name=variant: response_matches(
                          item, name, rid, checked["pcm_sha256"], required_status="ready"), failure_path=failure_path,
                      not_before=request_wall)
            assert_host_ready_workdir(ready, args.workdir)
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
            assert_capture_workdir(capture, args.workdir)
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


ACTIVE_VARIANTS = (("wsl_smoke", 10, None), ("wsl_50ms", 600, RATE // 20), ("wsl_none", 600, None))
ACTIVE_TARGET = "skull.target"
ACTIVE_UNITS = (
    "skull-capture", "skull-wakeword", "skull-stt", "skull-brain", "skull-tts",
    "skull-llm", "skull-embed", "skull-dispatcher", "skull-vision",
)
MIC_RATE = 16000
MIC_FRAME = 480
MIC_MAX_GAP_S = 0.5
MIC_STALL_S = 3.0


def redis_client():
    import redis
    return redis.Redis(socket_connect_timeout=2.0, socket_timeout=2.0)


def last_mic_id(client=None):
    if client is None:
        client = redis_client()
    latest = client.xrevrange("audio:mic", count=1)
    return latest[0][0] if latest else "$"


def wait_new_mic_frame(last_id, timeout_s=15, client=None):
    if client is None:
        client = redis_client()
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        response = client.xread({"audio:mic": last_id}, count=1, block=1000)
        if response:
            return response[0][1][0][0]
    raise TimeoutError(f"no new audio:mic frame after {last_id!r} within {timeout_s} s")


def active_command(argv, timeout_s):
    started = time.monotonic()
    try:
        proc = subprocess.run(argv, capture_output=True, text=True, timeout=timeout_s)
        result = {"argv": list(argv), "returncode": proc.returncode, "stdout": proc.stdout, "stderr": proc.stderr,
                  "timed_out": False, "seconds": time.monotonic() - started}
    except subprocess.TimeoutExpired as exc:
        result = {"argv": list(argv), "returncode": None, "stdout": exc.stdout or "", "stderr": str(exc),
                  "timed_out": True, "seconds": time.monotonic() - started}
    if result["timed_out"] or result["returncode"]:
        raise RuntimeError(f"bounded command failed: {result}")
    return result


def active_unit_states():
    return {unit: unit_state(unit) for unit in (ACTIVE_TARGET, *ACTIVE_UNITS)}


def active_intent(state):
    return state["ActiveState"] in ("active", "activating")


def assert_capture_only():
    states = active_unit_states()
    invalid = []
    if states[ACTIVE_TARGET]["ActiveState"] != "inactive":
        invalid.append(f"{ACTIVE_TARGET}={states[ACTIVE_TARGET]['ActiveState']}")
    for unit in ACTIVE_UNITS:
        expected = "active" if unit == "skull-capture" else "inactive"
        if states[unit]["ActiveState"] != expected:
            invalid.append(f"{unit}={states[unit]['ActiveState']} (expected {expected})")
    if invalid:
        raise RuntimeError("capture-only contract violated: " + ", ".join(invalid))
    return states


def prepare_active_services(args):
    initial = {"created_utc": utc_now(), "units": active_unit_states(), "environment": mode_mute()}
    initial["initial_mic_last_id"] = last_mic_id()
    atomic_json(args.workdir / "services_initial.json", initial, replace=False)
    operations = []
    try:
        operations.append(active_command(("systemctl", "--user", "stop", ACTIVE_TARGET), 35))
        deadline = time.monotonic() + 35
        while time.monotonic() < deadline:
            states = active_unit_states()
            if all(state["ActiveState"] == "inactive" for state in states.values()):
                break
            time.sleep(0.2)
        else:
            raise TimeoutError(f"units did not become inactive after stopping {ACTIVE_TARGET}: {states}")
        operations.append(active_command(("systemctl", "--user", "start", "skull-capture"), 35))
        deadline = time.monotonic() + 35
        while time.monotonic() < deadline:
            if unit_state("skull-capture")["ActiveState"] == "active":
                break
            time.sleep(0.2)
        else:
            raise TimeoutError("skull-capture did not become active within 35 s")
        latest = wait_new_mic_frame(initial["initial_mic_last_id"], 15)
        current = assert_capture_only()
        ready = {"created_utc": utc_now(), "initial": initial, "operations": operations,
                 "current": current, "environment": mode_mute(), "capture_first_new_id": latest}
        atomic_json(args.workdir / "services_ready.json", {
            "created_utc": ready["created_utc"], "initial": initial["units"],
            "initial_environment": initial["environment"], "units_changed": operations,
            "current": current, "current_environment": ready["environment"],
            "capture_first_new_id": latest,
        }, replace=False)
        atomic_json(args.workdir / "services_active_ready.json", ready, replace=False)
        return ready
    except Exception as exc:
        try:
            restore_active_services(args.workdir, initial)
        finally:
            if not (args.workdir / "failed.json").exists():
                atomic_json(args.workdir / "failed.json", {
                    "source": "active-services", "timestamp": timestamp_pair(),
                    "error": f"{type(exc).__name__}: {exc}",
                }, replace=False)
        raise


def restore_active_services(workdir, initial=None):
    workdir = Path(workdir)
    if initial is None:
        initial = json.loads((workdir / "services_initial.json").read_text(encoding="utf-8"))
    initial_units = initial["units"]
    initial_environment = initial["environment"]
    operations = []
    errors = []
    target_active = active_intent(initial_units[ACTIVE_TARGET])
    try:
        operations.append(active_command(("systemctl", "--user", "start" if target_active else "stop", ACTIVE_TARGET), 60))
    except Exception as exc:
        errors.append(str(exc))
    for unit in ACTIVE_UNITS:
        desired = active_intent(initial_units[unit])
        current = unit_state(unit)["ActiveState"]
        if desired and current not in ("active", "activating"):
            action = "start"
        elif not desired and current != "inactive":
            action = "stop"
        else:
            continue
        try:
            operations.append(active_command(("systemctl", "--user", action, unit), 35))
        except Exception as exc:
            errors.append(str(exc))
    deadline = time.monotonic() + 120
    while time.monotonic() < deadline:
        final = active_unit_states()
        target_ok = active_intent(final[ACTIVE_TARGET]) if target_active else final[ACTIVE_TARGET]["ActiveState"] == "inactive"
        units_ok = all(active_intent(final[unit]) == active_intent(initial_units[unit]) for unit in ACTIVE_UNITS)
        if target_ok and units_ok:
            break
        time.sleep(0.5)
    else:
        errors.append(f"timed out restoring initial unit states: {final}")
    final_environment = mode_mute()
    initial_mode = initial_environment["mode"].split("mode:current ", 1)[1][0]
    current_mode = final_environment["mode"].split("mode:current ", 1)[1][0]
    if initial_mode != current_mode:
        try:
            operations.append(active_command((str(ROOT / ".venv/bin/python"), "-m", "core.dispatcher",
                                       "--switch", initial_mode, "--reason", "T-066-active-restore"), 120))
            final_environment = mode_mute()
        except Exception as exc:
            errors.append(str(exc))
    initial_mute = initial_environment["mute"]["text"]
    if final_environment["mute"]["text"] != initial_mute:
        value = "1" if initial_mute.lower().endswith("yes") else "0"
        try:
            operations.append(active_command(("pactl", "set-sink-mute", "@DEFAULT_SINK@", value), 10))
            final_environment = mode_mute()
        except Exception as exc:
            errors.append(str(exc))
    final = active_unit_states()
    health = {"environment": final_environment, "redis_ping": redis_client().ping(),
              "states_match_initial_active_intent": all(
                  active_intent(final[unit]) == active_intent(initial_units[unit]) for unit in (ACTIVE_TARGET, *ACTIVE_UNITS))}
    if final["skull-capture"]["ActiveState"] == "active":
        try:
            health["capture_new_id"] = wait_new_mic_frame(last_mic_id(), 15)
        except Exception as exc:
            errors.append(f"capture health: {type(exc).__name__}: {exc}")
    result = {"restored_utc": utc_now(), "operations": operations, "final": final,
              "health": health, "errors": errors}
    atomic_json(workdir / "services_restored.json", result, replace=False)
    if errors or not health["states_match_initial_active_intent"]:
        raise RuntimeError(f"failed to restore active-gate services: {result}")
    return result


def redis_id_text(msg_id):
    return msg_id.decode() if isinstance(msg_id, bytes) else str(msg_id)


def redis_id_parts(msg_id):
    text = redis_id_text(msg_id)
    milliseconds, sequence = text.split("-", 1)
    return int(milliseconds), int(sequence)


def analyze_frame_records(records, max_gap_s=MIC_MAX_GAP_S):
    observed_gaps = []
    id_gaps = []
    invalid = []
    out_of_order = []
    zero_frames = 0
    zero_run = max_zero_run = 0
    previous = None
    previous_id = None
    for index, record in enumerate(records):
        observed = record["observed"]["monotonic"]
        current_id = redis_id_parts(record["redis_id"])
        if previous is not None:
            observed_gaps.append({"index": index, "seconds": observed - previous})
        if previous_id is not None:
            id_gaps.append({"index": index, "seconds": (current_id[0] - previous_id[0]) / 1000})
            if current_id <= previous_id:
                out_of_order.append(index)
        if record["rate"] != MIC_RATE or record["samples"] != MIC_FRAME:
            invalid.append(index)
        zero_run = zero_run + 1 if record["zero"] else 0
        max_zero_run = max(max_zero_run, zero_run)
        zero_frames += int(record["zero"])
        previous = observed
        previous_id = current_id
    max_observed = max((gap["seconds"] for gap in observed_gaps), default=0.0)
    max_id = max((gap["seconds"] for gap in id_gaps), default=0.0)
    continuity_ok = (bool(records) and not invalid and not out_of_order
                     and max_observed <= max_gap_s and max_id <= max_gap_s)
    return {
        "continuity_ok": continuity_ok, "max_allowed_gap_s": max_gap_s,
        "frames": len(records), "samples": sum(record["samples"] for record in records),
        "pcm_duration_s": sum(record["samples"] / record["rate"] for record in records if record["rate"]),
        "invalid_frames": invalid, "out_of_order_ids": out_of_order,
        "max_observed_gap_s": max_observed, "max_redis_id_gap_s": max_id,
        "observed_gaps_over_60ms": [gap for gap in observed_gaps if gap["seconds"] > 0.06],
        "redis_id_gaps_over_60ms": [gap for gap in id_gaps if gap["seconds"] > 0.06],
        "zero_frames": zero_frames, "max_zero_run_frames": max_zero_run,
        "first_redis_id": records[0]["redis_id"] if records else None,
        "last_redis_id": records[-1]["redis_id"] if records else None,
        "first_observed": records[0]["observed"] if records else None,
        "last_observed": records[-1]["observed"] if records else None,
    }


class MicRecorder:
    def __init__(self, workdir, variant, client_factory=redis_client, stall_s=MIC_STALL_S):
        self.workdir = Path(workdir)
        self.variant = variant
        self.client_factory = client_factory
        self.stall_s = stall_s
        self.stop_event = threading.Event()
        self.ready_event = threading.Event()
        self.done_event = threading.Event()
        self.records = []
        self.error = None
        self.raw_path = self.workdir / f"mic_{variant}.pcm"
        self.ids_path = self.workdir / f"mic_{variant}_ids.jsonl"
        self.ready_path = self.workdir / f"mic_ready_{variant}.json"
        self.done_path = self.workdir / f"mic_done_{variant}.json"
        self.thread = threading.Thread(target=self._run, daemon=True)

    def start(self):
        self.thread.start()
        if not self.ready_event.wait(5):
            raise TimeoutError(f"mic recorder did not become ready within 5 s for {self.variant}")
        if self.error:
            raise RuntimeError(self.error)

    def _append(self, msg_id, fields, raw, ids, digest):
        pcm = fields[b"pcm"]
        samples = np.frombuffer(pcm, dtype=np.int16)
        record = {
            "redis_id": redis_id_text(msg_id), "observed": timestamp_pair(),
            "rate": int(fields.get(b"rate", 0)), "samples": len(samples),
            "byte_offset": self.records[-1]["byte_offset"] + self.records[-1]["samples"] * 2 if self.records else 0,
            "zero": not bool(np.any(samples)),
        }
        raw.write(pcm)
        ids.write(json.dumps(record, ensure_ascii=False) + "\n")
        raw.flush()
        ids.flush()
        digest.update(pcm)
        self.records.append(record)

    def _run(self):
        raw = ids = None
        digest = hashlib.sha256()
        try:
            raw = self.raw_path.open("xb")
            ids = self.ids_path.open("x", encoding="utf-8")
            client = self.client_factory()
            last = last_mic_id(client)
            last_frame = time.monotonic()
            atomic_json(self.ready_path, {
                "variant": self.variant, "initial_last_id": last, "started": timestamp_pair(),
                "pcm_path": str(self.raw_path), "ids_path": str(self.ids_path),
            }, replace=False)
            self.ready_event.set()
            while not self.stop_event.is_set():
                response = client.xread({"audio:mic": last}, count=100, block=1000)
                if not response:
                    if time.monotonic() - last_frame > self.stall_s:
                        raise TimeoutError(f"audio:mic stalled for more than {self.stall_s} s")
                    continue
                for msg_id, fields in response[0][1]:
                    last = msg_id
                    self._append(msg_id, fields, raw, ids, digest)
                    last_frame = time.monotonic()
            while True:
                response = client.xread({"audio:mic": last}, count=100)
                if not response:
                    break
                for msg_id, fields in response[0][1]:
                    last = msg_id
                    self._append(msg_id, fields, raw, ids, digest)
        except Exception as exc:
            self.error = f"{type(exc).__name__}: {exc}"
            failure_path = self.workdir / "failed.json"
            if not failure_path.exists():
                atomic_json(failure_path, {
                    "source": "audio:mic", "variant": self.variant, "timestamp": timestamp_pair(),
                    "error": self.error,
                }, replace=False)
        finally:
            if raw is not None:
                raw.close()
            if ids is not None:
                ids.close()
            try:
                atomic_json(self.done_path, {
                    "variant": self.variant, "finished": timestamp_pair(), "error": self.error,
                    "pcm_path": str(self.raw_path), "ids_path": str(self.ids_path),
                    "pcm_sha256": digest.hexdigest(), "frames": len(self.records),
                    "continuity": analyze_frame_records(self.records),
                }, replace=False)
            finally:
                self.ready_event.set()
                self.done_event.set()

    def close(self, drain_s=2.0, timeout_s=10):
        self.stop_event.wait(drain_s)
        self.stop_event.set()
        if not self.done_event.wait(timeout_s):
            raise TimeoutError(f"mic recorder did not close within {timeout_s} s for {self.variant}")
        result = json.loads(self.done_path.read_text(encoding="utf-8"))
        if self.error:
            raise RuntimeError(self.error)
        return result


def analyze_mic_dump(workdir, variant, unit_duration_s, expected_count):
    workdir = Path(workdir)
    done = json.loads((workdir / f"mic_done_{variant}.json").read_text(encoding="utf-8"))
    records = [json.loads(line) for line in (workdir / f"mic_{variant}_ids.jsonl").read_text(encoding="utf-8").splitlines()]
    pcm = np.frombuffer((workdir / f"mic_{variant}.pcm").read_bytes(), dtype=np.int16).astype(np.float32) / 32768.0
    markers, detection = metrics.detect_markers(pcm, MIC_RATE)
    analysis = metrics.analyze_marker_grid(markers, unit_duration_s, expected_count)
    return {
        "role": "additional observed audio:mic channel; not an independent acoustic reference",
        "done": done,
        "continuity": analyze_frame_records(records),
        "marker_analysis": analysis,
        "marker_detection": detection,
        "expected_markers": expected_count,
        "ids_jsonl": str(workdir / f"mic_{variant}_ids.jsonl"),
        "pcm_path": str(workdir / f"mic_{variant}.pcm"),
    }


def validate_active(runs):
    expected = {name for name, _, _ in ACTIVE_VARIANTS}
    errors = {name: run.get("error") for name, run in runs.items() if run.get("error")}
    completed = {name: run.get("completed") is True for name, run in runs.items()}
    return {"complete": set(runs) == expected and not errors and all(completed.values()),
            "missing": sorted(expected - set(runs)), "errors": errors, "completed": completed}


def save_active_results(args, data):
    data["validation"] = validate_active(data.get("runs", {}))
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(data, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8")
    with args.output.with_suffix(".csv").open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=CSV_FIELDS)
        writer.writeheader()
        for variant, run in data.get("runs", {}).items():
            for chunk in run.get("chunks", []):
                writer.writerow({
                    "variant": variant, "chunk": chunk["index"], "elapsed_s": chunk["elapsed_s"],
                    "before_monotonic": chunk["before"]["monotonic"], "after_monotonic": chunk["after"]["monotonic"],
                    "before_utc": chunk["before"]["utc"], "after_utc": chunk["after"]["utc"],
                    "player_latency_s": chunk["player_latency_s"], "samples": chunk["samples"], "error": run.get("error"),
                })


def run_active_series(args):
    data = {"task": "T-066-wasapi-active-wsl", "created_utc": utc_now(), "base": args.base,
            "commands": [{"argv": sys.argv, "python": sys.executable, "cwd": os.getcwd()}],
            "runs": {}, "errors": [], "handshake_timeout_s": args.handshake_timeout}
    failure_path = args.workdir / "failed.json"
    try:
        assert_capture_only()
        source_info = json.loads((args.workdir / "source_ready.json").read_text(encoding="utf-8"))
        source_path = assert_shared_workdir(args.workdir, source_info, "active")
        pcm, checked = read_wav(source_path, source_info["pcm_sha256"])
        data["source"] = source_info
        data["source_checked"] = checked
        wait_json(args.workdir / "host_direct_done.json", args.host_timeout, failure_path=failure_path)
        for variant, seconds, blocksize in ACTIVE_VARIANTS:
            assert_capture_only()
            run_id = f"{variant}-{uuid.uuid4().hex[:12]}"
            request = {"variant": variant, "run_id": run_id, "seconds": seconds,
                       "source_sha256": checked["pcm_sha256"], "created": timestamp_pair()}
            request_wall = time.time()
            atomic_json(args.workdir / f"request_{variant}.json", request, replace=False)
            ready_path = args.workdir / f"host_ready_{variant}.json"
            ready = wait_json(ready_path, args.handshake_timeout,
                               lambda item, rid=run_id, name=variant: response_matches(
                                   item, name, rid, checked["pcm_sha256"], required_status="ready"),
                               failure_path=failure_path, not_before=request_wall)
            assert_host_ready_workdir(ready, args.workdir)
            guard_playback_artifacts(args.workdir, variant, run_id,
                                              max(request_wall, ready_path.stat().st_mtime))
            recorder = MicRecorder(args.workdir, variant)
            run = None
            try:
                recorder.start()
                start = timestamp_pair()
                start_path = args.workdir / f"playback_start_{variant}.json"
                atomic_json(start_path, {"variant": variant, "run_id": run_id, "started": start}, replace=False)
                run = play_source(pcm, seconds, blocksize, workdir=args.workdir, variant=variant)
                run.update({"run_id": run_id, "start": start, "pcm_sha256": checked["pcm_sha256"]})
                data["runs"][variant] = run
                guard_playback_artifacts(args.workdir, variant, run_id, start_path.stat().st_mtime,
                                                  stages=("done",))
                atomic_json(args.workdir / f"playback_done_{variant}.json", {
                    "variant": variant, "run_id": run_id, "finished": timestamp_pair(),
                    "completed": run["completed"], "error": run["error"], "chunks": len(run["chunks"]),
                }, replace=False)
            finally:
                if recorder.thread.is_alive() or recorder.done_path.exists():
                    recorder.close()
            expected_markers = sum(marker["start_s"] + MARKER_S <= seconds for marker in source_info["markers"])
            run["mic"] = analyze_mic_dump(args.workdir, variant, source_info["unit_duration_s"], expected_markers)
            if run["error"] or not run["completed"]:
                raise RuntimeError(f"playback {variant} failed: completed={run['completed']} error={run['error']}")
            if not run["mic"]["continuity"]["continuity_ok"]:
                raise RuntimeError(f"audio:mic continuity failed for {variant}: {run['mic']['continuity']}")
            capture = wait_json(args.workdir / f"capture_ok_{variant}.json", args.handshake_timeout,
                                         lambda item, rid=run_id, name=variant: response_matches(
                                             item, name, rid, checked["pcm_sha256"]) and host_capture_ok(item),
                                         failure_path=failure_path, not_before=request_wall)
            assert_capture_workdir(capture, args.workdir)
            run["capture_ok"] = True
            run["capture_result"] = capture
            save_active_results(args, data)
    except Exception as exc:
        data["errors"].append(f"{type(exc).__name__}: {exc}")
        if not failure_path.exists():
            atomic_json(failure_path, {"source": "active-wsl", "timestamp": timestamp_pair(),
                                                "error": data["errors"][-1]}, replace=False)
        save_active_results(args, data)
        raise
    finally:
        try:
            data["restoration"] = restore_active_services(args.workdir)
        except Exception as exc:
            data["errors"].append(f"restore: {type(exc).__name__}: {exc}")
            data["restoration"] = {"error": data["errors"][-1]}
        save_active_results(args, data)
    print(json.dumps({"validation": data["validation"], "runs": {name: {
        "wall_s": run["wall_s"], "chunks": len(run["chunks"]), "capture_ok": run.get("capture_ok"),
        "mic_continuity": run.get("mic", {}).get("continuity", {}).get("continuity_ok"),
        "mic_markers": run.get("mic", {}).get("marker_analysis", {}).get("count"),
        "error": run["error"],
    } for name, run in data["runs"].items()}, "restoration": data.get("restoration")}, ensure_ascii=False, indent=2))



def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workdir", type=Path,
                        default=Path(os.environ["SKULL_WASAPI_DIR"]) if os.environ.get("SKULL_WASAPI_DIR") else None)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--base", default=subprocess.run(("git", "rev-parse", "HEAD"), cwd=ROOT,
                                                         capture_output=True, text=True).stdout.strip())
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("prepare-pcm")
    sub.add_parser("prepare-services")
    sub.add_parser("prepare-active")
    sub.add_parser("restore-active")
    series = sub.add_parser("run-series")
    series.add_argument("--host-timeout", type=float, default=900)
    series.add_argument("--handshake-timeout", type=float, default=300)
    active = sub.add_parser("run-active")
    active.add_argument("--host-timeout", type=float, default=30)
    active.add_argument("--handshake-timeout", type=float, default=300)
    args = parser.parse_args()
    if args.workdir is None:
        parser.error("--workdir or SKULL_WASAPI_DIR is required")
    if args.command == "run-active" and args.output is None:
        parser.error("--output is required for run-active")
    if args.command == "run-series" and args.output is None:
        args.output = RESULT
    handlers = {
        "prepare-pcm": prepare_pcm,
        "prepare-services": prepare_services,
        "prepare-active": prepare_active_services,
        "restore-active": lambda args: restore_active_services(args.workdir),
        "run-series": run_series,
        "run-active": run_active_series,
    }
    handlers[args.command](args)


if __name__ == "__main__":
    main()
