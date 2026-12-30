# Spa Adaptive Restart

A deterministic overnight controller for a Bestway / SaluSpa WiFi hot tub:
it decides when heating must start so the water is at the morning target by
7:30 AM — and it replaced a scheduled LLM-agent job that burned a full agent
session every 30 minutes, 48 times a day, to do the same job. The script
polls every 5 minutes and costs no tokens at all.

## Why this exists

The overnight problem is not "turn the heat on at a fixed time." Water loses
heat at different rates, the owner may or may not use the tub in the morning,
a cold night may call for holding a floor temperature instead of switching
off, and a person who turns the heat off by hand at 1 AM must not find it
running again at 3 AM. An LLM agent handled this well but extravagantly:
each of its 48 daily runs re-read a large standing context, so frequency ×
context size made a trivial control loop one of the system's largest token
consumers. The control logic, though, is fully deterministic — so it was
ported to a script, decision for decision, and the agent was retired.

## How it works

Three small JSON files carry the night:

- **Evening plan** — the owner's answer to "will you use the tub tomorrow
  morning?" (yes / no / not sure), with the target it implies (96°F, or a
  lowered 85°F on a skip day).
- **Night record** — written by the evening shutoff routine: which regime
  the night is in, when the tub was turned off, at what temperature, and the
  state the morning logic maintains (restart time, human-off, overrides,
  overnight low).
- **Stats file** — the latest pump sample, refreshed every 5 minutes by any
  poller that writes the documented format (below).

Night regimes, chosen by forecast low: **off** (mild night, heat off),
**floor** (cold night: hold a 90°F floor all night, raise to target in the
morning), **hold** (deep cold: hold the full target all night).

Between midnight and 8 AM the script, in order:

1. **Reconciles** (midnight–2:30 AM): if the pump disagrees with the night
   record — a late soak still running, a setpoint changed by hand — it
   records the override and restores the night state, but only records a
   correction the pump verifies. Heat left on near freezing is never
   corrected away (freeze guard).
2. **Adopts late plan changes**: if the owner's answer changed after the
   evening routine ran, the target follows it.
3. **Detects human-off**: heat that was on and is now off means a person
   turned it off. The script stands down for the night. A restart is only
   ever inferred from a pump sample taken *after* the start it refers to —
   a stale sample must not manufacture a human-off (or hide one).
4. **Tracks the overnight low** while the heat is off.
5. **Starts heating on time**: needed hours = (target − water) / heat rate
   + buffer. It starts when starting later would miss 7:30 AM, verifies
   every write by the pump's own read-back, and re-reads state before
   sending a filter command (on the reference pump, heat-on engages the
   filter by itself).
6. **Raises the floor** on floor nights: setpoint back to target, heat
   verified before the restart is recorded, retry-safe if a write fails.
7. **Reports** at 7:30 AM: one line — off time, overnight low, when heat
   started, water at 7:30 against target.

## Safety invariants

- Runs only 00:00–08:00 local. Never turns master power off.
- Never writes to an offline, disabled, or **faulted** pump, and never
  decides on a stale, malformed, or incomplete sample: freshness,
  temperature, fault state, and setpoint are one combined gate.
- A correction is recorded only when every write in it verified; a failed
  write keeps the episode open and is retried on the next poll.
- Never starts heat after a human-off, and never raises the setpoint above
  the recorded morning target.
- Overlapping runs are excluded with a file lock; a run whose writes are
  still verifying cannot be joined by the next poll.
- Freeze protection outranks this script: a separate sub-50°F auto-start
  layer is untouched, and the freeze guard above is senior to corrections.

## The shadow-mode rollout

