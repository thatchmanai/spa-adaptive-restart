#!/usr/bin/env python3
"""Adaptive morning restart for a Bestway / SaluSpa WiFi hot tub.

A deterministic overnight controller. It replaces a scheduled LLM-agent job
that ran a full agent session every 30 minutes (48 sessions a day) with a
plain script that polls every 5 minutes at zero token cost. Between midnight
and 8 AM local time it:

- reconciles the pump with the night's recorded plan (catching late soaks
  and setpoint overrides, and restoring the night state),
- honors a human turning the heat off (it stands down for the night),
- computes when heating must start so the water reaches the morning target
  by 7:30 AM (measured heat rate + buffer), and starts it, verified,
- raises a low overnight floor setpoint back to the morning target,
- composes a one-line morning report.

MODES
- shadow (default): computes every decision, performs NO pump writes and
  NO writes to the real night-state file. Decisions are logged to its own
  state dir. At the first poll at/after 08:00 it emits one "wake" decision
  carrying a shadow-vs-actual comparison (actual = the previous
  controller's recorded restart time + confirmed writes in the control
  log), so cutover can be approved on evidence.
- live (only after an explicit go, flipped by editing "mode" in the state
  file): performs the same decisions for real — verified pump writes via
  spa_control.py --confirm, night-state updates, and a wake at/after
  07:30 carrying the composed morning report line.

Each run prints one JSON decision line on stdout:
{"decision": "silent"|"wake", "reason": ..., "payload": {...}}
A scheduler wrapper (cron, a systemd timer, or a hook runner) can stay
silent on "silent" and surface "wake" payloads to a human.

SAFETY INVARIANTS
- Operates only 00:00-08:00 (timezone below).
- Never turns power off. Never turns heater/filter off and never changes
  the setpoint EXCEPT the reconciliation corrections, the floor morning
  raise, the start-time setpoint invariant, and the late-plan raise — and
  never raises the setpoint above the recorded morning target.
- Never starts heat after a human-off. Never writes to an offline,
  disabled, or faulted pump, and never decides on an unreadable or stale
  temperature.
- Freeze protection is senior: heat that is on at water <= 60F during an
  override episode is left alone (freeze guard), and a separate sub-50F
  freeze auto-start layer is untouched by this script.

FILES (all under SPA_ADAPTIVE_DIR, default ~/spa-adaptive-restart)
- spa-stats-latest.json  latest pump sample, written by any 5-minute
  poller in the documented format (see README)
- spa-night-state.json   the night record, written by the evening routine
- spa-evening-plan.json  the owner's morning-use answer for tomorrow
- spa-control-log.jsonl  append-only log written by spa_control.py
- state/state.json       this script's own mode + bookkeeping

ENV OVERRIDES: SPA_ADAPTIVE_DIR / SPA_ADAPTIVE_STATS / SPA_ADAPTIVE_NIGHT /
SPA_ADAPTIVE_PLAN / SPA_ADAPTIVE_STATE_DIR; SPA_ADAPTIVE_NOW=ISO overrides
"now" (used by the fixture tests); SPA_ADAPTIVE_DRY_RUN=1 forces shadow
semantics for a one-off dry run.
"""
import fcntl, json, math, os, subprocess, sys, time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")  # set to your local timezone
DRY = os.environ.get("SPA_ADAPTIVE_DRY_RUN") == "1"
HOME = os.path.expanduser("~")
DATA_DIR = os.environ.get("SPA_ADAPTIVE_DIR", os.path.join(HOME, "spa-adaptive-restart"))
STATS_PATH = os.environ.get("SPA_ADAPTIVE_STATS", os.path.join(DATA_DIR, "spa-stats-latest.json"))
NIGHT_PATH = os.environ.get("SPA_ADAPTIVE_NIGHT", os.path.join(DATA_DIR, "spa-night-state.json"))
PLAN_PATH = os.environ.get("SPA_ADAPTIVE_PLAN", os.path.join(DATA_DIR, "spa-evening-plan.json"))
CONTROL_LOG = os.path.join(DATA_DIR, "spa-control-log.jsonl")
SPA_CONTROL = os.environ.get("SPA_ADAPTIVE_CONTROL",
                             os.path.join(os.path.dirname(os.path.abspath(__file__)), "spa_control.py"))
