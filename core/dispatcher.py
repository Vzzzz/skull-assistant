"""Mode dispatcher (D-030, T-044): a thin layer over systemd user units, llama-server slots and Redis.

The manifests (core.manifests, validated at start) say which service is resident in which mode and how it freezes /
thaws; this process only applies them:
  - state in Redis: mode:current (A by default), mode:transition (while a switch runs, TTL), mode:slot:<mode>
    (the slot file saved when leaving that mode and the dialog:history hash it was saved at);
  - commands: stream cmd:mode {mode, reason, id}; events: stream events:mode {id, from, to, phase, service, t_ms, dt_ms}
    for every phase (brain, TTS masking U-003 and the bench read them);
  - switch X -> Y: (a) freeze every service resident in X and evacuated in Y, plus every service whose model differs
    between X and Y (manifest `modes`, e.g. brain), GPU holders (`cuda_context`) first: `slot-save-kill` = POST
    /slots/0?action=save (file <mode>-<history hash>) + systemctl stop, `kill` = stop; (b) mode:current = Y;
    (c) thaw every service resident in Y that is not running: start, wait for the healthcheck (URL, else the unit
    active) up to thaw_budget_s (null -> 30 s); `start-slot-restore` restores the slot saved when Y was left, only
    if dialog:history is unchanged since; (d) never_evict is never stopped and an enabled inactive wake word is started
    by reconcile; (e) any error -> the same switch back to X, events:mode {phase: failed}.
  - units installed but not enabled (systemctl is-enabled != enabled) are not production (skull-vision after T-031):
    never started or stopped here.
On start: resume mode:cmd_pending with its original request ID; without it reconcile the residents of mode:current
(and skull-llm holding that mode's model). Then read cmd:mode after the last completed command (mode:cmd_last); a stale
command is answered `failed` instead of switching late.

  .venv/bin/python -m core.dispatcher                 # the service (unit skull-dispatcher)
  .venv/bin/python -m core.dispatcher --switch B      # ask the running dispatcher, print the phases
  .venv/bin/python -m core.dispatcher --status
"""
import argparse
import hashlib
import json
import subprocess
import sys
import time
import uuid
from pathlib import Path
from urllib.parse import urlparse

import redis
import requests

from core.manifests import ROOT, validate

r = redis.Redis(socket_timeout=None)     # redis-py 8 defaults to 5 s: it races xread(block=5000) and kills the loop
CURRENT, TRANSITION, CMD, EVENTS = "mode:current", "mode:transition", "cmd:mode", "events:mode"
LAST_CMD = "mode:cmd_last"
PENDING_CMD = "mode:cmd_pending"
HISTORY = "dialog:history"
TRANSITION_TTL_S = 300
CMD_MAX_AGE_S = 20        # = brain's PENDING_ACK_S: older, brain has already said «Не вышло» (RestartSec is 10)
DEFAULT_THAW_S = 30
SYSTEMCTL_TIMEOUT_S = 30


def systemctl(*a):
    try:
        return subprocess.run(["systemctl", "--user", *a], capture_output=True, text=True, timeout=SYSTEMCTL_TIMEOUT_S)
    except subprocess.TimeoutExpired as e:
        raise RuntimeError(f"systemctl {' '.join(a)} timed out after {SYSTEMCTL_TIMEOUT_S} s") from e


def is_active(unit):
    return systemctl("is-active", unit).stdout.strip() == "active"


def is_enabled(unit):
    return systemctl("is-enabled", unit).stdout.strip() == "enabled"


def stale(cmd_id, now, max_age_s=CMD_MAX_AGE_S):
    """A stream id is its time in ms: a command older than max_age_s is no longer what the owner waits for."""
    return now - int(cmd_id.split("-")[0]) / 1000 > max_age_s


def history_hash():
    h = hashlib.sha1()
    for x in r.lrange(HISTORY, 0, -1):
        h.update(x)
    return h.hexdigest()[:12]


