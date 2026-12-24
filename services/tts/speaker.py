"""tts: events:reply -> speech, sentence by sentence (T-003).

main loop (events:reply) -> text queue -> synth thread (Piper into memory, no files) -> PCM queue -> player thread
(soundcard on PulseAudio; PortAudio/sounddevice sees no devices under WSLg). The next sentence is synthesized while
the previous one plays. tts:speaking is set on the first chunk in the player, renewed by an independent heartbeat while
play() is blocked, and cleared when nothing is queued, nothing is being synthesized and the estimated buffer end plus
TAIL_S has passed. Text arrives already in speech form (brain applies core/speech.for_speech per sentence). The skull's
timbre (sox pitch/reverb, as before T-003) is applied per sentence through a pipe on raw PCM, no files; FX = [] turns it
off (preset from research/tts/fx.py — later). Ambient (T-038 stage 2b): the expected end of each reply's playback goes to
tts:end (core/ambient.py counts the ENGAGED window from it). first_audio and end follow returned PulseAudio writes and
include player.latency where relevant; they are not independent acoustic markers.
Mode switch (T-046, U-003): from events:mode {phase: begin} to done / failed a quiet loop «the skull is thinking»
(manifest params.sfx.transition) goes through the same player in 0.1-s pieces, one queued ahead, so it stops soon
after `done`; tts:speaking is up while it plays (the VAD must not take the clicks for speech). When brain asked for the
switch and a line follows it (the deferred answer, «Ну, думаю…», «Всё, я обратно.»), brain sets tts:sfx_hold: the loop
then plays on past `done` until the first sentence of that line is synthesized — no silence while model B prefills
(owner, T-046 gate: «пауза между окончанием щелчков и началом реплики слишком заметная»); SFX_HOLD_MAX_S at most.
Checking in the net (T-051): events:net begin -> the modem handshake loop (params.sfx.net), done -> off; same player
and pieces, no hold (the answer by the excerpts follows the model's prefill).
"""
import queue
import subprocess
import threading
import time
import wave
from pathlib import Path

import numpy as np
import redis
import soundcard as sc
import yaml
from piper import PiperVoice

r = redis.Redis(socket_timeout=None)
VOICE = "/home/valeriy/skull-assistant/models/tts/ru_RU-dmitri-medium.onnx"
voice = PiperVoice.load(VOICE)
RATE = voice.config.sample_rate
FX = ["pitch", "-300", "reverb", "30", "50", "100"]   # the voice before T-003 (sox on files)
BLOCK = RATE // 5                                    # 0.2-s pieces for the player
SOX_TIMEOUT_S = 60                                   # one sentence; subprocess.run kills and waits on timeout
SPEAKING_TTL_S = 3       # tts:speaking expires unless the player renews it: a stopped / crashed TTS must not leave the
                         # whole stand deaf (2026-10-29: the flag stayed set after `systemctl stop`, every phrase dropped)
TAIL_S = 1.0                                         # tts:speaking after the sound: the echo is not a new phrase
                                                     # (0.5 let «…что хочешь» through as a new segment, 2в music)

ROOT = Path(__file__).resolve().parents[2]
SFX = (yaml.safe_load(Path(__file__).with_name("manifest.yaml").read_text(encoding="utf-8")).get("params") or {}).get("sfx", {})
sfx_on = threading.Event()   # set between events:mode begin and done / failed (or the first sentence after, if held)
sfx_held = threading.Event() # past `done`, waiting for the line brain promised (tts:sfx_hold)
SFX_HOLD = "tts:sfx_hold"    # Redis, set by services/brain/responder.py for a switch a line follows
SFX_HOLD_MAX_S = 30          # the line never came (brain failed): stop anyway
SFX_BLOCK = RATE // 10       # 0.1-s pieces of the loop (0.2 s, two queued: the sound ran ~1.5 s past `done`)