HOOK_STATE_DIR = os.environ.get("SPA_ADAPTIVE_STATE_DIR", os.path.join(DATA_DIR, "state"))
HOOK_STATE = os.path.join(HOOK_STATE_DIR, "state.json")
HEAT_RATE = 1.7  # degF/hr, measured on the reference pump; re-measure for yours
BUFFER_H = 0.5
VALID_TARGETS = (96, 85)

def emit(decision, reason, payload=None):
    print(json.dumps({"decision": decision, "reason": reason, "payload": payload or {}}))
    sys.exit(0)

def now_et():
    raw = os.environ.get("SPA_ADAPTIVE_NOW")
    if raw:
        dt = datetime.fromisoformat(raw)
        return dt.astimezone(ET) if dt.tzinfo else dt.replace(tzinfo=ET)
    return datetime.now(ET)

def load_json(path):
    try:
        with open(path) as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}

def save_json(path, data):
    tmp = path + f".tmp{os.getpid()}"
    with open(tmp, "w") as f:
        json.dump(data, f, indent=2, sort_keys=True)
    os.replace(tmp, path)

def load_hook_state():
    st = load_json(HOOK_STATE)
    st.setdefault("mode", "shadow")
    st.setdefault("shadow", {})
    st.setdefault("last_compare_date", None)
    st.setdefault("noted", {})
    return st

def save_hook_state(st):
    if DRY:
        return
    os.makedirs(HOOK_STATE_DIR, exist_ok=True)
    save_json(HOOK_STATE, st)

def run_control(*args):
    """Run spa_control.py; returns (rc, output). Writes require --confirm by caller."""
    try:
        p = subprocess.run([sys.executable, SPA_CONTROL, *args],
                           capture_output=True, text=True, timeout=120, cwd=BOARD)
        return p.returncode, (p.stdout or "") + (p.stderr or "")
    except Exception as e:
        return 1, f"spa_control failed to run: {e}"

def verified_write(*args):
    """Confirmed write; success only on the pump's own VERIFIED read-back."""
    rc, out = run_control(*args, "--confirm")
    return ("VERIFIED" in out), out.strip().splitlines()[-1] if out.strip() else ""

def hhmm(iso):
    if not iso:
        return "?"
    try:
        return datetime.fromisoformat(iso).strftime("%H:%M")
    except Exception:
        return "?"

