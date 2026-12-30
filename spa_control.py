#!/usr/bin/env python3
"""Full control for a Bestway / SaluSpa WiFi spa via the Gizwits classic API.

The full-control tool for the spa (there is no separate setpoint-only
tool). Commands:

    spa_control.py status                 # read-only state print
    spa_control.py power  on|off          # master soft power (attrs power 1/0)
    spa_control.py heat   on|off          # heater (write 1/0; reads back a status code)
    spa_control.py filter on|off          # filter pump (write 1/0; reads back a status code)
    spa_control.py temp   <degrees>       # setpoint

Safety design:
- Dry-run is the default: the tool reads the pump's current state (the
  same read-only calls spa_status_vm.py makes), prints the
  exact payload it WOULD post, and exits without writing anything.
  Nothing about the pump changes unless the script is run with an
  explicit --confirm flag.
- With --confirm it POSTs {"attrs": {...}} to /app/control/{did} (the
  classic-API control route used for the setpoint), then
  polls the read endpoint for up to ~60s and reports VERIFIED only when
  the pump itself reports the new state - never from the POST alone.
- Refuses to write when the pump reads offline or disabled, and refuses
  heat/filter writes while master power reads off (turn power on first).
- Read-back semantics, from 3,666 history samples (Nov 3-17, 2026):
  power is a plain 0/1. heat reads 0 = off, 2 = starting,
  4 = at target, 6 = heating, 5 = transitional; filter reads 0 = off, 2 = running. So heat/filter
  "on" verifies as any non-zero code, "off" as exactly 0.
- Every run (dry-run or confirmed) appends one line to
  spa-control-log.jsonl in this folder: timestamp, action,
  requested value, mode, and outcome.
- Uses the Gizwits token file (.gizwits_token.json beside this script,
  or SPA_TOKEN_PATH). No password
  anywhere. Log path overridable with SPA_LOG_PATH.

Usage (standalone, from this folder):
    python3 spa_control.py filter on            # DRY RUN
    python3 spa_control.py filter on --confirm  # actually send
"""
import json
import os
import sys
import time
import warnings

warnings.filterwarnings("ignore")

import requests  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
TOKEN_PATH = os.environ.get("SPA_TOKEN_PATH") or os.path.join(HERE, ".gizwits_token.json")
LOG_PATH = os.environ.get("SPA_LOG_PATH") or os.path.join(HERE, "spa-control-log.jsonl")

# Airjet_V01 setpoint ranges, per the unit the pump itself reports.
RANGES = {"F": (68, 104), "C": (20, 40)}

# Switch commands: CLI name -> (attrs key, label).
SWITCHES = {
    "power": ("power", "master power"),
    "heat": ("heat", "heater"),
    "filter": ("filter", "filter pump"),
    # Bubbles on this AirJet V01 are the `wave` datapoint (0/1) — first
    # verified live Nov 18, 2026: wave=1 verified in ~5s, held 60s,
    # wave=0 verified in ~5s, jet stayed 0 throughout.
    "bubbles": ("wave", "bubbles"),
}


