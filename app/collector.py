#!/usr/bin/env python3
"""
Litter-Robot 5 / 5 Pro monitor + dashboard generator
====================================================
Adapted from sunitc-berk/Litter-Robot-Dashboard (built for LR4) to target the
LR5 Pro, whose data model is different and richer:

  * pylitterbot exposes the robot as a `LitterRobot5` (not `LitterRobot4`), so
    fault/attribute names differ.
  * `get_insight()` is NotImplementedError on LR5 — cycle history must be derived
    from `get_activities()`.
  * `get_activities()` returns dicts with per-visit detail the LR4 feed never had:
    `petIds` (Whisker's own cat attribution — no weight-guessing needed),
    `wasteType` (Urine/Feces), `petWeight` (centipounds, lb×100), `wasteWeight`
    (grams), and `duration` (seconds in the box).

Each run:
  1. pulls robot status + full activity archive + pet profiles/weights
  2. appends to CSV logs under DATA_DIR, de-duplicated:
       - lr5_status_MM-YYYY.csv   one status row per run, only when something changed
       - lr5_events_MM-YYYY.csv   one row per activity event, keyed by eventId
       - applog.csv               run journal (time, duration, ok/error)
  3. rebuilds dashboard.html from ALL accumulated CSV logs + the template

Credentials come from WHISKER_USERNAME / WHISKER_PASSWORD env vars.
Output/log directory comes from DATA_DIR (default: ./data). Template + chart.js
live next to this script.
"""
from __future__ import annotations

import asyncio
import csv
import glob
import json
import os
from datetime import datetime, timezone, timedelta
from pathlib import Path

ACTIVITY_LIMIT = int(os.environ.get("ACTIVITY_LIMIT", "2000"))
WEIGHT_HISTORY_LIMIT = 200
# Optional weight-veto: {pet_name: max_plausible_lb}. If a visit's scale weight
# exceeds a pet's max, an attribution to that pet is rejected (-> unidentified) —
# handy for a distinctly light/heavy cat the scale keeps confusing for another.
# Default: no veto.  e.g.  PET_WEIGHT_VETO='{"Smokey": 9.5}'
PET_WEIGHT_VETO = json.loads(os.environ.get("PET_WEIGHT_VETO", "{}"))

HERE = Path(__file__).resolve().parent
DATA_DIR = Path(os.environ.get("DATA_DIR", HERE / "data"))
TEMPLATE = HERE / "template.html"
OUTPUT = DATA_DIR / "dashboard.html"

# ── CSV schemas ──────────────────────────────────────────────────────────────
STATUS_FIELDS = [
    "snapshot_time", "name", "serial", "model", "online", "status",
    "litter_pct", "litter_state", "waste_drawer_pct", "drawer_full",
    "cycle_count", "cycle_capacity", "cycles_after_full", "scoops_saved",
    "last_pet_weight_lbs", "clean_wait_min", "sleep_enabled", "night_light_mode",
    "next_filter_date", "usb_fault", "gas_fault", "laser_dirty", "wifi_rssi", "firmware",
]
EVENT_FIELDS = [
    "event_id", "timestamp", "type", "subtype", "cat", "pet_id",
    "weight_lbs", "waste_type", "waste_g", "duration_s", "reassigned",
]


# ── helpers ──────────────────────────────────────────────────────────────────
def yn(v) -> str:
    return "N/A" if v is None else ("Yes" if v else "No")


def fmt(v) -> str:
    return "N/A" if v is None else str(v)


def _num(v):
    return "" if v is None else v


def _to_local_iso(dt: datetime) -> str:
    """ISO 'YYYY-MM-DDTHH:MM' in local time, from a tz-aware UTC datetime."""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone().strftime("%Y-%m-%dT%H:%M")


def _parse_ts(raw: str) -> datetime:
    """Parse a Whisker ISO timestamp (handles trailing Z and fractional seconds)."""
    s = (raw or "").replace("Z", "+00:00")
    return datetime.fromisoformat(s)


def status_log_path(dt: datetime) -> Path:
    return DATA_DIR / f"lr5_status_{dt.month:02d}-{dt.year}.csv"


def event_log_path(dt: datetime) -> Path:
    return DATA_DIR / f"lr5_events_{dt.month:02d}-{dt.year}.csv"