def main():
    now = now_et()
    payload = {"now_et": now.isoformat(), "actions": [], "notes": []}

    # Overlap lock (code review finding: overlap): a run whose
    # writes are still verifying must not overlap the next poll — two live
    # runs read-modify-writing the same night state would clobber each other.
    # If the lock is held, this poll exits silently; the next one picks up.
    lock_fh = None
    if not DRY:
        locked = False
        for lock_path in (os.path.join(HOOK_STATE_DIR, "run.lock"),
                          "/tmp/spa-adaptive-restart.run.lock"):
            try:
                os.makedirs(os.path.dirname(lock_path), exist_ok=True)
                lock_fh = open(lock_path, "w")
                fcntl.flock(lock_fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
                locked = True
                break
            except BlockingIOError:
                # Contention is not an IO failure: another run holds a lock.
                # Never fall through to a second lock in that case.
                emit("silent", "another run is in progress; skipping this poll", payload)
            except Exception:
                continue
        if not locked:
            # Both lock locations failed (not contention — an IO problem).
            # Fail closed: no writes this poll, but say so in the payload so
            # the hook log shows it instead of a silent stall.
            payload["notes"].append("run lock unavailable in state dir and /tmp; skipping poll")
            emit("silent", "run lock unavailable; skipping this poll", payload)

    # Hook state is loaded AFTER the lock is held (Dec 2026, external code review
    # re-check): loading before it let a queued poll save a stale state copy
    # over the finishing run's updates.
    hs = load_hook_state()
    mode = hs.get("mode", "shadow")
    live = (mode == "live") and not DRY
    payload["mode"] = mode

    # Step 1: outside 00:00-08:00 -> nothing, except the 08:00 shadow comparison.
    minutes = now.hour * 60 + now.minute
    if minutes >= 8 * 60:
        if mode == "shadow" and hs.get("last_compare_date") != now.date().isoformat() \
                and (hs.get("shadow") or {}).get("night_of") == (now.date() - timedelta(days=1)).isoformat():
            sh = hs["shadow"]
            night = load_json(NIGHT_PATH)
            writes = []
            try:
                day_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
                for line in open(CONTROL_LOG):
                    try:
                        e = json.loads(line)
                    except Exception:
                        continue
                    if e.get("mode") in ("confirm", "confirmed") and e.get("ts", 0) >= day_start.timestamp():
                        writes.append({"at": e.get("at"), "action": e.get("action"),
                                       "requested": e.get("requested"), "result": e.get("result")})
            except Exception:
                pass
            payload.update({
                "kind": "shadow_compare",
                "shadow_intended_actions": sh.get("intended_actions", []),
                "shadow_intended_restart": sh.get("intended_restart_time"),
                "shadow_report_line": sh.get("report_line"),
                "shadow_final": {k: sh.get(k) for k in
                                 ("human_off_detected", "override_detected", "freeze_suspected",
                                  "overnight_low_f", "setpoint_f", "night_regime")},
                "actual_restart_time": night.get("restart_time"),
                "actual_morning_report_sent_for": night.get("morning_report_sent_for"),
                "actual_confirmed_writes_after_midnight": writes,
            })
            hs["last_compare_date"] = now.date().isoformat()
            save_hook_state(hs)
            emit("wake", "Shadow-mode comparison ready for last night: script decisions vs the previous controller's actual actions", payload)
        emit("silent", "outside 00:00-08:00 window", payload)

    # --- inputs ---
    stats = load_json(STATS_PATH)
    parsed = stats.get("parsed") or {}
    stats_ts = stats.get("ts")
    # Defensive parsing (code review finding: parsing): a malformed
    # ts/temp must read as "unreadable", never crash the run.
    try:
        stats_ts_f = float(stats_ts) if stats_ts is not None else None
    except Exception:
        stats_ts_f = None
    fresh = stats_ts_f is not None and math.isfinite(stats_ts_f) \
        and abs(time.time() - stats_ts_f) < 720
    online = bool(stats.get("online")) and not stats.get("disabled", False)
    fault = parsed.get("fault")  # NOTE: fault_flags alone are not a fault (E32 rides along normally)
    try:
        water = float(parsed.get("temp_now")) if parsed.get("temp_now") is not None else None
    except Exception:
        water = None
    # temp_ok is the single "safe to decide or write" gate (Dec 2026,
    # external code review findings 2 + 3b): it now also requires NO fault and a present
    # setpoint — a faulted pump or a missing temp_set reads as unreadable
    # everywhere, including the reconciliation window.
    temp_ok = fresh and online and water is not None and math.isfinite(water) \
        and fault is None and parsed.get("temp_set") is not None
    try:
        setpoint = float(parsed.get("temp_set")) if parsed.get("temp_set") is not None else None
    except Exception:
        setpoint = None
    if setpoint is None:
        temp_ok = False
    power_on = bool(parsed.get("power_on"))
    heater_on = bool(parsed.get("heater_on"))
    filter_on = bool(parsed.get("filter_on"))

    night_real = load_json(NIGHT_PATH)
    yesterday = (now.date() - timedelta(days=1)).isoformat()
    today = now.date().isoformat()

    # Working state: live mode works on the real night state; shadow mode works
    # on its own copy, seeded from the real state the first time it sees a night.
    if live:
        st = dict(night_real)
    else:
        sh = hs.get("shadow") or {}
        if sh.get("night_of") != night_real.get("night_of"):
            sh = dict(night_real)
            sh["intended_actions"] = []
            sh["intended_restart_time"] = None
            sh["report_line"] = None
            sh["shadow_intended_start"] = False
            hs["shadow"] = sh
        st = sh

    if st.get("night_of") != yesterday:
        payload["notes"].append(f"night state is for {st.get('night_of')}, not last night ({yesterday}); standing by")
        save_hook_state(hs)
        emit("silent", "no current night record", payload)

    regime = st.get("night_regime") or "off"
    floor_f = st.get("floor_f")
    def valid_target(v):
        return v if v in VALID_TARGETS else 96
    T = valid_target(st.get("setpoint_f"))
    if st.get("setpoint_f") not in VALID_TARGETS:
        payload["notes"].append(f"setpoint_f {st.get('setpoint_f')} out of set; fallback T=96")
        st["setpoint_f"] = 96

    changed = False
    def note(msg):
        payload["notes"].append(msg)
        cur = st.get("notes") or ""
        if msg not in cur:
            st["notes"] = (cur + " " + msg).strip()
            nonlocal_changed()

    def nonlocal_changed():
        nonlocal changed
        changed = True

    def act(kind, detail):
        payload["actions"].append({"kind": kind, "detail": detail, "at": now.isoformat()})
        if not live:
            st.setdefault("intended_actions", []).append(
                {"kind": kind, "detail": detail, "at": now.isoformat()})
        nonlocal_changed()

    def do_write(kind, *args):
        """Live: verified write. Shadow: record intention only."""
        if live:
            ok, last = verified_write(*args)
            act(kind, f"{' '.join(args)} -> {'VERIFIED' if ok else 'FAILED: ' + last}")
            return ok
        act(kind, f"WOULD {' '.join(args)} --confirm")
        return True

    def persist():
        if live:
            if changed:
                save_json(NIGHT_PATH, st)
        else:
            hs["shadow"] = st
            save_hook_state(hs)

    in_recon = minutes < 2 * 60 + 30

    # ---------- Step 2: reconciliation (00:00-02:30) ----------
    if in_recon:
        if not temp_ok or not online or (regime == "floor90" and floor_f is None):
            key = f"recon_unreadable_{yesterday}"
            if key not in hs["noted"]:
                hs["noted"][key] = True
                payload["notes"].append("reconciliation: pump offline/disabled/faulted or temp unreadable; no writes")
            persist(); save_hook_state(hs)
            emit("silent", "reconciliation: unreadable pump, no writes", payload)

        if st.get("human_off_detected"):
            pass  # reconciliation over for this night; fall to low tracking
        elif regime == "hold96":
            if not st.get("heater_seen_on"):
                st["heater_seen_on"] = True; nonlocal_changed()
        elif regime == "floor90":
            # Mirror hold96: seeing the heat on in this window sets the flag
            # in-branch too (belt-and-suspenders alongside the
            # nightly-off record, which seeds heater_seen_on=true on floor90
            # nights, and step 5, which maintains it after 02:30).
            if heater_on and not st.get("heater_seen_on"):
                st["heater_seen_on"] = True; nonlocal_changed()
            if fault is None and setpoint not in (floor_f, T):
                if not st.get("override_detected"):
                    st["override_detected"] = True
                    st["override_first_seen"] = now.isoformat(); nonlocal_changed()
                    note("floor90: setpoint deviation recorded as override")
                freeze_guard = water <= 60
                if not freeze_guard:
                    if heater_on:
                        # late soak on a floor night: setpoint back to floor, heat/filter left ON
                        if do_write("floor_correction", "temp", str(int(floor_f))):
                            st["override_corrected_at"] = now.isoformat()
                            st["override_detected"] = False; nonlocal_changed()
                            if live:
                                persist()
                                payload["wake_line"] = ("Hot Tub: after-midnight correction ran — setpoint back "
                                                       "to the 90°F floor, heat and filter left on.")
                                emit("wake", "floor90 after-midnight correction performed", payload)
                    else:
                        # Only record a correction that verified (Dec 2026,
                        # external code review finding 3); a failed write keeps the override
                        # open so the next poll retries.
                        if do_write("floor_correction", "temp", str(int(floor_f))):
                            st["override_corrected_at"] = now.isoformat()
                            st["override_detected"] = False; nonlocal_changed()
                        else:
                            note("floor90: setpoint correction FAILED verification — override kept open for retry")
            if not heater_on and st.get("heater_seen_on") and not st.get("human_off_detected"):
                st["human_off_detected"] = True
                st["human_off_time"] = now.isoformat(); nonlocal_changed()
                note("floor90: heat off after being on — human-off stand-down")
        else:  # regime off (legacy)
            intended_off = not heater_on and not filter_on and setpoint == T
            if not intended_off and not st.get("override_detected"):
                # heater on, filter running, or setpoint != T while night record says off
                if heater_on or filter_on or setpoint != T:
                    st["override_detected"] = True
                    st["override_first_seen"] = now.isoformat(); nonlocal_changed()
                    note("override detected (late soak) — detection only")
            if st.get("override_detected"):
                freeze_guard = bool(st.get("freeze_suspected")) or (heater_on and water <= 60)
                if heater_on and freeze_guard:
                    if not st.get("freeze_suspected"):
                        st["freeze_suspected"] = True; nonlocal_changed()
                        note("freeze guard: heat on near freeze threshold left alone")
                    st["heater_seen_on"] = True; nonlocal_changed()
                elif not heater_on and st.get("freeze_suspected"):
                    # freeze episode ending = stand-down signature
                    st["human_off_detected"] = True
                    st["human_off_time"] = now.isoformat()
                    st["override_detected"] = False
                    st["freeze_suspected"] = False; nonlocal_changed()
                    note("freeze episode ended — treated as human-off stand-down")
                elif not heater_on:
                    # soak ended: restore routine state. Record the correction
                    # ONLY if every write verified (Dec 2026, external code review
                    # finding 3); on failure the override stays open and the
                    # next poll retries.
                    ok = True
                    if setpoint != T:
                        ok = do_write("correction_setpoint", "temp", str(int(T))) and ok
                    if filter_on:
                        ok = do_write("correction_filter_off", "filter", "off") and ok
                    if ok:
                        st["off_time"] = now.isoformat()
                        st["off_water_temp_f"] = water
                        st["override_detected"] = False
                        st["override_corrected_at"] = now.isoformat(); nonlocal_changed()
                    else:
                        note("soak-end correction FAILED verification — override kept open for retry")
                elif heater_on and not freeze_guard:
                    # backstop: still on after midnight -> normal nightly routine
                    ok = True
                    if setpoint != T:
                        ok = do_write("correction_setpoint", "temp", str(int(T))) and ok
                    ok = do_write("correction_heat_off", "heat", "off") and ok
                    ok = do_write("correction_filter_off", "filter", "off") and ok
                    if ok:
                        st["off_time"] = now.isoformat()
                        st["off_water_temp_f"] = water
                        st["override_detected"] = False
                        st["override_corrected_at"] = now.isoformat(); nonlocal_changed()
                    else:
                        note("backstop correction FAILED verification — override kept open for retry")
                    if live and ok:
                        persist()
                        payload["wake_line"] = (f"Hot Tub: after-midnight correction ran — back on its night "
                                                f"schedule at {int(T)}°F.")
                        emit("wake", "after-midnight soak correction performed", payload)
        # low tracking, then finish (no morning-start logic in this window)
        if not heater_on and temp_ok:
            cur_low = st.get("overnight_low_f")
            if cur_low is None or water < cur_low:
                st["overnight_low_f"] = water; nonlocal_changed()
        persist(); save_hook_state(hs)
        emit("silent", "reconciliation window handled", payload)

    # ---------- 02:30-08:00 ----------
    # Step 4: fault / offline / unreadable
    if not online or fault is not None or not temp_ok:
        key = f"fault_note_{yesterday}"
        cond = "offline" if not online else ("fault " + str(fault) if fault is not None else "temperature unreadable")
        if live and key not in hs["noted"]:
            hs["noted"][key] = True
            save_hook_state(hs)
            payload["wake_line"] = f"Hot Tub: {cond} during the morning window — no heating decisions made."
            emit("wake", f"pump condition during morning window: {cond}", payload)
        payload["notes"].append(f"pump condition: {cond}; no heating decisions")
        persist(); save_hook_state(hs)
        emit("silent", f"pump condition: {cond}", payload)

    # Step 3b: late plan re-check
    plan = load_json(PLAN_PATH)
    plan_ok = False
    if plan.get("for_date") == today and plan.get("answer") in ("yes", "no", "not_sure", "no_answer"):
        tgt = plan.get("applied_target_f")
        ans = plan.get("answer")
        agree = (ans == "yes" and tgt == 96) or (ans == "no" and tgt == 85) or \
                (ans in ("not_sure", "no_answer") and tgt in VALID_TARGETS)
        plan_ok = bool(agree)
    if plan_ok:
        if plan.get("answer") != st.get("evening_plan_answer"):
            st["evening_plan_answer"] = plan.get("answer"); nonlocal_changed()
            note(f"late plan sync: answer -> {plan.get('answer')}")
        if plan.get("applied_target_f") != st.get("setpoint_f"):
            new_t = plan["applied_target_f"]
            old_t = T
            st["setpoint_f"] = new_t
            st["evening_plan_target_f"] = new_t
            T = new_t; nonlocal_changed()
            note(f"late plan adoption: target {old_t} -> {new_t}")
            if new_t > old_t and heater_on and setpoint is not None and setpoint < new_t \
                    and regime == "off":
                if not do_write("late_plan_setpoint_raise", "temp", str(int(new_t))):
                    key = f"late_plan_fail_{yesterday}"
                    if live and key not in hs["noted"]:
                        hs["noted"][key] = True; save_hook_state(hs)
                        persist()
                        payload["wake_line"] = ("Hot Tub: late plan raised the target but the setpoint "
                                                "correction failed verification.")
                        emit("wake", "late-plan setpoint correction failed", payload)

    # Step 5: human-off detection
    # Shadow-mode guard (fixed after a shadow-mode false stand-down):
    # a shadow-intended start sets restart_time but never turns the real heater
    # on, so the real heater reading OFF afterwards is NOT a human-off — it is
    # the shadow's own start not materializing. In shadow mode, only a REAL
    # heater-on observation (heater_seen_on) followed by off counts.
    # A restart_time-based inference is only valid on a sample taken AFTER
    # the start it refers to (code review finding: stale sample): the stats file
    # can still hold the pre-start sample for one poll cycle, and reading
    # "restart recorded, heater off" off that stale sample would declare a
    # false human-off and stand the script down for the night.
    rt_ok = False
    if st.get("restart_time") and stats_ts_f is not None:
        try:
            rt_ok = stats_ts_f > datetime.fromisoformat(st["restart_time"]).timestamp() + 60
        except Exception:
            rt_ok = False
    if not st.get("human_off_detected"):
        if heater_on and not st.get("restart_time"):
            if not st.get("heater_seen_on"):
                st["heater_seen_on"] = True; nonlocal_changed()
        elif not heater_on and (st.get("heater_seen_on") or
                                (st.get("restart_time") and rt_ok and live) or
                                (st.get("restart_time") and rt_ok and not st.get("shadow_intended_start"))):
            st["human_off_detected"] = True
            st["human_off_time"] = now.isoformat(); nonlocal_changed()
            note("human-off detected — standing down for the night")

    # Step 6: overnight low tracking (heater off only)
    if not heater_on:
        cur_low = st.get("overnight_low_f")
        if cur_low is None or water < cur_low:
            st["overnight_low_f"] = water; nonlocal_changed()

    human_off = bool(st.get("human_off_detected"))

    # Step 7 / 8F / 8: start logic
    def start_condition(target):
        if water >= target:
            needed = BUFFER_H
        else:
            needed = (target - water) / HEAT_RATE + BUFFER_H
        deadline = now.replace(hour=7, minute=30, second=0, microsecond=0)
        return (now + timedelta(hours=needed) >= deadline) or (now.hour * 60 + now.minute >= 7 * 60), needed

    if not human_off:
        if regime == "floor90" and setpoint in (floor_f, T) and not st.get("restart_time"):
            # Step 8F: floor90 morning raise (target is setpoint_f = 96).
            # Gate widened Dec 2026 (external code review re-check): the raise records
            # restart_time ONLY when heat-on verified (or heat already on).
            # A failed heat write leaves the raise unrecorded, and because the
            # gate now also admits setpoint == T, the next poll retries the
            # heat write instead of stranding the tub cold under a phantom
            # restart (which the rt_ok guard would then misread as human-off).
            if T == 96:
                fire, needed = start_condition(96)
                if fire:
                    if not power_on:
                        key = f"power_off_{yesterday}"
                        if live and key not in hs["noted"]:
                            hs["noted"][key] = True; save_hook_state(hs)
                            payload["wake_line"] = "Hot Tub: master power is off — morning raise not sent."
                            persist()
                            emit("wake", "master power off at floor90 raise time", payload)
                    elif water >= 96:
                        if setpoint != 96 and not st.get("floor_setpoint_restored"):
                            if do_write("floor_raise_setpoint", "temp", "96"):
                                st["floor_setpoint_restored"] = True; nonlocal_changed()
                                note("floor90: target met passively; setpoint restored to 96")
                    else:
                        ok = True
                        if setpoint != 96:
                            ok = do_write("floor_raise_setpoint", "temp", "96")
                        if ok:
                            heat_ok = heater_on or do_write("floor_raise_heat_on", "heat", "on")
                            if heat_ok:
                                st["restart_time"] = now.isoformat(); nonlocal_changed()
                                if not live:
                                    st["shadow_intended_start"] = True
                                    st["intended_restart_time"] = now.isoformat()
                                if not filter_on:
                                    do_write("floor_raise_filter_on", "filter", "on")
                            else:
                                note("floor90 raise: heat-on FAILED verification — raise not recorded; next poll retries")
                                key = f"floor_raise_fail_{yesterday}"
                                if live and key not in hs["noted"]:
                                    hs["noted"][key] = True; save_hook_state(hs)
                                    persist()
                                    payload["wake_line"] = ("Hot Tub: the morning floor raise could not start "
                                                            "the heat — it will keep retrying, but the tub may be cold at 7:30.")
                                    emit("wake", "floor90 raise heat-on failed verification", payload)
        elif heater_on:
            pass  # Step 7: restart already happened (someone has the heat on)
        elif not live and st.get("shadow_intended_start"):
            pass  # Shadow: a start was already intended; treat as started, don't re-intend every poll
        else:
            # Step 8: decide whether to start now
            fire, needed = start_condition(T)
            if fire:
                if water >= T:
                    # Target already met passively, for any T (Dec 2026,
                    # external code review finding 7 — was 85-only, which sent an unneeded
                    # heat-on at 96°F and recorded a phantom restart).
                    note("target met without heating")
                elif not power_on:
                    key = f"power_off_{yesterday}"
                    if live and key not in hs["noted"]:
                        hs["noted"][key] = True; save_hook_state(hs)
                        payload["wake_line"] = "Hot Tub: master power is off — morning start not sent."
                        persist()
                        emit("wake", "master power off at start time", payload)
                else:
                    ok = True
                    if setpoint != T:
                        ok = do_write("start_setpoint_invariant", "temp", str(int(T)))
                    if ok:
                        if do_write("start_heat_on", "heat", "on"):
                            st["restart_time"] = now.isoformat(); nonlocal_changed()
                            if not live:
                                st["shadow_intended_start"] = True
                                st["intended_restart_time"] = now.isoformat()
                            # Field note: on the reference pump, heat-on engages the filter
                            # by itself (agent's 02:35 heat write, filter on by the
                            # next sample, no filter write logged). In live mode,
                            # re-read before sending a redundant filter write.
                            need_filter = not filter_on
                            if need_filter and live:
                                fresh_doc = load_json(STATS_PATH) or {}
                                fresh_parsed = fresh_doc.get("parsed") or {}
                                if fresh_parsed:
                                    need_filter = not bool(fresh_parsed.get("filter_on"))
                            if need_filter:
                                do_write("start_filter_on", "filter", "on")
                    elif live:
                        # Wake once per night on this failure, not every poll
                        # (code review finding: wake dedupe); retries continue
                        # silently and a later success still reports normally.
                        key = f"start_fail_{yesterday}"
                        persist()
                        if key not in hs["noted"]:
                            hs["noted"][key] = True; save_hook_state(hs)
                            payload["wake_line"] = ("Hot Tub: setpoint correction failed verification — "
                                                    "morning heat was NOT started.")
                            emit("wake", "setpoint invariant correction failed; heat not started", payload)
                        note("setpoint correction failed verification (wake already sent for this night)")

    # Step 9: morning report (first poll at/after 07:30)
    if minutes >= 7 * 60 + 30 and st.get("morning_report_sent_for") != today:
        cur = water if temp_ok else None
        off_hhmm = hhmm(st.get("off_time"))
        low = st.get("overnight_low_f")
        low_s = f"{low:g}" if low is not None else "n/a (held)"
        regime_clause = ""
        if regime == "hold96":
            regime_clause = (f"held at 96°F all night (constant hold, tier by {st.get('tier_source')}"
                             f"{' ' + str(st.get('forecast_low_f')) + '°F' if st.get('tier_source') == 'forecast' and st.get('forecast_low_f') is not None else ''})")
        if human_off:
            line = (f"Hot Tub overnight: off {off_hhmm}, low {low_s}°F, heat was on, then turned off at "
                    f"{hhmm(st.get('human_off_time'))} — stood down (human-off honored), water "
                    f"{cur:g}°F at 7:30 (target {int(T)}°F)." if cur is not None else
                    f"Hot Tub overnight: stood down (human-off honored at {hhmm(st.get('human_off_time'))}), "
                    f"temperature unavailable at 7:30 (target {int(T)}°F).")
        elif regime == "hold96":
            line = (f"Hot Tub overnight: {regime_clause}, water {cur:g}°F at 7:30 (target 96°F)."
                    if cur is not None else
                    "Hot Tub overnight: held at 96°F all night, temperature unavailable at 7:30.")
        else:
            if st.get("restart_time"):
                heat_s = hhmm(st["restart_time"])
            elif heater_on:
                heat_s = "already on"
            elif cur is not None and cur >= T:
                heat_s = "not needed — target met passively"
            else:
                heat_s = "no restart"
            line = (f"Hot Tub overnight: off {off_hhmm}, low {low_s}°F, heat on {heat_s}, water "
                    f"{cur:g}°F at 7:30 (target {int(T)}°F)." if cur is not None else
                    f"Hot Tub overnight: off {off_hhmm}, low {low_s}°F, heat on {heat_s}, "
                    f"temperature unavailable at 7:30 (target {int(T)}°F).")
            if regime == "floor90":
                line = line[:-1] + (f" (regime: 90°F floor hold, tier by {st.get('tier_source')}"
                                    f"{' ' + str(st.get('forecast_low_f')) + '°F' if st.get('tier_source') == 'forecast' and st.get('forecast_low_f') is not None else ''}; "
                                    f"raised to 96 at {hhmm(st.get('restart_time')) if st.get('restart_time') else 'target met passively'}).")
            if st.get("override_corrected_at"):
                line += f" Late soak corrected at {hhmm(st['override_corrected_at'])}."
            if cur is not None and cur < T - 2 and not human_off:
                line += " Water is more than 2°F below target — the restart was late."
        if st.get("evening_plan_answer"):
            line += f" (plan: {st['evening_plan_answer']}, target {int(T)}°F)"
            if T == 85 and not st.get("restart_time"):
                line += " — no morning heating needed."
        st["morning_report_sent_for"] = today; nonlocal_changed()
        if live:
            persist()
            payload["wake_line"] = line
            emit("wake", "morning report due", payload)
        else:
            st["report_line"] = line
            payload["notes"].append("shadow morning report composed")

    persist(); save_hook_state(hs)
    emit("silent", "adaptive restart poll handled", payload)

if __name__ == "__main__":
    main()
