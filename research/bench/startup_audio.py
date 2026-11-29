#!/usr/bin/env python3
"""T-064: localize the missing audible reply at WSL startup.

Only the assigned test phrase and its linked reply/TTS events are saved. The WAV is
created in a temporary directory and removed after the check. Audible commands are
separate from the silent snapshot/preflight commands.
"""
import argparse
import csv
import hashlib
import json
import platform
import re
import subprocess
import tempfile
import time
import wave
from datetime import datetime
from importlib.metadata import version
from pathlib import Path

import numpy as np
import redis

ROOT = Path(__file__).resolve().parents[2]
RATE = 22050
LOG = Path("/mnt/wslg/pulseaudio.log")
TARGET = "Костян, ты тут?"
DEFAULT_OUTPUT = ROOT / "research/bench/results/i15_startup_2026-11-29.json"
PACTL_TIMEOUT_S = 4
CSV_FIELDS = (
    "timestamp", "check", "phase", "capture_state", "mic_realtime_x", "returncode", "wall_s",
    "pactl_sinks_s", "pactl_sink_inputs_s", "rdp_latency_us", "rdp_configured_latency_us",
    "sink_input_buffer_us", "sink_input_sink_us", "q_overrun_count", "q_underrun_count", "error",
)


def stamp():
    return datetime.now().astimezone().isoformat()


def run_cmd(args, timeout=PACTL_TIMEOUT_S, encoding="utf-8", cwd=None):
    t0 = time.perf_counter()
    try:
        p = subprocess.run(args, capture_output=True, timeout=timeout, cwd=cwd)
        return {
            "seconds": round(time.perf_counter() - t0, 6),
            "returncode": p.returncode,
            "timed_out": False,
            "text": (p.stdout + p.stderr).decode(encoding, errors="replace").strip(),
        }
    except (subprocess.TimeoutExpired, OSError) as e:
        return {
            "seconds": round(time.perf_counter() - t0, 6),
            "returncode": None,
            "timed_out": isinstance(e, subprocess.TimeoutExpired),
            "text": str(e),
        }


def pactl(*args):
    return run_cmd(("pactl", *args))


def capture_state():
    p = run_cmd(("systemctl", "--user", "is-active", "skull-capture"))
    return p["text"].splitlines()[-1] if p["text"] else "unknown"


def mode_status():
    return run_cmd((str(ROOT / ".venv/bin/python"), "-m", "core.dispatcher", "--status"), cwd=ROOT)["text"]


def mic_realtime():
    if capture_state() != "active":
        return None
    p = run_cmd(("journalctl", "--user", "-u", "skull-capture", "-n", "20", "--no-pager"))
    matches = re.findall(r"(\d+) frames, ([0-9.]+)x realtime", p["text"])
    return float(matches[-1][1]) if matches else None


def log_offset():
    try:
        return len(LOG.read_text(encoding="utf-8", errors="replace").splitlines())
    except OSError:
        return 0


def q_events(offset):
    try:
        lines = LOG.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        lines = []
    new = lines[offset:] if offset <= len(lines) else lines
    hits = [x for x in new if "q overrun" in x.lower() or "underrun" in x.lower()]
    return {
        "overrun_count": sum("q overrun" in x.lower() for x in hits),
        "underrun_count": sum("underrun" in x.lower() for x in hits),
        "lines": hits[-20:],
    }


def sink_latencies(text):
    m = re.search(r"Latency:\s*(\d+) usec, configured\s*(\d+) usec", text)
    return (int(m.group(1)), int(m.group(2))) if m else (None, None)


def sink_input_summaries(text, application=None):
    result = []
    for block in re.split(r"\n\s*\n", text):
        if not block.startswith("Sink Input #"):
            continue
        def number(pattern):
            m = re.search(pattern, block)
            return int(m.group(1)) if m else None
        def string(pattern):
            m = re.search(pattern, block)
            return m.group(1) if m else None
        app = string(r"application\.name\s*=\s*\"([^\"]+)\"")
        if application and app != application:
            continue
        result.append({
            "id": string(r"^Sink Input #(\d+)"),
            "buffer_latency_us": number(r"Buffer Latency:\s*(\d+) usec"),
            "sink_latency_us": number(r"Sink Latency:\s*(\d+) usec"),
            "corked": string(r"Corked:\s*(\S+)"),
            "application": app,
            "raw": block,
        })
    return result


