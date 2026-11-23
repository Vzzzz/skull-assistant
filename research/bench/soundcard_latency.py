#!/usr/bin/env python3
"""T-062: compare SoundCard block sizes and the RDP microphone path.

Playback happens only with --play. The duration of player.play() is the buffer-write
 time, not the time at which the signal is heard. The same existing WAV is used for
SoundCard and for the pacat control.
"""
import argparse
import csv
import json
import platform
import re
import subprocess
import time
import wave
from datetime import datetime
from importlib.metadata import version
from pathlib import Path

import numpy as np
import soundcard as sc

ROOT = Path(__file__).resolve().parents[2]
RATE = 22050
WAV = ROOT / "services/tts/sfx/thinking.wav"
LOG = Path("/mnt/wslg/pulseaudio.log")
BLOCKSIZES = (None, RATE // 20, RATE // 10, RATE // 5)
PACTL_TIMEOUT_S = 3
PAUSE_S = 1.0
CSV_FIELDS = (
    "timestamp", "phase", "audible", "blocksize", "player_latency_before_s", "player_latency_s",
    "rdp_latency_us", "rdp_configured_latency_us", "sink_input_buffer_us", "sink_input_sink_us",
    "pactl_sinks_s", "pactl_sink_inputs_s", "q_overrun_count", "q_underrun_count",
    "buffer_write_s", "close_s", "capture_state", "mic_realtime_x", "error",
)


def stamp():
    return datetime.now().astimezone().isoformat()


def run_cmd(args, timeout=PACTL_TIMEOUT_S, encoding="utf-8", cwd=None):
    t0 = time.perf_counter()
    try:
        p = subprocess.run(args, capture_output=True, timeout=timeout, cwd=cwd)
        raw = p.stdout + p.stderr
        return {
            "seconds": round(time.perf_counter() - t0, 6),
            "returncode": p.returncode,
            "timed_out": False,
            "text": raw.decode(encoding, errors="replace").strip(),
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


def endpoints():
    return {
        "soundcard_version": version("soundcard"),
        "default_speaker": sc.default_speaker().name,
        "default_microphone": sc.default_microphone().name,
        "speakers": [x.name for x in sc.all_speakers()],
        "microphones": [x.name for x in sc.all_microphones()],
    }


def buffer_source():
    path = Path(sc.__file__).resolve()
    lines = path.read_text(encoding="utf-8").splitlines()
    return [x.strip() for x in lines if "bufattr.fragsize" in x or "bufattr.tlength" in x]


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


def sink_input_summaries(text):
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
        result.append({
            "id": string(r"^Sink Input #(\d+)"),
            "buffer_latency_us": number(r"Buffer Latency:\s*(\d+) usec"),
            "sink_latency_us": number(r"Sink Latency:\s*(\d+) usec"),
            "corked": string(r"Corked:\s*(\S+)"),
            "application": string(r"application\.name\s*=\s*\"([^\"]+)\""),
            "rate": number(r"format\.rate\s*=\s*\"(\d+)\""),
            "channels": number(r"format\.channels\s*=\s*\"(\d+)\""),
            "raw": block,
        })
    return result


def load_audio():
    with wave.open(str(WAV), "rb") as w:
        if (w.getframerate(), w.getnchannels(), w.getsampwidth()) != (RATE, 1, 2):
            raise RuntimeError(f"unexpected WAV format: {w.getparams()}")
        pcm = w.readframes(w.getnframes())
    return np.frombuffer(pcm, dtype=np.int16).astype(np.float32) / 32768.0


def output_csv(path, measurements):
    with path.open("w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=CSV_FIELDS)
        writer.writeheader()
        for m in measurements:
            row = {k: m.get(k) for k in CSV_FIELDS}
            row["audible"] = int(bool(m["audible"]))
            row["blocksize"] = "None" if m["blocksize"] is None else m["blocksize"]
            writer.writerow(row)


def save(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    output_csv(path.with_suffix(".csv"), data["measurements"])


def new_data():
    return {
        "task": "T-062",
        "created": stamp(),
        "rate": RATE,
        "wav": str(WAV.relative_to(ROOT)),
        "blocksize_variants": list(BLOCKSIZES),
        "environment": {},
        "initial": {},
        "measurements": [],
        "controls": [],
        "notes": [],
    }


def load_data(path):
    if not path.exists():
        raise SystemExit(f"run snapshot first: {path}")
    return json.loads(path.read_text(encoding="utf-8"))


def environment():
    wsl = run_cmd(("/mnt/c/Windows/System32/wsl.exe", "--version"), encoding="utf-16le")
    windows = run_cmd(("/mnt/c/Windows/System32/cmd.exe", "/c", "ver"), encoding="cp866")
    devices = run_cmd((
        "/mnt/c/Windows/System32/WindowsPowerShell/v1.0/powershell.exe", "-NoProfile", "-Command",
        "[Console]::OutputEncoding=[System.Text.Encoding]::UTF8; "
        "Get-CimInstance Win32_SoundDevice | Select-Object Name,Status | ConvertTo-Json -Compress",
    ))
    return {
        **endpoints(),
        "python": platform.python_version(),
        "kernel": platform.release(),
        "wsl": wsl,
        "windows": windows,
        "windows_audio_devices": devices,
        "wslg_versions": Path("/mnt/wslg/versions.txt").read_text(encoding="utf-8"),
        "os_release": Path("/etc/os-release").read_text(encoding="utf-8"),
        "soundcard_buffer_source": buffer_source(),
    }


def snapshot(args):
    if args.output.exists():
        raise SystemExit(f"refusing to overwrite existing results: {args.output}")
    data = new_data()
    data["environment"] = environment()
    data["initial"] = {
        "timestamp": stamp(),
        "capture_state": capture_state(),
        "mode": mode_status(),
        "mute": pactl("get-sink-mute", "@DEFAULT_SINK@"),
        "pactl_info": pactl("info"),
        "sinks_short": pactl("list", "short", "sinks"),
        "sinks": pactl("list", "sinks"),
        "sink_inputs": pactl("list", "sink-inputs"),
        "mic_realtime_x": mic_realtime(),
        "pulse_log_tail": LOG.read_text(encoding="utf-8", errors="replace").splitlines()[-200:],
    }
    save(args.output, data)
    print(json.dumps(data["initial"], ensure_ascii=False, indent=2))


def measure_variant(phase, blocksize, audible, audio):
    result = {
        "timestamp": stamp(),
        "phase": phase,
        "audible": audible,
        "blocksize": blocksize,
        "capture_state": capture_state(),
        "mic_realtime_x": mic_realtime(),
        "error": None,
    }
    offset = log_offset()
    close_s = None
    try:
        close_start = time.perf_counter()
        with sc.default_speaker().player(samplerate=RATE, channels=1, blocksize=blocksize) as player:
            result["player_latency_before_s"] = player.latency
            if audible:
                print(f"PLAY phase={phase} blocksize={blocksize}", flush=True)
                t0 = time.perf_counter()
                player.play(audio)
                result["buffer_write_s"] = round(time.perf_counter() - t0, 6)
            result["player_latency_s"] = player.latency
            sinks = pactl("list", "sinks")
            inputs = pactl("list", "sink-inputs")
        close_s = time.perf_counter() - close_start
        result["rdp_latency_us"], result["rdp_configured_latency_us"] = sink_latencies(sinks["text"])
        result["pactl_sinks_s"] = sinks["seconds"]
        result["pactl_sink_inputs_s"] = inputs["seconds"]
        result["pactl_sinks_detail"] = sinks
        result["pactl_sink_inputs_detail"] = inputs
        result["sink_inputs"] = sink_input_summaries(inputs["text"])
        own = [x for x in result["sink_inputs"] if x["application"] == "soundcard_latency.py"]
        selected = own[0] if own else (result["sink_inputs"][0] if result["sink_inputs"] else {})
        result["sink_input_buffer_us"] = selected.get("buffer_latency_us")
        result["sink_input_sink_us"] = selected.get("sink_latency_us")
    except Exception as e:
        result["error"] = f"{type(e).__name__}: {e}"
    result["close_s"] = round(close_s, 6) if close_s is not None else None
    result["q"] = q_events(offset)
    result["q_overrun_count"] = result["q"]["overrun_count"]
    result["q_underrun_count"] = result["q"]["underrun_count"]
    if audible:
        time.sleep(PAUSE_S)
    return result


def run_series(args):
    data = load_data(args.output)
    if any(x["phase"] == args.phase and x["audible"] == args.play for x in data["measurements"]):
        raise SystemExit(f"phase already recorded: {args.phase}, audible={args.play}")
    audio = load_audio() if args.play else None
    for blocksize in BLOCKSIZES:
        result = measure_variant(args.phase, blocksize, args.play, audio)
        data["measurements"].append(result)
        save(args.output, data)
        print(json.dumps({k: v for k, v in result.items() if k not in ("pactl_sinks_detail", "pactl_sink_inputs_detail", "sink_inputs", "q")}, ensure_ascii=False))


def control(args):
    data = load_data(args.output)
    if data["controls"]:
        raise SystemExit("pacat control already recorded")
    if not args.play:
        raise SystemExit("control requires --play")
    record = {"timestamp": stamp(), "command": ["pacat", "--playback", "--latency-msec=100", str(WAV)]}
    offset = log_offset()
    t0 = time.perf_counter()
    p = None
    try:
        p = subprocess.Popen(record["command"], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        time.sleep(0.3)
        record["sinks"] = pactl("list", "sinks")
        record["sink_inputs_raw"] = pactl("list", "sink-inputs")
        out, err = p.communicate(timeout=15)
        record["returncode"] = p.returncode
        record["stdout"] = out.decode(errors="replace")
        record["stderr"] = err.decode(errors="replace")
    except Exception as e:
        record["error"] = f"{type(e).__name__}: {e}"
        if p is not None:
            p.kill()
            p.wait()
    record["wall_s"] = round(time.perf_counter() - t0, 6)
    record["q"] = q_events(offset)
    data["controls"].append(record)
    save(args.output, data)
    print(json.dumps(record, ensure_ascii=False, indent=2))


def note(args):
    data = load_data(args.output)
    data["notes"].append({"timestamp": stamp(), "phase": args.phase, "kind": args.kind, "text": args.text})
    save(args.output, data)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=ROOT / "research/bench/results/i15_soundcard_2026-11-23.json")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("info")
    sub.add_parser("snapshot")
    run = sub.add_parser("run")
    run.add_argument("--phase", required=True)
    run.add_argument("--play", action="store_true")
    ctl = sub.add_parser("control")
    ctl.add_argument("--play", action="store_true")
    nt = sub.add_parser("note")
    nt.add_argument("--phase", required=True)
    nt.add_argument("--kind", default="owner_hearing")
    nt.add_argument("--text", required=True)
    args = parser.parse_args()
    if args.command == "info":
        print(json.dumps(endpoints(), ensure_ascii=False, indent=2))
    elif args.command == "snapshot":
        snapshot(args)
    elif args.command == "run":
        run_series(args)
    elif args.command == "control":
        control(args)
    elif args.command == "note":
        note(args)


if __name__ == "__main__":
    main()