texts = queue.Queue(maxsize=64)  # (reply_id, seq, text, ts); full input applies backpressure to the bus reader
pcm = queue.Queue(maxsize=50)    # (reply_id, seq, float32 mono chunk, ts); 50 x 0.2 s at most
pending = 0                  # text/sentinel entries queued by the main loop and not yet processed by synth
lock = threading.Lock()
pcm_lock = threading.Lock()  # one check/insert order for speech and SFX producers
sfx_lock = threading.Lock()  # current mode/net sound selection
player_failed = threading.Event()
player_error = None


def fx(audio):
    """sox on raw int16 mono through stdin/stdout; returns (int16 array, seconds spent)."""
    t0 = time.perf_counter()
    out = subprocess.run(["sox", "-t", "raw", "-r", str(RATE), "-e", "signed", "-b", "16", "-c", "1", "-",
                          "-t", "raw", "-r", str(RATE), "-e", "signed", "-b", "16", "-c", "1", "-", *FX],
                         input=audio.tobytes(), capture_output=True, check=True, timeout=SOX_TIMEOUT_S).stdout
    return np.frombuffer(out, dtype=np.int16), time.perf_counter() - t0


def put_pcm(item):
    with pcm_lock:
        pcm.put(item)


def synth():
    global pending
    while True:
        reply_id, seq, text, ts = texts.get()
        try:
            if text is None:        # end of a reply: passes the player in order, after its last chunk
                put_pcm((reply_id, seq, None, ts))
                continue
            t0 = time.perf_counter()
            audio = np.concatenate([c.audio_int16_array for c in voice.synthesize(text)])
            print(f"tts: synth {(time.perf_counter() - t0) * 1000:.0f} ms for {len(audio) / RATE:.1f} s (#{seq})", flush=True)
            if FX:
                audio, fx_s = fx(audio)
                print(f"tts: sox {fx_s * 1000:.0f} ms for {len(audio) / RATE:.1f} s (#{seq})", flush=True)
            audio = audio.astype(np.float32) / 32768.0
            if sfx_held.is_set():   # the promised line is ready: only its own transition gives way to it
                sfx_held.clear()
                with sfx_lock:
                    transition_playing = sfx_cur["audio"] is sfx
                if transition_playing:
                    sfx_on.clear()
                    print(f"tts: transition sound off (reply {reply_id})", flush=True)
            for i in range(0, len(audio), BLOCK):
                put_pcm((reply_id, seq, audio[i:i + BLOCK], ts))
        except Exception as e:      # one bad sentence must not stop the voice
            print(f"tts: synth failed on {text[:40]!r}: {e}", flush=True)
        finally:
            with lock:
                pending -= 1


def tts_event(reply_id, phase, t, ts):
    """events:tts after the PulseAudio write returned; end estimates the remaining buffer, not an acoustic marker.

    ts is the turn's ts copied by brain (the console links the latency chain by it; T-058).
    """
    r.xadd("events:tts", {"reply_id": reply_id, "phase": phase, "t": f"{t:.3f}", "ts": f"{ts:.3f}" if ts else ""},
           maxlen=1000, approximate=True)


def speaking_heartbeat(stop_event):
    while not stop_event.wait(SPEAKING_TTL_S / 3):
        r.expire('tts:speaking', SPEAKING_TTL_S)


def check_player():
    """A dead player is fatal: systemd must restart TTS instead of consuming replies without sound."""
    if player_failed.is_set():
        print(f"tts: player failed, requesting process restart: {player_error}", flush=True)
        r.delete('tts:speaking')
        raise SystemExit(1)