def windows_defaults():
    command = r'''
[Console]::OutputEncoding = [Text.Encoding]::UTF8
[Windows.Media.Devices.MediaDevice,Windows.Media.Devices,ContentType=WindowsRuntime] | Out-Null
$eps = Get-PnpDevice -Class AudioEndpoint
function name($id) { $g = ($id -split "#")[2]; ($eps | Where-Object { $_.InstanceId -like "*$g" } | Select-Object -First 1).FriendlyName }
"OUT|" + (name ([Windows.Media.Devices.MediaDevice]::GetDefaultAudioRenderId(0)))
"IN|" + (name ([Windows.Media.Devices.MediaDevice]::GetDefaultAudioCaptureId(0)))
'''
    return run_cmd(("/mnt/c/Windows/System32/WindowsPowerShell/v1.0/powershell.exe", "-NoProfile", "-Command", command))


def environment():
    model = json.loads((ROOT / "models/tts/ru_RU-dmitri-medium.onnx.json").read_text(encoding="utf-8"))
    return {
        "soundcard_version": version("soundcard"),
        "rate": model["audio"]["sample_rate"],
        "python": platform.python_version(),
        "kernel": platform.release(),
        "wsl": run_cmd(("/mnt/c/Windows/System32/wsl.exe", "--version"), encoding="utf-16le"),
        "windows": run_cmd(("/mnt/c/Windows/System32/cmd.exe", "/c", "ver"), encoding="cp866"),
        "windows_defaults": windows_defaults(),
        "wslg_versions": Path("/mnt/wslg/versions.txt").read_text(encoding="utf-8"),
        "os_release": Path("/etc/os-release").read_text(encoding="utf-8"),
    }


def stream_ids(r, streams):
    return {s: (r.xrevrange(s, count=1) or [[b"0-0"]])[0][0] for s in streams}


def fields(raw):
    return {k.decode(): v.decode(errors="replace") for k, v in raw.items()}


def is_target(text):
    normalized = re.sub(r"[^\w\s]", " ", text.lower().replace("ё", "е"))
    return " ".join(normalized.split()) == "костян ты тут"


