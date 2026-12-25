#!/usr/bin/env python3
"""T-066 active-capture WSL playback with audio:mic evidence and bounded service restoration."""
import argparse
import hashlib
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import numpy as np

import wasapi_wsl_playback as playback
import wasapi_metrics as metrics

ROOT = Path(__file__).resolve().parents[2]
VARIANTS = (("wsl_smoke", 10, None), ("wsl_50ms", 600, playback.RATE // 20), ("wsl_none", 600, None))
TARGET = "skull.target"
UNITS = (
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


def command(argv, timeout_s):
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


def unit_states():
    return {unit: playback.unit_state(unit) for unit in (TARGET, *UNITS)}


def active_intent(state):
    return state["ActiveState"] in ("active", "activating")


def assert_capture_only():
    states = unit_states()
    invalid = []
    if states[TARGET]["ActiveState"] != "inactive":
        invalid.append(f"{TARGET}={states[TARGET]['ActiveState']}")
    for unit in UNITS:
        expected = "active" if unit == "skull-capture" else "inactive"
        if states[unit]["ActiveState"] != expected:
            invalid.append(f"{unit}={states[unit]['ActiveState']} (expected {expected})")
    if invalid:
        raise RuntimeError("capture-only contract violated: " + ", ".join(invalid))
    return states


def prepare_active_services(args):
    initial = {"created_utc": playback.utc_now(), "units": unit_states(), "environment": playback.mode_mute()}
    initial["initial_mic_last_id"] = last_mic_id()
    playback.atomic_json(args.workdir / "services_initial.json", initial, replace=False)
    operations = []
    try:
        operations.append(command(("systemctl", "--user", "stop", TARGET), 35))
        deadline = time.monotonic() + 35
        while time.monotonic() < deadline:
            states = unit_states()
            if all(state["ActiveState"] == "inactive" for state in states.values()):
                break
            time.sleep(0.2)
        else:
            raise TimeoutError(f"units did not become inactive after stopping {TARGET}: {states}")
        operations.append(command(("systemctl", "--user", "start", "skull-capture"), 35))
        deadline = time.monotonic() + 35
        while time.monotonic() < deadline:
            if playback.unit_state("skull-capture")["ActiveState"] == "active":
                break
            time.sleep(0.2)
        else:
            raise TimeoutError("skull-capture did not become active within 35 s")
        latest = wait_new_mic_frame(initial["initial_mic_last_id"], 15)
        current = assert_capture_only()
        ready = {"created_utc": playback.utc_now(), "initial": initial, "operations": operations,
                 "current": current, "environment": playback.mode_mute(), "capture_first_new_id": latest}
        playback.atomic_json(args.workdir / "services_ready.json", {
            "created_utc": ready["created_utc"], "initial": initial["units"],
            "initial_environment": initial["environment"], "units_changed": operations,
            "current": current, "current_environment": ready["environment"],
            "capture_first_new_id": latest,
        }, replace=False)
        playback.atomic_json(args.workdir / "services_active_ready.json", ready, replace=False)
        return ready
    except Exception as exc:
        try:
            restore_active_services(args.workdir, initial)
        finally:
            if not (args.workdir / "failed.json").exists():
                playback.atomic_json(args.workdir / "failed.json", {
                    "source": "active-services", "timestamp": playback.timestamp_pair(),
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
    target_active = active_intent(initial_units[TARGET])
    try:
        operations.append(command(("systemctl", "--user", "start" if target_active else "stop", TARGET), 60))
    except Exception as exc:
        errors.append(str(exc))
    for unit in UNITS:
        desired = active_intent(initial_units[unit])
        current = playback.unit_state(unit)["ActiveState"]
        if desired and current not in ("active", "activating"):
            action = "start"
        elif not desired and current != "inactive":
            action = "stop"
        else:
            continue
        try:
            operations.append(command(("systemctl", "--user", action, unit), 35))
        except Exception as exc:
            errors.append(str(exc))
    deadline = time.monotonic() + 120
    while time.monotonic() < deadline:
        final = unit_states()
        target_ok = active_intent(final[TARGET]) if target_active else final[TARGET]["ActiveState"] == "inactive"
        units_ok = all(active_intent(final[unit]) == active_intent(initial_units[unit]) for unit in UNITS)
        if target_ok and units_ok:
            break
        time.sleep(0.5)
    else:
        errors.append(f"timed out restoring initial unit states: {final}")
    final_environment = playback.mode_mute()
    initial_mode = initial_environment["mode"].split("mode:current ", 1)[1][0]
    current_mode = final_environment["mode"].split("mode:current ", 1)[1][0]
    if initial_mode != current_mode:
        try:
            operations.append(command((str(ROOT / ".venv/bin/python"), "-m", "core.dispatcher",
                                       "--switch", initial_mode, "--reason", "T-066-active-restore"), 120))
            final_environment = playback.mode_mute()
        except Exception as exc:
            errors.append(str(exc))
    initial_mute = initial_environment["mute"]["text"]
    if final_environment["mute"]["text"] != initial_mute:
        value = "1" if initial_mute.lower().endswith("yes") else "0"
        try:
            operations.append(command(("pactl", "set-sink-mute", "@DEFAULT_SINK@", value), 10))
            final_environment = playback.mode_mute()
        except Exception as exc:
            errors.append(str(exc))
    final = unit_states()
    health = {"environment": final_environment, "redis_ping": redis_client().ping(),
              "states_match_initial_active_intent": all(
                  active_intent(final[unit]) == active_intent(initial_units[unit]) for unit in (TARGET, *UNITS))}
    if final["skull-capture"]["ActiveState"] == "active":
        try:
            health["capture_new_id"] = wait_new_mic_frame(last_mic_id(), 15)
        except Exception as exc:
            errors.append(f"capture health: {type(exc).__name__}: {exc}")
    result = {"restored_utc": playback.utc_now(), "operations": operations, "final": final,
              "health": health, "errors": errors}
    playback.atomic_json(workdir / "services_restored.json", result, replace=False)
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
            "redis_id": redis_id_text(msg_id), "observed": playback.timestamp_pair(),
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
            playback.atomic_json(self.ready_path, {
                "variant": self.variant, "initial_last_id": last, "started": playback.timestamp_pair(),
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
                playback.atomic_json(failure_path, {
                    "source": "audio:mic", "variant": self.variant, "timestamp": playback.timestamp_pair(),
                    "error": self.error,
                }, replace=False)
        finally:
            if raw is not None:
                raw.close()
            if ids is not None:
                ids.close()
            try:
                playback.atomic_json(self.done_path, {
                    "variant": self.variant, "finished": playback.timestamp_pair(), "error": self.error,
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
    expected = {name for name, _, _ in VARIANTS}
    errors = {name: run.get("error") for name, run in runs.items() if run.get("error")}
    completed = {name: run.get("completed") is True for name, run in runs.items()}
    return {"complete": set(runs) == expected and not errors and all(completed.values()),
            "missing": sorted(expected - set(runs)), "errors": errors, "completed": completed}


def save_results(args, data):
    data["validation"] = validate_active(data.get("runs", {}))
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(data, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8")
    with args.output.with_suffix(".csv").open("w", encoding="utf-8", newline="") as handle:
        writer = playback.csv.DictWriter(handle, fieldnames=playback.CSV_FIELDS)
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
    data = {"task": "T-066-wasapi-active-wsl", "created_utc": playback.utc_now(), "base": args.base,
            "commands": [{"argv": sys.argv, "python": sys.executable, "cwd": os.getcwd()}],
            "runs": {}, "errors": [], "handshake_timeout_s": args.handshake_timeout}
    failure_path = args.workdir / "failed.json"
    try:
        assert_capture_only()
        source_info = json.loads((args.workdir / "source_ready.json").read_text(encoding="utf-8"))
        pcm, checked = playback.read_wav(source_info["path"], source_info["pcm_sha256"])
        data["source"] = source_info
        data["source_checked"] = checked
        playback.wait_json(args.workdir / "host_direct_done.json", args.host_timeout, failure_path=failure_path)
        for variant, seconds, blocksize in VARIANTS:
            assert_capture_only()
            run_id = f"{variant}-{playback.uuid.uuid4().hex[:12]}"
            request = {"variant": variant, "run_id": run_id, "seconds": seconds,
                       "source_sha256": checked["pcm_sha256"], "created": playback.timestamp_pair()}
            request_wall = time.time()
            playback.atomic_json(args.workdir / f"request_{variant}.json", request, replace=False)
            ready_path = args.workdir / f"host_ready_{variant}.json"
            playback.wait_json(ready_path, args.handshake_timeout,
                               lambda item, rid=run_id, name=variant: playback.response_matches(
                                   item, name, rid, checked["pcm_sha256"], required_status="ready"),
                               failure_path=failure_path, not_before=request_wall)
            playback.guard_playback_artifacts(args.workdir, variant, run_id,
                                              max(request_wall, ready_path.stat().st_mtime))
            recorder = MicRecorder(args.workdir, variant)
            run = None
            try:
                recorder.start()
                start = playback.timestamp_pair()
                start_path = args.workdir / f"playback_start_{variant}.json"
                playback.atomic_json(start_path, {"variant": variant, "run_id": run_id, "started": start}, replace=False)
                run = playback.play_source(pcm, seconds, blocksize, workdir=args.workdir, variant=variant)
                run.update({"run_id": run_id, "start": start, "pcm_sha256": checked["pcm_sha256"]})
                data["runs"][variant] = run
                playback.guard_playback_artifacts(args.workdir, variant, run_id, start_path.stat().st_mtime,
                                                  stages=("done",))
                playback.atomic_json(args.workdir / f"playback_done_{variant}.json", {
                    "variant": variant, "run_id": run_id, "finished": playback.timestamp_pair(),
                    "completed": run["completed"], "error": run["error"], "chunks": len(run["chunks"]),
                }, replace=False)
            finally:
                if recorder.thread.is_alive() or recorder.done_path.exists():
                    recorder.close()
            expected_markers = sum(marker["start_s"] + playback.MARKER_S <= seconds for marker in source_info["markers"])
            run["mic"] = analyze_mic_dump(args.workdir, variant, source_info["unit_duration_s"], expected_markers)
            if run["error"] or not run["completed"]:
                raise RuntimeError(f"playback {variant} failed: completed={run['completed']} error={run['error']}")
            if not run["mic"]["continuity"]["continuity_ok"]:
                raise RuntimeError(f"audio:mic continuity failed for {variant}: {run['mic']['continuity']}")
            capture = playback.wait_json(args.workdir / f"capture_ok_{variant}.json", args.handshake_timeout,
                                         lambda item, rid=run_id, name=variant: playback.response_matches(
                                             item, name, rid, checked["pcm_sha256"]) and playback.host_capture_ok(item),
                                         failure_path=failure_path, not_before=request_wall)
            run["capture_ok"] = True
            run["capture_result"] = capture
            save_results(args, data)
    except Exception as exc:
        data["errors"].append(f"{type(exc).__name__}: {exc}")
        if not failure_path.exists():
            playback.atomic_json(failure_path, {"source": "active-wsl", "timestamp": playback.timestamp_pair(),
                                                "error": data["errors"][-1]}, replace=False)
        save_results(args, data)
        raise
    finally:
        try:
            data["restoration"] = restore_active_services(args.workdir)
        except Exception as exc:
            data["errors"].append(f"restore: {type(exc).__name__}: {exc}")
            data["restoration"] = {"error": data["errors"][-1]}
        save_results(args, data)
    print(json.dumps({"validation": data["validation"], "runs": {name: {
        "wall_s": run["wall_s"], "chunks": len(run["chunks"]), "capture_ok": run.get("capture_ok"),
        "mic_continuity": run.get("mic", {}).get("continuity", {}).get("continuity_ok"),
        "mic_markers": run.get("mic", {}).get("marker_analysis", {}).get("count"),
        "error": run["error"],
    } for name, run in data["runs"].items()}, "restoration": data.get("restoration")}, ensure_ascii=False, indent=2))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workdir", type=Path, required=True)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--base", default=subprocess.run(("git", "rev-parse", "HEAD"), cwd=ROOT,
                                                         capture_output=True, text=True).stdout.strip())
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("prepare-active")
    sub.add_parser("restore-active")
    series = sub.add_parser("run-active")
    series.add_argument("--host-timeout", type=float, default=30)
    series.add_argument("--handshake-timeout", type=float, default=300)
    args = parser.parse_args()
    if args.command == "run-active" and args.output is None:
        parser.error("--output is required for run-active")
    if args.command == "prepare-active":
        prepare_active_services(args)
    elif args.command == "restore-active":
        restore_active_services(args.workdir)
    else:
        run_active_series(args)


if __name__ == "__main__":
    main()