class Switch:
    """One transition: phases go to events:mode with times from its start."""

    def __init__(self, src, dst, reason, req_id):
        self.src, self.dst, self.reason, self.id = src, dst, reason, req_id
        self.t0 = time.time()

    def event(self, phase, service="", dt=None, **extra):
        f = {"id": self.id, "from": self.src, "to": self.dst, "phase": phase, "service": service,
             "t_ms": f"{1000 * (time.time() - self.t0):.0f}", "ts": f"{time.time():.3f}"}
        if dt is not None:
            f["dt_ms"] = f"{1000 * dt:.0f}"
        f.update({k: str(v) for k, v in extra.items()})
        r.xadd(EVENTS, f, maxlen=10000, approximate=True)
        print(f"dispatcher: [{self.id}] {self.src}->{self.dst} {phase} {service} "
              + (f"{1000 * dt:.0f} ms " if dt is not None else "") + f"(t {f['t_ms']} ms)"
              + "".join(f" {k}={v}" for k, v in extra.items()), flush=True)


class Dispatcher:
    def __init__(self, target=None):
        self.manifests, self.modes, self.target = validate(target)

    # --- what a service is in a mode
    def resident(self, m, mode):
        return m.get("never_evict") or m["residency"][mode] == "resident"

    def model_changes(self, m, src, dst):
        """Resident in both modes but another model (manifest `modes`): it has to be cycled."""
        md = m.get("modes") or {}
        strip = lambda x: {k: v for k, v in (x or {}).items() if k != "budget"}
        return self.resident(m, src) and self.resident(m, dst) and strip(md.get(src)) != strip(md.get(dst))

    def units(self, m):
        """Units this service controls in the order they stop (the model holder first)."""
        return [u for u in (m.get("server_unit"), m["unit"]) if u]

    def managed(self, m):
        return not m.get("never_evict") and all(is_enabled(u) for u in self.units(m))

    def base_url(self, m):
        u = urlparse(m["healthcheck"])
        return f"{u.scheme}://{u.netloc}"

    # --- lifecycle verbs
    def freeze(self, sw, name, m, cycle_only):
        """Stop the service as its manifest says; cycle_only: only the model holder (the responder keeps running)."""
        lc = m["lifecycle"]
        units = [m["server_unit"]] if cycle_only and m.get("server_unit") else self.units(m)
        if not any(is_active(u) for u in units):
            sw.event("stop_skipped", name, reason="already inactive")
            return
        if lc["freeze"] == "slot-save-kill" and m.get("healthcheck"):
            if m.get("server_unit") and not is_active(m["server_unit"]):
                sw.event("save_skipped", name, reason="server already inactive")
            else:
                t = time.time()
                fname, h = f"{sw.src}-{history_hash()}.bin", history_hash()
                try:
                    resp = requests.post(f"{self.base_url(m)}/slots/0?action=save", json={"filename": fname}, timeout=30)
                    resp.raise_for_status()
                    r.set(f"mode:slot:{sw.src}", json.dumps({"file": fname, "hash": h}))
                    sw.event("save", name, time.time() - t, file=fname)
                except requests.RequestException as e:      # nothing to save is not a reason to stay
                    sw.event("save_skipped", name, time.time() - t, error=type(e).__name__)
        elif lc["freeze"] not in ("kill", "slot-save-kill"):
            raise NotImplementedError(f"freeze {lc['freeze']} ({name})")
        for u in units:
            if not is_active(u):
                sw.event("stop_skipped", name, unit=u, reason="already inactive")
                continue
            t = time.time()
            res = systemctl("stop", u)
            if res.returncode:
                raise RuntimeError(f"systemctl stop {u}: {res.stderr.strip()}")
            sw.event("stop", name, time.time() - t, unit=u)

    def thaw(self, sw, name, m, mode):
        lc = m["lifecycle"]
        if lc["thaw"] not in ("start", "start-slot-restore"):
            raise NotImplementedError(f"thaw {lc['thaw']} ({name})")
        t = time.time()
        for u in reversed(self.units(m)):                  # the model holder first, then its client
            if not is_active(u):
                res = systemctl("start", u)
                if res.returncode:
                    raise RuntimeError(f"systemctl start {u}: {res.stderr.strip()}")
        sw.event("start", name, time.time() - t)
        budget = ((m.get("modes") or {}).get(mode) or {}).get("thaw_budget_s") or lc.get("thaw_budget_s") or DEFAULT_THAW_S
        t_h = time.time()
        while True:
            dead = [u for u in self.units(m) if systemctl("is-active", u).stdout.strip() in ("failed", "activating", "inactive")]
            if dead:                                       # exited while loading (Restart=on-failure -> activating)
                raise RuntimeError(f"{name}: {', '.join(dead)} not running after start")
            if m.get("healthcheck"):
                try:
                    if requests.get(m["healthcheck"], timeout=2).status_code == 200:
                        break
                except requests.RequestException:
                    pass
            elif all(is_active(u) for u in self.units(m)):
                break
            if time.time() - t_h > max(budget, DEFAULT_THAW_S) * 3:     # the budget is a measurement, not a timeout
                raise TimeoutError(f"{name}: not healthy after {time.time() - t_h:.0f} s")
            time.sleep(0.1)
        dt = time.time() - t
        sw.event("health", name, dt, budget_s=budget, over=int(dt > budget))
        if lc["thaw"] == "start-slot-restore":
            saved = json.loads(r.get(f"mode:slot:{mode}") or "{}")
            h = history_hash()
            if saved and saved.get("hash") == h:
                t = time.time()
                try:
                    requests.post(f"{self.base_url(m)}/slots/0?action=restore", json={"filename": saved["file"]},
                                  timeout=60).raise_for_status()
                    sw.event("restore", name, time.time() - t, file=saved["file"])
                except requests.RequestException as e:
                    sw.event("restore_failed", name, time.time() - t, error=type(e).__name__)
            else:
                sw.event("restore_skipped", name, reason="history changed" if saved else "no slot")

    # --- transitions
    def plan(self, src, dst):
        freeze, thaw = [], []
        for n, m in self.manifests.items():
            if not self.managed(m):
                continue
            if self.resident(m, src) and not self.resident(m, dst):
                freeze.append((n, m, False))
            elif self.model_changes(m, src, dst):
                freeze.append((n, m, True))
            if self.resident(m, dst):
                thaw.append((n, m))
        freeze.sort(key=lambda x: not x[1].get("cuda_context"))     # free the GPU before anything starts
        thaw.sort(key=lambda x: not x[1].get("cuda_context"))
        return freeze, thaw

    def preflight(self, freeze, thaw):
        """Reject lifecycle verbs that would fail after a save or stop."""
        for name, m, _ in freeze:
            verb = m["lifecycle"]["freeze"]
            if verb not in ("kill", "slot-save-kill"):
                raise RuntimeError(f"freeze {verb} ({name}) is not implemented")
        for name, m in thaw:
            verb = m["lifecycle"]["thaw"]
            if verb not in ("start", "start-slot-restore"):
                raise RuntimeError(f"thaw {verb} ({name}) is not implemented")

    def mark_pending_rollback(self, req_id):
        raw = r.get(PENDING_CMD)
        if not raw:
            return
        pending = json.loads(raw)
        if pending["id"] == req_id:
            pending["phase"] = "rollback"
            r.set(PENDING_CMD, json.dumps(pending))

    def switch(self, dst, reason="", req_id=None, rollback=False, resume=False, src=None):
        src = src or (r.get(CURRENT) or b"A").decode()
        sw = Switch(src, dst, reason, req_id or uuid.uuid4().hex[:8])
        if dst == src and not resume:
            sw.event("noop")
            return True
        try:
            freeze, thaw = self.plan(src, dst)
            self.preflight(freeze, thaw)
        except Exception as e:
            sw.event("failed", error=f"preflight: {type(e).__name__}: {e}"[:300])
            return False
        r.set(TRANSITION, json.dumps({"from": src, "to": dst, "id": sw.id, "t": sw.t0}), ex=TRANSITION_TTL_S)
        sw.event("begin", reason=reason or "-", rollback=int(rollback))
        try:
            current = (r.get(CURRENT) or src).decode()
            if not (resume and current == dst):
                for n, m, cycle_only in freeze:
                    self.freeze(sw, n, m, cycle_only)
            if current != dst:
                r.set(CURRENT, dst)
                sw.event("switch")
            for n, m in thaw:
                if resume or (m.get("server_unit") and not is_active(m["server_unit"])) or not all(is_active(u) for u in self.units(m)):
                    self.thaw(sw, n, m, dst)
            sw.event("done")
            return True
        except Exception as e:                                 # noqa: BLE001 — any failure rolls back
            if rollback:
                sw.event("failed", error=f"{type(e).__name__}: {e}"[:300])
                return False
            self.mark_pending_rollback(sw.id)
            sw.event("failed", error=f"{type(e).__name__}: {e}"[:300])
            r.set(CURRENT, dst)                                 # the rollback starts from where we got to
            self.switch(src, reason=f"rollback of {sw.id}", req_id=sw.id + "-rb", rollback=True,
                        resume=True, src=dst)
            return False
        finally:
            r.delete(TRANSITION)

    def execute(self, entry, fields):
        """Run one stream command; LAST_CMD advances only after its terminal event and any rollback."""
        entry = entry.decode() if isinstance(entry, bytes) else entry
        dst, reason, req = (fields.get(k, b"").decode() for k in (b"mode", b"reason", b"id"))
        if dst not in ("A", "B"):
            print(f"dispatcher: ignored command {fields}", flush=True)
            r.set(LAST_CMD, entry)
            return
        req = req or uuid.uuid4().hex[:8]
        src = (r.get(CURRENT) or b"A").decode()
        if stale(entry, time.time()):
            Switch(src, dst, reason, req).event("failed", error=f"stale command {entry}")
            r.set(LAST_CMD, entry)
            return
        pending = {"entry": entry, "id": req, "src": src, "to": dst, "reason": reason, "phase": "switch"}
        r.set(PENDING_CMD, json.dumps(pending))
        self.switch(dst, reason, req)
        r.set(LAST_CMD, entry)
        r.delete(PENDING_CMD)

    def recover_pending(self):
        """Resume a command, or roll a stale partial switch back without executing its destination."""
        raw = r.get(PENDING_CMD)
        if not raw:
            return False
        pending = json.loads(raw)
        last = r.get(LAST_CMD)
        if last and last.decode() == pending["entry"]:
            r.delete(PENDING_CMD)
            r.delete(TRANSITION)
            return True
        req = pending["id"]
        try:
            if stale(pending["entry"], time.time()) or pending.get("phase") == "rollback":
                error = (f"stale command {pending['entry']}" if stale(pending["entry"], time.time())
                         else "dispatcher restarted; completing rollback")
                Switch(pending["src"], pending["to"], pending["reason"], req).event("failed", error=error)
                self.switch(pending["src"], reason=f"rollback of {req}", req_id=req + "-rb", rollback=True,
                            resume=True, src=pending["to"])
            else:
                self.switch(pending["to"], pending["reason"], req_id=req, resume=True, src=pending["src"])
            r.set(LAST_CMD, pending["entry"])
            r.delete(PENDING_CMD)
            return True
        finally:
            r.delete(TRANSITION)

    def reconcile(self):
        """Converge an uninterrupted startup; an enabled inactive wake word is started, never stopped."""
        mode = (r.get(CURRENT) or b"A").decode()
        r.set(CURRENT, mode)
        r.delete(TRANSITION)
        sw = Switch(mode, mode, "reconcile", "rc-" + uuid.uuid4().hex[:6])
        sw.event("reconcile_begin")
        for n, m in self.manifests.items():
            if m.get("never_evict"):
                if not all(is_enabled(u) for u in self.units(m)):
                    sw.event("not_managed", n, reason="unit not enabled")
                elif not all(is_active(u) for u in self.units(m)):
                    self.thaw(sw, n, m, mode)
                continue
            if not self.managed(m):
                sw.event("not_managed", n, reason="unit not enabled")
                continue
            if self.resident(m, mode):
                stale = m.get("server_unit") and (r.get("mode:llm") or b"A").decode() != mode and is_active(m["server_unit"])
                if stale:                                        # the server holds another mode's model
                    self.freeze(sw, n, m, True)
                if stale or not all(is_active(u) for u in self.units(m)):
                    self.thaw(sw, n, m, mode)
            elif any(is_active(u) for u in self.units(m)):
                self.freeze(sw, n, m, False)
        sw.event("reconcile_done")

    def run(self):
        print(f"dispatcher: {len(self.manifests)} manifests ok on {self.target}", flush=True)
        if not self.recover_pending():
            self.reconcile()
        last = (r.get(LAST_CMD) or b"$").decode()
        while True:
            ev = r.xread({CMD: last}, count=1, block=5000)
            if not ev:
                continue
            last, fields = ev[0][1][0]
            self.execute(last, fields)