def write_csv(path, measurements):
    with path.open("w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=CSV_FIELDS)
        writer.writeheader()
        for m in measurements:
            writer.writerow({k: m.get(k) for k in CSV_FIELDS})


def save(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    write_csv(path.with_suffix(".csv"), data["measurements"])


def new_data():
    return {
        "task": "T-064",
        "created": stamp(),
        "rate": RATE,
        "target": TARGET,
        "environment": {},
        "initial": {},
        "signal": {},
        "measurements": [],
        "assistant_tests": {},
        "notes": [],
    }


def load_data(path):
    if not path.exists():
        raise SystemExit(f"run snapshot first: {path}")
    return json.loads(path.read_text(encoding="utf-8"))


def snapshot(args):
    if args.output.exists():
        raise SystemExit(f"refusing to overwrite existing results: {args.output}")
    data = new_data()
    data["environment"] = environment()
    r = redis.Redis()
    data["initial"] = {
        "timestamp": stamp(),
        "capture_state": capture_state(),
        "mode": mode_status(),
        "mute": pactl("get-sink-mute", "@DEFAULT_SINK@"),
        "volume": pactl("get-sink-volume", "@DEFAULT_SINK@"),
        "pactl_info": pactl("info"),
        "sinks": pactl("list", "sinks"),
        "sink_inputs": pactl("list", "sink-inputs"),
        "mic_realtime_x": mic_realtime(),
        "pulse_log_tail": LOG.read_text(encoding="utf-8", errors="replace").splitlines()[-200:],
        "event_cursors_only": {k: v.decode() for k, v in stream_ids(r, ("events:reply", "events:tts", "events:ambient")).items()},
    }
    save(args.output, data)
    print(json.dumps(data["initial"], ensure_ascii=False, indent=2))


def make_signal():
    tmp = tempfile.TemporaryDirectory(prefix="t064-startup-")
    path = Path(tmp.name) / "signal.wav"
    t = np.arange(round(RATE * 0.4), dtype=np.float64) / RATE
    fade = np.minimum(np.minimum(t / 0.02, (0.4 - t) / 0.02), 1.0)
    pcm = (np.sin(2 * np.pi * 880 * t) * fade * 12000).astype(np.int16)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(RATE)
        w.writeframes(pcm.tobytes())
    return tmp, path, hashlib.sha256(pcm.tobytes()).hexdigest()


def preflight(args):
    data = load_data(args.output)
    tmp, wav, digest = make_signal()
    try:
        with wave.open(str(wav), "rb") as w:
            params = {"rate": w.getframerate(), "channels": w.getnchannels(), "sample_width": w.getsampwidth(), "frames": w.getnframes()}
        info = run_cmd(("sox", "--i", str(wav)))
        if info["returncode"] != 0 or params != {"rate": RATE, "channels": 1, "sample_width": 2, "frames": round(RATE * 0.4)}:
            raise SystemExit("invalid test WAV")
        data["signal"] = {
            "duration_s": 0.4,
            "frequency_hz": 880,
            "format": params,
            "pcm_sha256": digest,
            "sox_info": info,
            "temporary_file_removed": True,
        }
        save(args.output, data)
        print(json.dumps(data["signal"], ensure_ascii=False, indent=2))
    finally:
        tmp.cleanup()


def base_measurement(check, phase):
    return {
        "timestamp": stamp(),
        "check": check,
        "phase": phase,
        "capture_state": capture_state(),
        "mic_realtime_x": mic_realtime(),
        "error": None,
    }


def beep(args):
    data = load_data(args.output)
    result = base_measurement("windows_beep", "windows")
    command = ("/mnt/c/Windows/System32/WindowsPowerShell/v1.0/powershell.exe", "-NoProfile", "-Command", "[Console]::Beep(880,300)")
    result["command"] = list(command)
    t0 = time.perf_counter()
    p = run_cmd(command, timeout=10)
    result["wall_s"] = round(time.perf_counter() - t0, 6)
    result["returncode"] = p["returncode"]
    result["output"] = p["text"]
    data["measurements"].append(result)
    save(args.output, data)
    print(json.dumps(result, ensure_ascii=False, indent=2))


def paplay(args):
    data = load_data(args.output)
    expected = "inactive" if args.phase == "B" else "active"
    if capture_state() != expected:
        raise SystemExit(f"phase {args.phase}: expected skull-capture={expected}")
    result = base_measurement("paplay", args.phase)
    offset = log_offset()
    tmp, wav, digest = make_signal()
    p = None
    try:
        if data["signal"].get("pcm_sha256") not in (None, digest):
            raise RuntimeError("signal hash changed")
        result["signal_sha256"] = digest
        print(f"PLAY paplay phase={args.phase}", flush=True)
        t0 = time.perf_counter()
        p = subprocess.Popen(("paplay", str(wav)), stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        time.sleep(0.1)
        sinks = pactl("list", "sinks")
        inputs = pactl("list", "sink-inputs")
        out, err = p.communicate(timeout=10)
        result["wall_s"] = round(time.perf_counter() - t0, 6)
        result["returncode"] = p.returncode
        result["stdout"] = out.decode(errors="replace")
        result["stderr"] = err.decode(errors="replace")
        result["rdp_latency_us"], result["rdp_configured_latency_us"] = sink_latencies(sinks["text"])
        result["pactl_sinks_s"] = sinks["seconds"]
        result["pactl_sink_inputs_s"] = inputs["seconds"]
        result["sink_inputs"] = sink_input_summaries(inputs["text"], application="paplay")
        if result["sink_inputs"]:
            result["sink_input_buffer_us"] = result["sink_inputs"][0]["buffer_latency_us"]
            result["sink_input_sink_us"] = result["sink_inputs"][0]["sink_latency_us"]
        time.sleep(1.0)
    except Exception as e:
        result["error"] = f"{type(e).__name__}: {e}"
        if p is not None and p.poll() is None:
            p.kill()
            p.wait()
    finally:
        tmp.cleanup()
    result["q"] = q_events(offset)
    result["q_overrun_count"] = result["q"]["overrun_count"]
    result["q_underrun_count"] = result["q"]["underrun_count"]
    data["measurements"].append(result)
    save(args.output, data)
    print(json.dumps(result, ensure_ascii=False, indent=2))


def assistant_snapshot(r, ids, start_ts, sink_inputs=False):
    result = {"first_audio": None, "end_audio": None, "replies": [], "tts": [], "ambient": []}
    deadline = time.time() + 90
    while time.time() < deadline:
        events = r.xread(ids, block=500)
        if not events:
            if result["first_audio"] and result["end_audio"]:
                break
            continue
        for stream, items in events:
            name = stream.decode()
            for event_id, raw in items:
                ids[name] = event_id
                f = fields(raw)
                if f.get("ts") and abs(float(f["ts"]) - start_ts) > 0.001:
                    continue
                if name == "events:ambient" and not is_target(f.get("text", "")):
                    continue
                if name == "events:reply":
                    result["replies"].append({"event_id": event_id.decode(), **f})
                elif name == "events:ambient":
                    result["ambient"].append({"event_id": event_id.decode(), **f})
                elif name == "events:tts":
                    result["tts"].append({"event_id": event_id.decode(), **f})
                    if f.get("phase") == "first_audio":
                        result["first_audio"] = float(f["t"])
                    elif f.get("phase") == "end":
                        result["end_audio"] = float(f["t"])
    return result


def synthetic(args):
    data = load_data(args.output)
    if "synthetic" in data["assistant_tests"]:
        raise SystemExit("synthetic test already recorded")
    r = redis.Redis()
    ids = stream_ids(r, ("events:reply", "events:tts", "events:ambient"))
    ts = time.time()
    published = {
        "text": TARGET, "lang": "ru", "ts": f"{ts:.3f}", "trigger": "speech", "speaker": "owner",
        "spk_score": "0.62", "seg_s": "1.20", "pause_s": "0.85",
    }
    print("SYNTHETIC assigned transcript: not live owner speech", flush=True)
    event_id = r.xadd("events:transcript", published)
    result = {
        "published_at": stamp(),
        "published_ts": ts,
        "event_id": event_id.decode(),
        "published": published,
        "capture_state": capture_state(),
    }
    result.update(assistant_snapshot(r, ids, ts))
    result["first_audio_delay_s"] = result["first_audio"] - ts if result["first_audio"] is not None else None
    result["sinks_after"] = pactl("list", "sinks")
    result["sink_inputs_after"] = pactl("list", "sink-inputs")
    data["assistant_tests"]["synthetic"] = result
    save(args.output, data)
    print(json.dumps(result, ensure_ascii=False, indent=2))


def live(args):
    data = load_data(args.output)
    if "live" in data["assistant_tests"]:
        raise SystemExit("live test already recorded")
    r = redis.Redis()
    streams = ("events:transcript", "events:ambient", "events:reply", "events:tts")
    ids = stream_ids(r, streams)
    record = {
        "started_at": stamp(),
        "started_ts": time.time(),
        "capture_state": capture_state(),
        "attempts": [],
        "ambient": [],
        "replies": [],
        "tts": [],
    }
    data["assistant_tests"]["live"] = record
    save(args.output, data)
    print("LIVE: listen only for the assigned phrase, at most three attempts", flush=True)
    deadline = time.time() + args.timeout
    last_attempt = None
    while time.time() < deadline:
        if len(record["attempts"]) >= 3 and last_attempt is not None and time.time() - last_attempt > 30:
            break
        events = r.xread(ids, block=500)
        if not events:
            continue
        changed = False
        for stream, items in events:
            name = stream.decode()
            for event_id, raw in items:
                ids[name] = event_id
                f = fields(raw)
                if name == "events:transcript":
                    if not is_target(f.get("text", "")) or len(record["attempts"]) >= 3:
                        continue
                    attempt = {"event_id": event_id.decode(), **f}
                    record["attempts"].append(attempt)
                    last_attempt = time.time()
                    print(f"LIVE attempt {len(record['attempts'])}: speaker={f.get('speaker')} score={f.get('spk_score')}", flush=True)
                    changed = True
                    continue
                if name == "events:ambient" and not is_target(f.get("text", "")):
                    continue
                if name in ("events:reply", "events:tts") and f.get("ts"):
                    if not any(abs(float(f["ts"]) - float(a["ts"])) <= 0.001 for a in record["attempts"]):
                        continue
                if name == "events:ambient":
                    record["ambient"].append({"event_id": event_id.decode(), **f})
                    changed = True
                elif name == "events:reply":
                    record["replies"].append({"event_id": event_id.decode(), **f})
                    print(f"LIVE reply: {f.get('text', '')}", flush=True)
                    changed = True
                elif name == "events:tts":
                    record["tts"].append({"event_id": event_id.decode(), **f})
                    if f.get("phase") == "first_audio":
                        print(f"LIVE first_audio t={f.get('t')} ts={f.get('ts')}", flush=True)
                    changed = True
        if changed:
            save(args.output, data)
    record["finished_at"] = stamp()
    record["capture_state_end"] = capture_state()
    save(args.output, data)
    print(json.dumps(record, ensure_ascii=False, indent=2))


def note(args):
    data = load_data(args.output)
    data["notes"].append({"timestamp": stamp(), "phase": args.phase, "kind": args.kind, "text": args.text})
    save(args.output, data)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("snapshot")
    sub.add_parser("preflight")
    sub.add_parser("beep")
    play = sub.add_parser("paplay")
    play.add_argument("--phase", choices=("A", "B", "C"), required=True)
    sub.add_parser("synthetic")
    live_cmd = sub.add_parser("live")
    live_cmd.add_argument("--timeout", type=int, default=120)
    nt = sub.add_parser("note")
    nt.add_argument("--phase", required=True)
    nt.add_argument("--kind", default="owner_hearing")
    nt.add_argument("--text", required=True)
    args = parser.parse_args()
    {
        "snapshot": snapshot,
        "preflight": preflight,
        "beep": beep,
        "paplay": paplay,
        "synthetic": synthetic,
        "live": live,
        "note": note,
    }[args.command](args)


if __name__ == "__main__":
    main()