def play():
    global player_error
    speaking, first, last, until = False, set(), None, 0.0   # until: estimated end of the PulseAudio buffer
    heartbeat_stop = threading.Event()
    heartbeat = threading.Thread(target=speaking_heartbeat, args=(heartbeat_stop,), daemon=True)
    heartbeat.start()
    try:
        with sc.default_speaker().player(samplerate=RATE, channels=1) as player:
            while True:
                try:
                    reply_id, seq, audio, ts = pcm.get(timeout=0.05)
                except queue.Empty:
                    with lock:
                        idle = pending == 0 and pcm.empty()
                    if speaking and idle and time.time() >= until + TAIL_S:
                        r.delete('tts:speaking')
                        speaking = False
                        print(f"tts: quiet after {last}", flush=True)   # inside a reply this is an audible gap
                    elif speaking:
                        r.expire('tts:speaking', SPEAKING_TTL_S)
                    continue
                if audio is None:       # the last write returned; the sentinel keeps the remaining player buffer
                    end = max(until, time.time())
                    r.hset('tts:end', reply_id, f"{end:.3f}")
                    r.expire('tts:end', 3600)
                    if reply_id != "sfx":   # T-058: the console's latency chain (first write / estimated end)
                        tts_event(reply_id, "end", end, ts)
                    continue
                is_first = reply_id not in first
                if not is_first and reply_id != "sfx" and time.time() - until > 0.03:
                    print(f"tts: gap {(time.time() - until) * 1000:.0f} ms before {reply_id} #{seq} "
                          f"(chunk {len(audio) / RATE:.2f} s, queued {pcm.qsize()})", flush=True)
                r.set('tts:speaking', 1, ex=SPEAKING_TTL_S)
                speaking = True
                player.play(audio)      # returns after the PulseAudio write, not after the chunk has been heard
                written_at = time.time()
                until = written_at + max(0.0, float(player.latency))
                if is_first:
                    first.add(reply_id)
                    if ts:
                        print(f"tts: first audio +{written_at - ts:.2f}s", flush=True)
                    if reply_id != "sfx":
                        tts_event(reply_id, "first_audio", written_at, ts)
                last = f"{reply_id} #{seq}"
    except Exception as e:
        player_error = e
        player_failed.set()
        raise
    finally:
        heartbeat_stop.set()
        heartbeat.join()


def load_sfx(path):
    """16-bit mono wav at the voice's rate -> float32, or None (no sound, the switch is silent)."""
    try:
        with wave.open(str(ROOT / path)) as w:
            if w.getframerate() != RATE or w.getnchannels() != 1 or w.getsampwidth() != 2:
                print(f"tts: {path}: want {RATE} Hz mono 16-bit, the switch stays silent", flush=True)
                return None
            return np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16).astype(np.float32) / 32768.0
    except (OSError, wave.Error) as e:
        print(f"tts: {path}: {e}, the switch stays silent", flush=True)
        return None


sfx_cur = {"audio": None}    # the loop playing now: the transition clicks or the modem (T-051)
sfx_transition = {"id": None}


def take_sfx_hold(request_id):
    """Consume only the hold belonging to this transition; a newer request's value stays untouched."""
    return bool(r.eval(
        "if redis.call('get', KEYS[1]) == ARGV[1] then return redis.call('del', KEYS[1]) else return 0 end",
        1, SFX_HOLD, request_id,
    ))


def expire_sfx_hold(now):
    global held_since
    if not sfx_held.is_set() or now - held_since <= SFX_HOLD_MAX_S:
        return
    sfx_held.clear()
    with sfx_lock:
        transition_playing = sfx_cur["audio"] is sfx
        if transition_playing:
            sfx_on.clear()
    if transition_playing:
        print("tts: transition sound off (no line after the switch)", flush=True)


