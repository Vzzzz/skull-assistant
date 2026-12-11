"""Microphone capture with a 10-s rolling rate and diagnostic zero/gap counters.

Zero blocks are candidates for inspection, not proof of a PulseAudio source hole.
The audio:mic fields are unchanged. Redis timeouts prevent an indefinitely blocked xadd.
"""
from collections import deque
import time

import numpy as np
import redis
import soundcard as sc

r = redis.Redis(socket_connect_timeout=2.0, socket_timeout=2.0)
RATE, CHUNK = 16000, 480              # 30-ms frames
STREAM, MAXLEN = 'audio:mic', 2000    # ring buffer, about 60 s
ROLLING_S = 10.0
FRAME_S = CHUNK / RATE
mic = sc.default_microphone()

n, t0 = 0, time.time()
recent = deque()
zero_chunks = zero_run = max_zero_run = pauses = 0
max_gap_s = 0.0
last_done = None
with mic.recorder(samplerate=RATE, channels=1) as rec:
    print(f"capture: {mic.name} -> {STREAM}")
    while True:
        data = rec.record(numframes=CHUNK)
        pcm = (data[:, 0] * 32767).astype(np.int16).tobytes()
        r.xadd(STREAM, {'pcm': pcm, 'rate': RATE}, maxlen=MAXLEN, approximate=True)
        n += 1
        done = time.time()
        recent.append((done, FRAME_S))
        window_start = max(t0, done - ROLLING_S)
        while recent and recent[0][0] < window_start:
            recent.popleft()
        is_zero = not np.any(data)
        zero_chunks += int(is_zero)
        zero_run = zero_run + 1 if is_zero else 0
        max_zero_run = max(max_zero_run, zero_run)
        if last_done is not None:
            gap = done - last_done
            max_gap_s = max(max_gap_s, gap)
            pauses += int(gap > 2 * FRAME_S)
        last_done = done
        if n % 100 == 0:
            realtime = sum(duration for _, duration in recent) / max(1e-9, done - window_start)
            print(f"{n} frames, {realtime:.2f}x realtime (10s), zero={zero_chunks}, zero_run={zero_run}, "
                  f"max_zero_run={max_zero_run}, pauses={pauses}, max_gap_s={max_gap_s:.3f}")