def _read_existing(path: Path) -> "list[dict]":
    if not path.exists():
        return []
    with path.open("r", newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def _append_rows(path: Path, fields: "list[str]", rows: "list[dict]") -> None:
    new_file = not path.exists()
    with path.open("a", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fields)
        if new_file:
            w.writeheader()
        for row in rows:
            w.writerow({k: row.get(k, "") for k in fields})


def _same_status(a: dict, b: dict) -> bool:
    return all(str(a.get(k, "")) == str(b.get(k, ""))
               for k in STATUS_FIELDS if k != "snapshot_time")


def append_status(row: dict) -> int:
    dt = datetime.strptime(row["snapshot_time"], "%Y-%m-%d %H:%M:%S")
    path = status_log_path(dt)
    existing = _read_existing(path)
    if existing and _same_status(existing[-1], row):
        return 0
    _append_rows(path, STATUS_FIELDS, [row])
    return 1


# Fields that can change after an event is first logged — i.e. when you reassign
# a visit in the Whisker app (or via the API). The rest (type/timestamp) are fixed.
RECONCILE_FIELDS = ["cat", "pet_id", "weight_lbs", "waste_type", "reassigned"]


def _write_all(path: Path, rows: "list[dict]") -> None:
    rows = sorted(rows, key=lambda r: r.get("timestamp", ""))
    with path.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=EVENT_FIELDS)
        w.writeheader()
        for r in rows:
            w.writerow({k: r.get(k, "") for k in EVENT_FIELDS})


def append_events(events: "list[dict]") -> "tuple[int, int]":
    """Upsert events into the monthly file for each event's timestamp, keyed by
    event_id. New events are added; events seen before whose attribution changed
    (a reassignment in the Whisker app/API) are UPDATED in place. Rows already on
    disk but absent from this pull are kept (history beyond the fetch window).
    Returns (added, updated)."""
    by_file: "dict[Path, list[dict]]" = {}
    for ev in events:
        dt = datetime.strptime(ev["timestamp"], "%Y-%m-%d %H:%M:%S")
        by_file.setdefault(event_log_path(dt), []).append(ev)
    added = updated = 0
    for path, group in by_file.items():
        by_id = {r.get("event_id", ""): r for r in _read_existing(path)}
        dirty = False
        for ev in group:
            eid = ev["event_id"]
            cur = by_id.get(eid)
            if cur is None:
                by_id[eid] = ev
                added += 1
                dirty = True
            elif any(str(cur.get(k, "")) != str(ev.get(k, "")) for k in RECONCILE_FIELDS):
                for k in RECONCILE_FIELDS:
                    cur[k] = ev.get(k, "")
                updated += 1
                dirty = True
        if dirty:
            _write_all(path, list(by_id.values()))
    return added, updated