def on_mode_event(fields):
    global held_since
    phase = fields.get(b'phase', b'').decode()
    request_id = fields.get(b'id', b'').decode()
    if phase == "begin":
        sfx_transition["id"] = request_id
        if sfx is not None:
            with sfx_lock:
                sfx_cur["audio"] = sfx
                sfx_on.set()
            print(f"tts: transition sound on ({fields.get(b'from', b'').decode()}->{fields.get(b'to', b'').decode()})",
                  flush=True)
    elif phase in ("done", "failed", "noop"):
        if request_id != sfx_transition["id"] or not sfx_on.is_set():
            return
        with sfx_lock:
            if sfx_cur["audio"] is not sfx:
                return
            if take_sfx_hold(request_id):
                sfx_held.set()
                held_since = time.time()
                print(f"tts: transition {phase}, sound held until the line", flush=True)
            elif not sfx_held.is_set():
                sfx_on.clear()
                print(f"tts: transition sound off ({phase})", flush=True)


def sfx_loop():
    """While sfx_on: keep the player fed with the current loop, one BLOCK at a time, never more than two queued."""
    pos, playing = 0, None
    while True:
        sfx_on.wait()
        while sfx_on.is_set():
            with sfx_lock:
                audio = sfx_cur["audio"]
            if audio is None:
                time.sleep(0.02); continue
            if audio is not playing:                         # another sound: start it from the top
                playing, pos = audio, 0
                tiled = np.concatenate([audio, audio[:SFX_BLOCK]])   # a block may run over the end of the loop
            queued = False
            with pcm_lock:
                if pcm.empty():                              # speech cannot insert itself between check and put
                    with sfx_lock:
                        current = sfx_on.is_set() and sfx_cur["audio"] is audio
                    if not current:
                        continue
                    pcm.put(("sfx", 0, tiled[pos:pos + SFX_BLOCK], None))
                    pos = (pos + SFX_BLOCK) % len(audio)
                    queued = True
            if not queued:
                time.sleep(0.02)


threading.Thread(target=synth, daemon=True).start()
threading.Thread(target=play, daemon=True).start()
sfx = load_sfx(SFX["transition"]) if SFX.get("transition") else None
sfx_net = load_sfx(SFX["net"]) if SFX.get("net") else None
if sfx is not None or sfx_net is not None:
    threading.Thread(target=sfx_loop, daemon=True).start()

last_ev, last_mode, last_net = '$', '$', '$'
held_since = 0.0
print(f"speaker: dmitri ready ({RATE} Hz), transition sound {'on' if sfx is not None else 'off'}, waiting for replies...",
      flush=True)
while True:
    check_player()
    ev = r.xread({'events:reply': last_ev, 'events:mode': last_mode, 'events:net': last_net}, count=10, block=1000)
    check_player()
    expire_sfx_hold(time.time())
    if not ev:
        continue
    for stream, items in ev:
        if stream == b'events:net':
            for last_net, f in items:
                phase = f.get(b'phase', b'').decode()
                if phase == "begin" and sfx_net is not None:
                    with sfx_lock:
                        sfx_cur["audio"] = sfx_net
                        sfx_on.set()
                    print("tts: net sound on", flush=True)
                elif phase == "done":
                    with sfx_lock:
                        net_playing = sfx_cur["audio"] is sfx_net and sfx_on.is_set()
                        if net_playing:
                            sfx_on.clear()
                    if net_playing:
                        print(f"tts: net sound off ({f.get(b'n', b'?').decode()} results)", flush=True)
        if stream == b'events:mode':
            for last_mode, f in items:
                on_mode_event(f)
    for ev_id, fields in next((items for stream, items in ev if stream == b'events:reply'), []):
        last_ev = ev_id
        text = fields[b'text'].decode().strip()
        reply_id = fields.get(b'reply_id', ev_id).decode()   # a message without reply_id is a reply of its own
        seq = int(fields.get(b'seq', b'0'))
        ts = float(fields[b'ts']) if b'ts' in fields else None
        if text:                     # the final message may be empty: it only closes the reply
            print(f"speaker: [{reply_id} #{seq}] {text[:60]}", flush=True)
            with lock:
                pending += 1
            texts.put((reply_id, seq, text, ts))
        if fields.get(b'final') == b'1' or b'reply_id' not in fields:
            with lock:
                pending += 1
            texts.put((reply_id, seq, None, ts))
