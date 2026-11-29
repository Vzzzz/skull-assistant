#!/usr/bin/env python3
"""T-063: compare identical dialog PCM across SoundCard block sizes and capture states.

Raw WAV files live only in /tmp. Playback is split into explicit commands so the owner
can report hearing separately from buffer-write and timing metrics.
"""
import argparse
import csv
import hashlib
import json
import re
import subprocess
import sys
import time
import wave
from pathlib import Path

import numpy as np
import redis
import soundcard as sc
from piper import PiperVoice

import soundcard_latency as base
import startup_audio as prior

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
RATE = 22050
PCM_DIR = Path("/tmp/skull-t063-dialog")
KINDS = ("short", "medium", "long")
BLOCKSIZES = (None, RATE // 20, RATE // 10, RATE//5)
DEFAULT_OUTPUT = ROOT / "research/bench/results/i15_dialog_2026-11-29.json"
VOICE = ROOT / "models/tts/ru_RU-dmitri-medium.onnx"
FX = ["pitch", "-300", "reverb", "30", "50", "100"]
PROMPTS = {
    "short": "Костян, скажи одним коротким предложением, что ты рядом",
    "medium": "Костян, расскажи примерно в пяти предложениях, как я спокойно разбираюсь с технической неполадкой шаг за шагом",
    "long": "Костян, составь подробный рассказ не менее чем из десяти предложений о том, как я тестирую звук в голосовом помощнике, отмечая каждый шаг как отдельную часть проверки",
}
CSV_FIELDS = (
    "timestamp", "phase", "kind", "blocksize", "player_latency_s", "rdp_latency_us",
    "rdp_configured_latency_us", "sink_input_buffer_us", "sink_input_sink_us", "pactl_sinks_s",
    "pactl_sink_inputs_s", "q_overrun_count", "q_underrun_count", "buffer_write_s", "capture_state",
    "mic_realtime_x", "pcm_sha256", "error",
)


def new_data():
    return {
        "task": "T-063",
        "created": base.stamp(),
        "rate": RATE,
        "environment": {},
        "initial": {},
        "replies": {},
        "pcm": {},
        "measurements": [],
        "long_run": None,
        "controls": [],
        "notes": [],
    }


def load_data(path):
    if not path.exists():
        raise SystemExit(f"run snapshot first: {path}")
    return json.loads(path.read_text(encoding="utf-8"))


def save(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    with path.with_suffix(".csv").open("w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=CSV_FIELDS)
        writer.writeheader()
        for m in data["measurements"]:
            row = {k: m.get(k) for k in CSV_FIELDS}
            row["blocksize"] = "None" if m.get("blocksize") is None else m["blocksize"]
            writer.writerow(row)


def initial_mute(data):
    return 1 if data["initial"].get("mute", {}).get("text") == "Mute: yes" else 0


def restore_mute(data):
    p = base.pactl("set-sink-mute", "@DEFAULT_SINK@", str(initial_mute(data)))
    if p["returncode"] != 0:
        raise RuntimeError(f"failed to restore mute: {p}")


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


def wait_reply(r, ids, ts):
    result = {"replies": [], "tts": [], "ambient": []}
    deadline = time.time() + 120
    while time.time() < deadline:
        events = r.xread(ids, block=500)
        if not events:
            if result["replies"] and any(x.get("phase") == "end" for x in result["tts"]):
                break
            continue
        for stream, items in events:
            name = stream.decode()
            for event_id, raw in items:
                ids[name] = event_id
                f = prior.fields(raw)
                if f.get("ts") and abs(float(f["ts"]) - ts) > 0.001:
                    continue
                if name == "events:reply":
                    result["replies"].append({"event_id": event_id.decode(), **f})
                elif name == "events:ambient":
                    result["ambient"].append({"event_id": event_id.decode(), **f})
                elif name == "events:tts":
                    result["tts"].append({"event_id": event_id.decode(), **f})
    return result


def generate(args):
    data = load_data(args.output)
    if data["replies"]:
        raise SystemExit("the three replies were already generated")
    if base.pactl("set-sink-mute", "@DEFAULT_SINK@", "1")["returncode"] != 0:
        raise SystemExit("cannot mute generation")
    r = redis.Redis()
    try:
        for kind in KINDS:
            ids = prior.stream_ids(r, ("events:reply", "events:tts", "events:ambient"))
            ts = time.time()
            published = {
                "text": PROMPTS[kind], "lang": "ru", "ts": f"{ts:.3f}", "trigger": "speech",
                "speaker": "owner", "spk_score": "0.62", "seg_s": "1.50", "pause_s": "0.85",
            }
            print(f"GENERATE {kind} (muted)", flush=True)
            event_id = r.xadd("events:transcript", published)
            result = wait_reply(r, ids, ts)
            sentences = [x["text"].strip() for x in result["replies"] if x.get("text", "").strip()]
            data["replies"][kind] = {
                "kind": kind,
                "prompt": PROMPTS[kind],
                "published_ts": ts,
                "event_id": event_id.decode(),
                "published": published,
                "finished_ts": time.time(),
                "generation_s": time.time() - ts,
                "sentence_count": len(sentences),
                "sentences": sentences,
                "text": "\n".join(sentences),
                "target_met": (1 <= len(sentences) <= 2) if kind == "short" else (4 <= len(sentences) <= 6) if kind == "medium" else len(sentences) >= 10,
                "events": result,
            }
            save(args.output, data)
            print(f"GENERATED {kind}: {len(sentences)} sentences", flush=True)
    finally:
        restore_mute(data)


def use_existing(args):
    from core.speech import for_speech

    data = load_data(args.output)
    source = Path(args.source)
    entry = json.loads(source.read_text(encoding="utf-8"))["log"][args.index]
    cleaned = for_speech(entry["reply"])
    sentences = [x.strip() for x in re.split(r"(?<=[.!?])\s+|\n+", cleaned) if x.strip()]
    if len(sentences) < 10:
        raise SystemExit(f"fallback has only {len(sentences)} sentences")
    current = data["replies"]["long"]
    current.update({
        "original_text": current.get("original_text", current["text"]),
        "original_sentence_count": current.get("original_sentence_count", current["sentence_count"]),
        "text": "\n".join(sentences),
        "sentences": sentences,
        "sentence_count": len(sentences),
        "target_met": True,
        "fallback_source": {"path": str(source), "log_index": args.index, "turn": entry["turn"], "prompt": entry["text"]},
    })
    previous_pcm = data["pcm"].pop("long", None)
    if previous_pcm:
        Path(previous_pcm["path"]).unlink(missing_ok=True)
    save(args.output, data)
    print(f"using fallback with {len(sentences)} sentences from {source}, index {args.index}")


def marker(kind):
    frequency = {"short": 500, "medium": 700, "long": 900}[kind]
    t = np.arange(round(RATE * 0.15), dtype=np.float64) / RATE
    fade = np.minimum(np.minimum(t / 0.01, (0.15 - t) / 0.01), 1.0)
    return (np.sin(2 * np.pi * frequency * t) * fade * 9000).astype(np.int16)


def synthesize(args):
    data = load_data(args.output)
    if set(data["replies"]) != set(KINDS):
        raise SystemExit("need exactly three generated replies")
    PCM_DIR.mkdir(parents=True, exist_ok=True)
    voice = PiperVoice.load(str(VOICE))
    try:
        for kind in KINDS:
            if kind in data["pcm"]:
                continue
            chunks = []
            synth_s = 0.0
            sox_s = 0.0
            for sentence in data["replies"][kind]["sentences"]:
                t0 = time.perf_counter()
                audio = np.concatenate([c.audio_int16_array for c in voice.synthesize(sentence)])
                synth_s += time.perf_counter() - t0
                t0 = time.perf_counter()
                out = subprocess.run([
                    "sox", "-t", "raw", "-r", str(RATE), "-e", "signed", "-b", "16", "-c", "1", "-",
                    "-t", "raw", "-r", str(RATE), "-e", "signed", "-b", "16", "-c", "1", "-", *FX,
                ], input=audio.tobytes(), capture_output=True, check=True).stdout
                sox_s += time.perf_counter() - t0
                chunks.append(np.frombuffer(out, dtype=np.int16))
            pcm = np.concatenate([marker(kind), *chunks])
            path = PCM_DIR / f"{kind}.wav"
            with wave.open(str(path), "wb") as w:
                w.setnchannels(1)
                w.setsampwidth(2)
                w.setframerate(RATE)
                w.writeframes(pcm.tobytes())
            info = base.run_cmd(("sox", "--i", str(path)))
            data["pcm"][kind] = {
                "path": str(path),
                "pcm_sha256": hashlib.sha256(pcm.tobytes()).hexdigest(),
                "samples": len(pcm),
                "duration_s": len(pcm) / RATE,
                "synth_s": round(synth_s, 6),
                "sox_s": round(sox_s, 6),
                "sox_info": info,
                "marker_hz": {"short": 500, "medium": 700, "long": 900}[kind],
            }
            save(args.output, data)
            print(f"SYNTHESIZED {kind}: {len(pcm) / RATE:.2f} s", flush=True)
    except Exception:
        for path in PCM_DIR.glob("*.wav"):
            path.unlink()
        raise


def load_pcm(path):
    with wave.open(str(path), "rb") as w:
        if (w.getframerate(), w.getnchannels(), w.getsampwidth()) != (RATE, 1, 2):
            raise RuntimeError(f"unexpected WAV: {path}")
        pcm = np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16)
    return pcm.astype(np.float32) / 32768.0, hashlib.sha256(pcm.tobytes()).hexdigest()


def matrix(args):
    data = load_data(args.output)
    if set(data["pcm"]) != set(KINDS):
        raise SystemExit("need short/medium/long PCM")
    expected = "inactive" if args.phase == "B" else "active"
    if base.capture_state() != expected:
        raise SystemExit(f"phase {args.phase}: expected skull-capture={expected}")
    audio = {kind: load_pcm(data["pcm"][kind]["path"]) for kind in KINDS}
    for blocksize in BLOCKSIZES:
        close_s = None
        results = []
        try:
            close_start = time.perf_counter()
            with sc.default_speaker().player(samplerate=RATE, channels=1, blocksize=blocksize) as player:
                for kind in KINDS:
                    pcm, digest = audio[kind]
                    offset = base.log_offset()
                    result = {
                        "timestamp": base.stamp(),
                        "phase": args.phase,
                        "kind": kind,
                        "blocksize": blocksize,
                        "capture_state": base.capture_state(),
                        "mic_realtime_x": base.mic_realtime(),
                        "pcm_sha256": digest,
                        "error": None,
                    }
                    print(f"PLAY phase={args.phase} blocksize={blocksize} kind={kind}", flush=True)
                    try:
                        t0 = time.perf_counter()
                        player.play(pcm)
                        result["buffer_write_s"] = round(time.perf_counter() - t0, 6)
                        result["player_latency_s"] = player.latency
                        sinks = base.pactl("list", "sinks")
                        inputs = base.pactl("list", "sink-inputs")
                        result["rdp_latency_us"], result["rdp_configured_latency_us"] = base.sink_latencies(sinks["text"])
                        result["pactl_sinks_s"] = sinks["seconds"]
                        result["pactl_sink_inputs_s"] = inputs["seconds"]
                        result["sink_inputs"] = base.sink_input_summaries(inputs["text"])
                        own = [x for x in result["sink_inputs"] if x["application"] == "dialog_audio.py"]
                        selected = own[0] if own else (result["sink_inputs"][0] if result["sink_inputs"] else {})
                        result["sink_input_buffer_us"] = selected.get("buffer_latency_us")
                        result["sink_input_sink_us"] = selected.get("sink_latency_us")
                    except Exception as e:
                        result["error"] = f"{type(e).__name__}: {e}"
                    result["q"] = base.q_events(offset)
                    result["q_overrun_count"] = result["q"]["overrun_count"]
                    result["q_underrun_count"] = result["q"]["underrun_count"]
                    results.append(result)
                    data["measurements"].append(result)
                    save(args.output, data)
                    time.sleep(1.0)
            close_s = time.perf_counter() - close_start
        except Exception as e:
            print(f"matrix phase={args.phase} blocksize={blocksize}: {type(e).__name__}: {e}", flush=True)
        for result in results:
            result["close_s"] = round(close_s, 6) if close_s is not None else None
        save(args.output, data)


def longrun(args):
    data = load_data(args.output)
    if data["long_run"] is not None:
        raise SystemExit("long run already recorded")
    audio, digest = load_pcm(data["pcm"]["long"]["path"])
    chunk = RATE // 5
    record = {
        "started_at": base.stamp(),
        "started_ts": time.time(),
        "requested_s": args.seconds,
        "blocksize": None,
        "pcm_sha256": digest,
        "samples": [],
        "chunks": 0,
        "degradation": None,
        "error": None,
    }
    data["long_run"] = record
    save(args.output, data)
    offset = base.log_offset()
    total_offset = offset
    pos = 0
    next_probe = 0.0
    try:
        with sc.default_speaker().player(samplerate=RATE, channels=1, blocksize=None) as player:
            while time.time() - record["started_ts"] < args.seconds:
                player.play(audio[pos:pos + chunk])
                record["chunks"] += 1
                pos = (pos + chunk) % len(audio)
                now = time.time() - record["started_ts"]
                if now < next_probe:
                    continue
                next_probe = now + 5.0
                sinks = base.pactl("list", "sinks")
                q = base.q_events(offset)
                offset = base.log_offset()
                sample = {
                    "elapsed_s": round(now, 3),
                    "timestamp": base.stamp(),
                    "player_latency_s": player.latency,
                    "pactl_sinks_s": sinks["seconds"],
                    "pactl_timed_out": sinks["timed_out"],
                    "q_overrun_count": q["overrun_count"],
                    "q_underrun_count": q["underrun_count"],
                    "chunks": record["chunks"],
                }
                record["samples"].append(sample)
                save(args.output, data)
                if sinks["timed_out"] or q["overrun_count"] or q["underrun_count"]:
                    record["degradation"] = sample
                    print(f"LONG RUN DEGRADATION at {now:.1f} s; stop adding PCM", flush=True)
                    break
                if round(now) % 30 < 5:
                    print(f"LONG RUN {now:.0f}/{args.seconds} s", flush=True)
    except Exception as e:
        record["error"] = f"{type(e).__name__}: {e}"
        record["degradation"] = record["degradation"] or {"error": record["error"]}
    record["finished_at"] = base.stamp()
    record["wall_s"] = time.time() - record["started_ts"]
    record["q_total"] = base.q_events(total_offset)
    save(args.output, data)
    print(json.dumps({k: v for k, v in record.items() if k != "samples"}, ensure_ascii=False, indent=2))


def control(args):
    data = load_data(args.output)
    if data["controls"]:
        raise SystemExit("pacat control already recorded")
    path = data["pcm"]["short"]["path"]
    record = {
        "timestamp": base.stamp(),
        "command": ["pacat", "--playback", "--latency-msec=100", path],
        "pcm_sha256": data["pcm"]["short"]["pcm_sha256"],
    }
    offset = base.log_offset()
    t0 = time.perf_counter()
    p = None
    try:
        print("PLAY pacat control", flush=True)
        p = subprocess.Popen(record["command"], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        time.sleep(0.1)
        record["sinks"] = base.pactl("list", "sinks")
        record["sink_inputs_raw"] = base.pactl("list", "sink-inputs")
        out, err = p.communicate(timeout=15)
        record["returncode"] = p.returncode
        record["stdout"] = out.decode(errors="replace")
        record["stderr"] = err.decode(errors="replace")
    except Exception as e:
        record["error"] = f"{type(e).__name__}: {e}"
        if p is not None and p.poll() is None:
            p.kill()
            p.wait()
    record["wall_s"] = round(time.perf_counter() - t0, 6)
    record["q"] = base.q_events(offset)
    data["controls"].append(record)
    save(args.output, data)
    print(json.dumps(record, ensure_ascii=False, indent=2))


def note(args):
    data = load_data(args.output)
    data["notes"].append({"timestamp": base.stamp(), "phase": args.phase, "kind": args.kind, "text": args.text})
    save(args.output, data)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("snapshot")
    sub.add_parser("generate")
    existing = sub.add_parser("use-existing")
    existing.add_argument("--source", required=True)
    existing.add_argument("--index", type=int, required=True)
    sub.add_parser("synthesize")
    matrix_cmd = sub.add_parser("matrix")
    matrix_cmd.add_argument("--phase", choices=("A", "B", "C", "C_repeat"), required=True)
    long_cmd = sub.add_parser("longrun")
    long_cmd.add_argument("--seconds", type=int, default=600)
    sub.add_parser("control")
    nt = sub.add_parser("note")
    nt.add_argument("--phase", required=True)
    nt.add_argument("--kind", default="owner_hearing")
    nt.add_argument("--text", required=True)
    args = parser.parse_args()
    {
        "snapshot": snapshot,
        "generate": generate,
        "use-existing": use_existing,
        "synthesize": synthesize,
        "matrix": matrix,
        "longrun": longrun,
        "control": control,
        "note": note,
    }[args.command](args)


if __name__ == "__main__":
    main()