# ── app-run log ──────────────────────────────────────────────────────────────
def _append_applog(start: datetime, status: str, error: str = "") -> None:
    try:
        path = DATA_DIR / "applog.csv"
        new_file = not path.exists()
        dur = (datetime.now() - start).total_seconds()
        with path.open("a", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            if new_file:
                w.writerow(["run_time", "duration_sec", "status", "error"])
            w.writerow([start.strftime("%Y-%m-%d %H:%M:%S"), f"{dur:.1f}", status,
                        " ".join(str(error).split())[:400]])
    except Exception:
        pass


# ── collection ───────────────────────────────────────────────────────────────
def _clean_name(raw: str) -> str:
    """'felix' -> 'Felix', 'Luna ' -> 'Luna', 'Mr Bigglesworth' -> 'Mr'."""
    first = (raw or "").strip().split()[0] if (raw or "").strip() else "Unknown"
    return first[:1].upper() + first[1:]


async def collect() -> dict:
    """Connect to Whisker, append to CSV logs, and return the live pet roster
    (id -> profile) for dashboard generation."""
    from pylitterbot import Account

    acc = Account()
    await acc.connect(
        username=os.environ["WHISKER_USERNAME"],
        password=os.environ["WHISKER_PASSWORD"],
        load_robots=True, load_pets=True,
    )
    try:
        pets = {}
        for p in acc.pets:
            pets[p.id] = {
                "id": p.id,
                "name": _clean_name(p.name),
                "sex": "male" if str(getattr(p, "gender", "")).lower().startswith("m") else "female",
                "birth": str(p.birthday) if getattr(p, "birthday", None) else "",
                "breed": (p.breeds[0].replace("_", " ").title() if getattr(p, "breeds", None) else ""),
            }

        if not acc.robots:
            return {"pets": pets, "robot": None}
        robot = acc.robots[0]

        run_ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        status_row = {
            "snapshot_time": run_ts,
            "name": robot.name,
            "serial": robot.serial,
            "model": robot.model,
            "online": yn(robot.is_online),
            "status": fmt(robot.status_text),
            "litter_pct": "" if robot.litter_level is None else round(robot.litter_level),
            "litter_state": fmt(robot.litter_level_state),
            "waste_drawer_pct": _num(robot.waste_drawer_level),
            "drawer_full": yn(robot.is_waste_drawer_full),
            "cycle_count": _num(robot.cycle_count),
            "cycle_capacity": _num(robot.cycle_capacity),
            "cycles_after_full": _num(robot.cycles_after_drawer_full),
            "scoops_saved": _num(robot.scoops_saved_count),
            "last_pet_weight_lbs": _num(robot.pet_weight),
            "clean_wait_min": _num(robot.clean_cycle_wait_time_minutes),
            "sleep_enabled": yn(robot.sleep_mode_enabled),
            "night_light_mode": fmt(robot.night_light_mode),
            "next_filter_date": (robot.next_filter_replacement_date.astimezone().strftime("%Y-%m-%d")
                                 if getattr(robot, "next_filter_replacement_date", None) else ""),
            "usb_fault": yn(getattr(robot, "is_usb_fault_detected", None)),
            "gas_fault": yn(getattr(robot, "is_gas_sensor_fault_detected", None)),
            "laser_dirty": yn(getattr(robot, "is_laser_dirty", None)),
            "wifi_rssi": _num(getattr(robot, "wifi_rssi", None)),
            "firmware": fmt(robot.firmware),
        }
        n_status = append_status(status_row)

        # activity events — the rich LR5 feed
        events = []
        try:
            acts = await robot.get_activities(limit=ACTIVITY_LIMIT)
        except Exception:
            acts = []
        for a in acts:
            if not isinstance(a, dict):
                continue
            eid = a.get("eventId") or a.get("messageId")
            ts = a.get("timestamp")
            if not eid or not ts:
                continue
            try:
                local = _parse_ts(ts).astimezone()
            except Exception:
                continue
            pet_ids = a.get("petIds") or []
            pet_id = pet_ids[0] if pet_ids else ""
            cat = pets.get(pet_id, {}).get("name", "") if pet_id else ""
            pw = a.get("petWeight")
            weight = round(pw / 100.0, 2) if isinstance(pw, (int, float)) and pw else ""
            events.append({
                "event_id": eid,
                "timestamp": local.strftime("%Y-%m-%d %H:%M:%S"),
                "type": a.get("type", ""),
                "subtype": a.get("subtype") or "",
                "cat": cat,
                "pet_id": pet_id,
                "weight_lbs": weight,
                "waste_type": a.get("wasteType") or "",
                "waste_g": _num(a.get("wasteWeight")),
                "duration_s": _num(a.get("duration")),
                "reassigned": yn(a.get("isReassigned")),
            })
        added, updated = append_events(events)

        # join scale visits to the camera's PawPrint ID (better than weight-guessing)
        cam = _load_cam()
        fresh = await _camera_attribution(robot, acts)
        cam.update(fresh)            # additive upsert — never wipes older attributions
        _save_cam(cam)

        print(f"  status: pulled 1, appended {n_status} | events: pulled {len(events)}, "
              f"+{added} new / {updated} reattributed | camera IDs: {len(fresh)} fresh / {len(cam)} total")
        return {"pets": pets, "robot": status_row}
    finally:
        await acc.disconnect()


# ── dashboard build ──────────────────────────────────────────────────────────
def _all_events() -> "list[dict]":
    rows = []
    for fn in glob.glob(str(DATA_DIR / "lr5_events_*.csv")):
        rows.extend(_read_existing(Path(fn)))
    return rows


# Manual attribution overrides — OUR source of truth, since Whisker's API does not
# expose user corrections. Maps event_id -> {"cat": "<name or ''>", "drop_weight": bool}.
# "" cat = unidentified. drop_weight blanks a bogus partial-scale weight so it doesn't
# pollute the reassigned cat's weight trend. Lives in DATA_DIR (persisted), curated via the UI.
OVERRIDES_FILE = DATA_DIR / "overrides.json"


def _load_overrides() -> dict:
    if OVERRIDES_FILE.exists():
        try:
            return json.loads(OVERRIDES_FILE.read_text(encoding="utf-8"))
        except Exception as exc:
            print(f"  overrides.json unreadable, ignoring: {exc}")
    return {}


def _save_overrides(ov: dict) -> None:
    OVERRIDES_FILE.write_text(json.dumps(ov, indent=2), encoding="utf-8")


def set_override(event_id: str, cat: str, note: str = "", ignore: bool = False) -> None:
    """Record a manual attribution: a cat name, '' for unidentified, or ignore=True
    to mark it 'not a real visit' (excluded from all stats). Used by the dashboard's
    confirm-from-video flow."""
    ov = _load_overrides()
    entry = {"ignore": True} if ignore else {"cat": cat}
    if note:
        entry["_note"] = note
    ov[event_id] = entry
    _save_overrides(ov)


def clear_override(event_id: str) -> None:
    ov = _load_overrides()
    if ov.pop(event_id, None) is not None:
        _save_overrides(ov)


def find_event(event_id: str) -> "dict | None":
    for fn in glob.glob(str(DATA_DIR / "lr5_events_*.csv")):
        for r in _read_existing(Path(fn)):
            if r.get("event_id") == event_id:
                return r
    return None


def _apply_overrides(events: "list[dict]", overrides: dict) -> int:
    n = 0
    for ev in events:
        ov = overrides.get(ev.get("event_id", ""))
        if not ov:
            continue
        if "cat" in ov:
            ev["cat"] = ov["cat"]
            ev["pet_id"] = ""          # override severs the original (wrong) petId link
        if ov.get("drop_weight"):
            ev["weight_lbs"] = ""
        n += 1
    return n


# ── camera PawPrint attribution ──────────────────────────────────────────────
# Whisker attributes visits by the *scale* (weight guess — can't tell an 11.4 cat
# from an 11.6 one). The *camera's* PawPrint vision ID is far better, so we join
# each scale visit to its nearest camera clip and use the camera's pet. Persisted
# in cam_attrib.json (event_id -> cleaned name), additive — never wiped.
CAMERA_DAYS = int(os.environ.get("CAMERA_DAYS", "5"))
CAM_WINDOW = int(os.environ.get("CAM_MATCH_WINDOW_SEC", "180"))  # clip ↔ visit max gap
CAM_FILE = DATA_DIR / "cam_attrib.json"


def _load_cam() -> dict:
    if CAM_FILE.exists():
        try:
            return json.loads(CAM_FILE.read_text(encoding="utf-8"))
        except Exception:
            return {}
    return {}


def _save_cam(d: dict) -> None:
    CAM_FILE.write_text(json.dumps(d, indent=0, sort_keys=True), encoding="utf-8")


async def _camera_attribution(robot, acts: list) -> dict:
    """Map PET_VISIT event_id -> camera PawPrint name (cleaned), for visits with an
    identified camera clip within CAM_WINDOW seconds. Pulls only the recent
    CAMERA_DAYS UTC buckets, so cost stays bounded as history grows."""
    out: dict = {}
    try:
        today = datetime.now(timezone.utc).date()
        clips = {}
        for i in range(CAMERA_DAYS + 1):
            d = (today - timedelta(days=i)).strftime("%Y-%m-%d")
            for c in await robot.get_camera_videos(date=d):
                clips[getattr(c, "id", None) or id(c)] = c
    except Exception as exc:
        print(f"  camera pull failed (keeping prior attributions): {exc}")
        return out

    cam = []  # (utc_dt, [names])
    for c in clips.values():
        ts = getattr(c, "created_at", None)
        if ts is None:
            continue
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
        raw = getattr(c, "raw", {}) or {}
        names = [p.get("petName", "") for p in raw.get("petDetections", []) if p.get("petName")]
        if names:
            cam.append((ts, names))
    cam.sort(key=lambda x: x[0])
    if not cam:
        return out

    for a in acts:
        if not isinstance(a, dict) or a.get("type") != "PET_VISIT":
            continue
        eid = a.get("eventId") or a.get("messageId")
        ts = a.get("timestamp")
        if not eid or not ts:
            continue
        try:
            vt = _parse_ts(ts)
        except Exception:
            continue
        if vt.tzinfo is None:
            vt = vt.replace(tzinfo=timezone.utc)
        best_names, best_gap = None, CAM_WINDOW + 1
        for ct, names in cam:
            gap = abs((ct - vt).total_seconds())
            if gap < best_gap:
                best_gap, best_names = gap, names
        if best_names and best_gap <= CAM_WINDOW:
            out[eid] = _clean_name(best_names[0])
    return out


def _latest_status() -> dict:
    latest = {}
    for fn in glob.glob(str(DATA_DIR / "lr5_status_*.csv")):
        for r in _read_existing(Path(fn)):
            t = r.get("snapshot_time", "")
            if not latest or t > latest.get("snapshot_time", ""):
                latest = r
    return latest


def build_dashboard(pets: dict) -> dict:
    """Rebuild dashboard.html from accumulated CSV logs. `pets` is the live roster
    (id -> profile); falls back to names already in the event logs if absent."""
    if not TEMPLATE.exists():
        raise FileNotFoundError(f"template missing: {TEMPLATE}")

    events = _all_events()
    # Resolve each visit's cat by signal priority and record the source on `_src`:
    #   override > weight-veto > camera PawPrint > scale weight-guess.
    cam = _load_cam()
    overrides = _load_overrides()
    n_cam = n_ov = n_veto = 0
    for ev in events:
        if ev.get("type") != "PET_VISIT":
            continue
        eid = ev.get("event_id", "")
        src = "scale" if ev.get("cat") else "none"
        cc = cam.get(eid)
        if cc:
            if cc != ev.get("cat", ""):
                n_cam += 1
            ev["cat"] = cc
            ev["pet_id"] = ""
            src = "camera"
        ov = overrides.get(eid)
        if ov:
            if ov.get("ignore"):
                ev["_ignore"] = True       # not a real cat visit (setup noise, false trigger)
                ev["cat"] = ""
                src = "ignored"
            elif "cat" in ov:
                ev["cat"] = ov["cat"]
                ev["pet_id"] = ""
            if ov.get("drop_weight"):
                ev["weight_lbs"] = ""
            if src != "ignored":
                src = "override"
            n_ov += 1
        else:
            # Weight-veto: if a visit's weight exceeds the attributed pet's configured
            # max, the attribution can't be right (the sensors confused two cats).
            try:
                w = float(ev.get("weight_lbs") or 0)
            except ValueError:
                w = 0.0
            mx = PET_WEIGHT_VETO.get(ev.get("cat", ""))
            if mx is not None and w > float(mx):
                ev["cat"] = ""
                src = "veto"
                n_veto += 1
        ev["_src"] = src
    if n_cam or n_ov or n_veto:
        print(f"  attribution: {n_cam} camera, {n_ov} override, {n_veto} weight-veto")
    status = _latest_status()

    # roster: prefer live pet profiles; ensure every cat seen in events appears
    roster = {p["name"]: dict(p) for p in pets.values()}
    for ev in events:
        c = ev.get("cat", "")
        if c and c not in roster:
            roster[c] = {"name": c, "sex": "female", "birth": "", "breed": ""}

    # per-cat aggregates
    for r in roster.values():
        r.update(weights=[], visits=0, urine=0, feces=0, cur="", lastISO="")

    visits = []          # real PET_VISITs — drive timeline/leaderboard/cat stats
    review = []          # ALL PET_VISITs incl. ignored — drive the Review panel
    cycles_by_day = {}   # date -> clean-cycle count
    for ev in sorted(events, key=lambda e: e.get("timestamp", "")):
        typ = ev.get("type", "")
        ts = ev.get("timestamp", "")
        if not ts:
            continue
        try:
            dt = datetime.strptime(ts, "%Y-%m-%d %H:%M:%S")
        except Exception:
            continue
        dt_iso = dt.strftime("%Y-%m-%dT%H:%M")

        if typ == "CYCLE_COMPLETED":
            d = dt.strftime("%Y-%m-%d")
            cycles_by_day[d] = cycles_by_day.get(d, 0) + 1
        elif typ == "PET_VISIT":
            cat = ev.get("cat", "")
            waste = ev.get("waste_type", "")
            try:
                w = float(ev.get("weight_lbs") or 0) or None
            except ValueError:
                w = None
            try:
                dur = int(float(ev.get("duration_s") or 0)) or None
            except ValueError:
                dur = None
            ignored = bool(ev.get("_ignore"))
            visit = {"dt": dt_iso, "cat": cat, "weight": w, "waste": waste, "dur": dur,
                     "id": ev.get("event_id", ""), "src": ev.get("_src", ""),
                     "ignored": ignored}
            review.append(visit)
            if ignored:
                continue          # not a real visit — keep out of every stat/chart
            visits.append(visit)
            if cat in roster:
                rr = roster[cat]
                rr["visits"] += 1
                if waste == "Urine":
                    rr["urine"] += 1
                elif waste == "Feces":
                    rr["feces"] += 1
                if w:
                    rr["weights"].append({"dt": dt_iso, "w": round(w, 2)})
                    rr["cur"] = round(w, 2)
                    rr["lastISO"] = dt_iso

    # continuous daily cycle axis (fill gaps with 0)
    cycles = []
    if cycles_by_day:
        days = sorted(cycles_by_day)
        d0 = datetime.strptime(days[0], "%Y-%m-%d").date()
        d1 = datetime.strptime(days[-1], "%Y-%m-%d").date()
        d = d0
        while d <= d1:
            k = d.strftime("%Y-%m-%d")
            cycles.append({"date": k, "n": cycles_by_day.get(k, 0)})
            d += timedelta(days=1)

    # order cats by birthday (oldest first) for stable card order
    cats = sorted(roster.values(), key=lambda c: c.get("birth") or "9999")

    def s_int(key, default=0):
        try:
            return int(float(status.get(key) or default))
        except (ValueError, TypeError):
            return default

    robot = {
        "name": status.get("name", "Litter-Robot 5 Pro"),
        "model": status.get("model", ""),
        "online": status.get("online") == "Yes",
        "status": status.get("status", ""),
        "litter": s_int("litter_pct"),
        # strip enum prefix: 'LitterLevelState.OPTIMAL' -> 'Optimal'
        "litterState": (status.get("litter_state", "") or "").split(".")[-1].title(),
        "drawer": s_int("waste_drawer_pct"),
        "drawerFull": status.get("drawer_full") == "Yes",
        "cycles": s_int("cycle_count"),
        "capacity": s_int("cycle_capacity", 30),
        "scoops": s_int("scoops_saved"),
        "lastWeight": status.get("last_pet_weight_lbs", ""),
        "firmware": status.get("firmware", ""),
        "sleep": status.get("sleep_enabled") == "Yes",
        "nextFilter": status.get("next_filter_date", ""),
        "snapshot": status.get("snapshot_time", ""),
    }

    now = datetime.now()
    boot = {
        "generated": now.strftime("%a, %b %-d %Y · %-I:%M %p"),
        "now": now.strftime("%Y-%m-%dT%H:%M:%S"),
        "robot": robot,
        "cats": cats,
        "visits": list(reversed(visits)),   # newest first (real visits only)
        "review": list(reversed(review)),   # all visits incl. ignored, for Review panel
        "cycles": cycles,
    }

    html = TEMPLATE.read_text(encoding="utf-8").replace(
        "__BOOT_JSON__", json.dumps(boot))
    OUTPUT.write_text(html, encoding="utf-8")
    return {"output": str(OUTPUT), "events": len(events), "visits": len(visits),
            "cats": len(cats), "cycle_days": len(cycles)}


async def run_once() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    start = datetime.now()
    st, err = "ok", ""
    try:
        result = await collect()
        info = build_dashboard(result["pets"])
        print(f"  dashboard: {info['output']} — {info['events']} events, "
              f"{info['visits']} visits, {info['cats']} cats, {info['cycle_days']} cycle-days")
    except BaseException as exc:
        st, err = "error", f"{type(exc).__name__}: {exc}"
        raise
    finally:
        _append_applog(start, st, err)


if __name__ == "__main__":
    asyncio.run(run_once())