def ask(dst, reason, timeout_s=300):
    """Return immediately for stale/preflight failures; a runtime failure waits for its rollback terminal."""
    req = uuid.uuid4().hex[:8]
    last = r.xinfo_stream(EVENTS)["last-generated-id"] if r.exists(EVENTS) else "0-0"
    r.xadd(CMD, {"mode": dst, "reason": reason, "id": req})
    t_end, failed = time.time() + timeout_s, False
    while time.time() < t_end:
        ev = r.xread({EVENTS: last}, count=50, block=1000)
        for _, items in ev or []:
            for last, f in items:
                f = {k.decode(): v.decode() for k, v in f.items()}
                if f.get("id") not in (req, req + "-rb"):
                    continue
                print(f"{f['t_ms']:>7} ms  {f['phase']:<16} {f.get('service', ''):<10} "
                      + (f"{f['dt_ms']} ms" if "dt_ms" in f else "")
                      + "".join(f" {k}={v}" for k, v in f.items() if k in ("file", "unit", "reason", "error", "over")))
                if f["phase"] == "failed":
                    if f["id"].endswith("-rb"):
                        return False
                    error = f.get("error", "")
                    if error.startswith("stale command") or error.startswith("preflight:"):
                        return False
                    failed = True
                    print("  rolling back...")
                elif f["phase"] in ("done", "noop"):
                    if f["id"].endswith("-rb"):
                        return False                    # a recovered source does not make the original switch successful
                    return not failed
    print("timeout: is skull-dispatcher running?")
    return False


def status():
    d = Dispatcher()
    mode = (r.get(CURRENT) or b"A").decode()
    print(f"mode:current {mode}; transition {r.get(TRANSITION)}; skull-llm holds {r.get('mode:llm')}")
    for n, m in d.manifests.items():
        st = " ".join(f"{u}={systemctl('is-active', u).stdout.strip()}" for u in d.units(m))
        print(f"  {n:<14} {m['residency'][mode]:<10} {'never_evict ' if m.get('never_evict') else ''}"
              f"{'' if d.managed(m) or m.get('never_evict') else 'not managed (unit not enabled) '}{st}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--switch", choices=["A", "B"])
    ap.add_argument("--reason", default="manual")
    ap.add_argument("--status", action="store_true")
    a = ap.parse_args()
    if a.switch:
        sys.exit(0 if ask(a.switch, a.reason) else 1)
    if a.status:
        return status()
    Dispatcher().run()


if __name__ == "__main__":
    main()