The script was not trusted on arrival. It ran in **shadow mode** for three
nights alongside the agent it replaced: same inputs, same decisions, no
writes, with an automated comparison each morning (script intentions vs the
agent's recorded restart time and verified writes).

- **Night 1 (skip night):** clean — no start needed, none intended.
- **Night 2 (skip night):** the comparison flagged a divergence — the
  script had stood down on a "human-off" the agent never saw. Ground truth:
  the script's *own* shadow start, never executed, made the next poll read
  "restart recorded, heater off." A shadow-mode artifact, fixed (a shadow
  intention no longer counts as a heater-on observation) and regression
  -tested by replaying the night.
- **Night 3 (skip night, real start):** the start path fired — script
  intended 02:34:54, agent started 02:36:04 — and exposed one behavioral
  difference: the agent's single heat write also engaged the filter, so
  the script's extra filter write was redundant. The script now re-reads
  before writing the filter in live mode.

Cutover was approved on that evidence: shadow off, agent job disabled.

## Publication gate

Before this package was published, the code passed the same gate the
household uses for its other public code:

- **Mechanical scanners** — Gitleaks (secrets, including history-shaped
  patterns): no leaks. Semgrep (python + security-audit rulesets): zero
  findings on the live code; one finding on this package, reviewed and
  dispositioned as a false positive — the flagged subprocess call passes a
  fixed internal argument list (no shell) to the sibling control script,
  and the flagged "taint" is the operator's own env-set path override.
  Ruff: no correctness findings; remaining notes are style, most of them
  the deliberate broad `except` clauses a fail-safe controller wants
  around file IO.
- **External code review (Copilot CLI), three rounds.** Round one returned
  *not safe to run live unattended* with ten findings — including a genuine
  crash on the live start path (an undefined helper introduced by a
  same-day edit), corrections written to a faulted pump during
  reconciliation, corrections recorded as successful without checking the
  write result, and no overlap lock. All were fixed and fixture-tested.
  Round two confirmed the fixes, refuted one finding on evidence from the
  evening routine's record format, and found one more real defect: the
  floor raise recorded a restart without verifying heat-on. That was fixed
  too, and round three cleared the changed areas, with the cutover
  condition (the agent job disabled, so nothing else writes the night
  record) verified at cutover.

Every finding was checked against the source before being fixed or
refuted; the reviewer was wrong or partly wrong more than once, and right
about the two most serious defects.

## Files

| File | Role |
| --- | --- |
| `spa_adaptive_restart.py` | The controller. Shadow by default; flip `"mode"` to `"live"` in its state file to cut over. |
| `spa_control.py` | Verified pump control over the Gizwits classic API. Dry-run by default; writes require `--confirm` and are reported only on the pump's own read-back. |

### Stats file format (`spa-stats-latest.json`)

```json
{
  "ts": 1798600000,
  "online": true,
  "disabled": false,
  "parsed": {
    "temp_now": 88.0, "temp_set": 85,
    "power_on": true, "heater_on": false, "filter_on": false,
    "fault": null
  }
}
```

`fault` is `null` when healthy or a fault code string; a separate flags
field may ride along in normal samples and is *not* a fault. Heat status
codes from the pump: 0 off, 2 starting, 4 at target, 6 heating,
5 transitional — any non-zero code counts as on.

### Night record (`spa-night-state.json`)

Written by the evening routine; the controller maintains its own fields.
Key fields: `night_of`, `night_regime` (`off` / `floor90` / `hold96`),
`floor_f`, `setpoint_f` (morning target), `off_time`, `off_water_temp_f`,
`heater_seen_on` (seeded true on floor/hold nights — the heat is
intentionally on), `restart_time`, `human_off_detected`,
`override_detected`, `freeze_suspected`, `overnight_low_f`,
`morning_report_sent_for`.

### Evening plan (`spa-evening-plan.json`)

`for_date`, `answer` (`yes` / `no` / `not_sure` / `no_answer`),
`applied_target_f` (96 or 85, agreeing with the answer).

## Setup

1. Put both scripts in a folder; create a data directory (default
   `~/spa-adaptive-restart`) and a Gizwits token file for `spa_control.py`
   (`.gizwits_token.json` beside it, or `SPA_TOKEN_PATH`).
2. Arrange a 5-minute poller that writes the stats file, an evening
   routine that writes the plan and night record, and a 5-minute schedule
   (cron, systemd timer, or a hook runner) for the controller itself.
3. Set the timezone and heat rate in the controller for your pump and
   climate; re-measure the heat rate from your own history if you can.
4. Run in shadow mode until its morning comparisons match your existing
   routine on a night that actually starts the heat. Then flip the mode.

## License

MIT — see [LICENSE](LICENSE). Copyright (c) 2026 Scott Thatcher.

---

*Research you can trust.*

*Co-Researched & Co-Created With Muse*

*I set the direction, strategy, and approach for this work and worked iteratively with Muse (Henry) on the building and drafting. The reviewer stack described in the gate report above — mechanical scanners and three rounds of external code review, with every finding verified against the source — challenged and reviewed it before publication. I reviewed the findings, ruled on the changes, and revised the final version to match my judgment.*

*We collaborated across December 27–30, 2026: the deterministic port and its fixture tests on December 27, three shadow nights (one clean, one artifact found and fixed, one real start matched to the minute), the cutover on December 30, and the publication gate the same day. Active collaboration time on this piece was roughly two hours across those four days, from the session record; the wider spa-monitoring project it belongs to has run since November 2026 and is not totaled here.*