def log_event(event):
    event = dict(event)
    event["ts"] = time.time()
    event["at"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
    try:
        with open(LOG_PATH, "a") as f:
            f.write(json.dumps(event) + "\n")
    except Exception:
        pass
    return event


def load_cfg():
    with open(TOKEN_PATH) as f:
        return json.load(f)


def headers(cfg):
    return {
        "Content-Type": "application/json",
        "X-Gizwits-Application-Id": cfg["app_id"],
        "X-Gizwits-User-token": cfg["token"],
    }


def read_state(cfg):
    """Read-only: returns (pump_binding, attrs). Raises on API errors."""
    base = cfg.get("base", "https://usapi.gizwits.com")
    r = requests.get(f"{base}/app/bindings", headers=headers(cfg), timeout=25)
    b = r.json()
    if b.get("error_code"):
        raise RuntimeError(f"bindings {b.get('error_code')}: {b.get('error_message')}")
    devices = b.get("devices") or []
    pump = next(
        (d for d in devices if (d.get("mac") or "").lower() == cfg["mac"]), None
    )
    if not pump:
        raise RuntimeError("pump_not_in_bindings")
    bound_did = pump.get("did")
    if bound_did and cfg.get("did") and bound_did != cfg["did"]:
        raise RuntimeError(
            "token_file_device_mismatch: the device bound to the token "
            "file's MAC has a different did than the token file - "
            "refusing to read or write another device"
        )
    attrs = {}
    for attempt in range(3):
        r = requests.get(
            f"{base}/app/devdata/{cfg['did']}/latest",
            headers=headers(cfg),
            timeout=25,
        )
        latest = r.json()
        data = latest.get("data", latest)
        entry = data[0] if isinstance(data, list) and data else data
        if isinstance(entry, dict):
            attrs = entry.get("attrs") or entry.get("attr") or {}
        if attrs:
            break
        if attempt < 2:
            time.sleep(4)
    return pump, attrs


def post_control(cfg, attrs):
    base = cfg.get("base", "https://usapi.gizwits.com")
    r = requests.post(
        f"{base}/app/control/{cfg['did']}",
        headers=headers(cfg),
        json={"attrs": attrs},
        timeout=25,
    )
    try:
        body = r.json()
    except Exception:
        body = {}
    if r.status_code >= 400 or (isinstance(body, dict) and body.get("error_code")):
        raise RuntimeError(
            f"control POST failed: HTTP {r.status_code} "
            f"{body.get('error_code')}: {body.get('error_message')}"
        )
    return body


def describe(pump, attrs):
    unit = "F" if attrs.get("Tunit") in (0, None) else "C"
    heat = attrs.get("heat")
    heat_txt = {0: "off", 2: "on (starting)", 4: "on (at target)", 6: "on (heating)", 5: "on (transitional)"}.get(
        heat, f"code {heat}"
    )
    filt = attrs.get("filter")
    filt_txt = {0: "off", 2: "running"}.get(filt, f"code {filt}")
    return (
        f"Pump '{pump.get('dev_alias')}': online={bool(pump.get('is_online'))}, "
        f"disabled={bool(pump.get('is_disabled'))}, power={attrs.get('power')}, "
        f"water now {attrs.get('Tnow')} deg{unit}, setpoint {attrs.get('Tset')} deg{unit}, "
        f"heater {heat_txt}, filter {filt_txt}."
    )


def verified(action, attrs, target):
    """Read-back check per datapoint semantics (see module docstring)."""
    if action == "temp":
        return attrs.get("Tset") == target
    key = SWITCHES[action][0]
    value = attrs.get(key)
    if action == "power":
        return value == target
    # heat / filter: on = any non-zero status code, off = exactly 0.
    if target == 1:
        return value not in (0, None)
    return value == 0


def usage():
    print(__doc__.split("Usage (standalone")[0].split("Commands:")[1].strip())
    print("\nUsage: spa_control.py status | power on|off | heat on|off | "
          "filter on|off | temp <degrees> [--confirm]")


def main(argv) -> int:
    args = [a for a in argv[1:] if a != "--confirm"]
    confirm = "--confirm" in argv[1:]
    if not args:
        usage()
        return 2
    action = args[0]
    if action == "status":
        target = None
        payload = None
    elif action in SWITCHES:
        if len(args) != 2 or args[1] not in ("on", "off"):
            usage()
            return 2
        target = 1 if args[1] == "on" else 0
        payload = {SWITCHES[action][0]: target}
    elif action == "temp":
        if len(args) != 2:
            usage()
            return 2
        try:
            target = int(args[1])
        except ValueError:
            print(f"Not a whole number: {args[1]!r}")
            return 2
        payload = {"Tset": target}
    else:
        usage()
        return 2

    try:
        cfg = load_cfg()
    except Exception:
        print("No token file - run spa_login.py first.")
        log_event({"action": action, "requested": target, "mode": "aborted",
                   "result": "no_token_file"})
        return 1

    try:
        pump, attrs = read_state(cfg)
    except Exception as ex:
        print(f"Could not read pump state: {ex}")
        log_event({"action": action, "requested": target, "mode": "aborted",
                   "result": f"read_failed: {ex}"})
        return 1

    print(describe(pump, attrs))

    if action == "status":
        log_event({"action": "status", "requested": None, "mode": "read_only",
                   "result": "ok"})
        return 0

    unit = "F" if attrs.get("Tunit") in (0, None) else "C"
    if action == "temp":
        lo, hi = RANGES[unit]
        if not (lo <= target <= hi):
            print(f"Setpoint {target} outside pump range {lo}-{hi} deg{unit}.")
            log_event({"action": "temp", "requested": target, "mode": "aborted",
                       "result": f"out_of_range {lo}-{hi} deg{unit}"})
            return 1

    if action in ("heat", "filter", "bubbles") and attrs.get("power") != 1:
        msg = (f"Master power reads {attrs.get('power')} - the {SWITCHES[action][1]} "
               "cannot be switched until power is on. Run: "
               f"spa_control.py power on --confirm")
        if confirm:
            print(f"REFUSED: {msg}")
            log_event({"action": action, "requested": target, "mode": "confirm",
                       "result": "refused_power_off"})
            return 1
        print(f"NOTE: {msg}")

    if not confirm:
        print(f"DRY RUN - no write sent. Would POST to /app/control/{cfg['did']}:")
        print(f"  {json.dumps({'attrs': payload})}")
        print("Re-run with --confirm to actually send it.")
        log_event({"action": action, "requested": target, "mode": "dry_run",
                   "result": "no_write_sent"})
        return 0

    if not pump.get("is_online"):
        print("REFUSED: pump reads offline - not sending a control write.")
        log_event({"action": action, "requested": target, "mode": "confirm",
                   "result": "refused_offline"})
        return 1
    if pump.get("is_disabled"):
        print("REFUSED: pump reads disabled - not sending a control write.")
        log_event({"action": action, "requested": target, "mode": "confirm",
                   "result": "refused_disabled"})
        return 1

    try:
        post_control(cfg, payload)
    except Exception as ex:
        print(f"Control write failed: {ex}")
        log_event({"action": action, "requested": target, "mode": "confirm",
                   "result": f"post_failed: {ex}"})
        return 1
    print(f"Write sent: {json.dumps(payload)}. Verifying by read-back...")

    for _ in range(6):
        time.sleep(10)
        try:
            _, attrs2 = read_state(cfg)
        except Exception:
            continue
        if verified(action, attrs2, target):
            print(f"VERIFIED: {describe(pump, attrs2)}")
            log_event({"action": action, "requested": target, "mode": "confirm",
                       "result": "verified"})
            return 0
    print(
        "FAILED: write was accepted but the pump still does not report the "
        "new state after ~60s. Check the Bestway app."
    )
    log_event({"action": action, "requested": target, "mode": "confirm",
               "result": "verify_failed"})
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
