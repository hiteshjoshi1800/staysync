"""StaySync core domain engine, SQLite persistence, and optional live weather sync.

Zero external dependencies (Python 3.8+ standard library only).
"""

from __future__ import annotations

import json
import math
import os
import queue
import sqlite3
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from contextlib import closing
from copy import deepcopy
from datetime import datetime

DB_PATH = os.environ.get(
    "DB_PATH",
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "staysync.db"),
)

BASE_ETA = 22 * 60 + 10  # 22:10 scheduled check-in (minutes from midnight)
RATE_PER_ROOM = 3200  # Rs per room per night
PLANNED_ROOMS = 4
PLANNED_GROUP_SIZE = 8
MEAL_COST_PER_GUEST = 480  # Rs dinner cost estimate per cover
LINEN_PACK_COST = 160

WEATHER_PRESETS = {
    "clear": {
        "condition": "clear",
        "label": "Clear skies",
        "temp_c": 26,
        "wind_kmh": 11,
        "precip_mm": 0.0,
        "severity": 0,
        "advisory": "Normal road & rail transfer conditions.",
        "source": "simulated",
    },
    "rain": {
        "condition": "rain",
        "label": "Heavy rain",
        "temp_c": 22,
        "wind_kmh": 28,
        "precip_mm": 18.4,
        "severity": 1,
        "advisory": "Expect +15-25 min station/airport transfer time. Keep umbrellas & dry towels at porch.",
        "source": "simulated",
    },
    "fog": {
        "condition": "fog",
        "label": "Dense fog",
        "temp_c": 12,
        "wind_kmh": 6,
        "precip_mm": 0.2,
        "severity": 2,
        "advisory": "Low visibility impacting rail signals & runway ops. Prepare delayed arrival protocol.",
        "source": "simulated",
    },
    "storm": {
        "condition": "storm",
        "label": "Severe thunderstorm",
        "temp_c": 20,
        "wind_kmh": 62,
        "precip_mm": 42.0,
        "severity": 3,
        "advisory": "High disruption alert. Cab surge likely, power backup & indoor drop-off bay staged.",
        "source": "simulated",
    },
}

ROOM_INVENTORY_TEMPLATE = [
    {"id": "201", "type": "Deluxe Twin", "floor": 2, "status": "ready", "assigned": True, "housekeeper": "Meera"},
    {"id": "202", "type": "Deluxe Twin", "floor": 2, "status": "ready", "assigned": True, "housekeeper": "Meera"},
    {"id": "203", "type": "Deluxe King", "floor": 2, "status": "ready", "assigned": True, "housekeeper": "Ravi"},
    {"id": "204", "type": "Deluxe King", "floor": 2, "status": "ready", "assigned": True, "housekeeper": "Ravi"},
    {"id": "205", "type": "Flex Reserve", "floor": 2, "status": "available", "assigned": False, "housekeeper": "Sana"},
    {"id": "206", "type": "Flex Reserve", "floor": 2, "status": "available", "assigned": False, "housekeeper": "Sana"},
    {"id": "207", "type": "Suite Overflow", "floor": 3, "status": "available", "assigned": False, "housekeeper": "Arjun"},
    {"id": "208", "type": "Suite Overflow", "floor": 3, "status": "available", "assigned": False, "housekeeper": "Arjun"},
]

DEFAULT_STATE = {
    "booking_ref": "SS-2026-884",
    "group_name": "Aarav & Friends (8 guests)",
    "mode": "train",  # train | flight
    "ref": "12951 Rajdhani Express",
    "origin": "Mumbai Central (MMCT)",
    "destination": "Jaipur Jn (JP)",
    "city": "Jaipur",
    "hotel_name": "StaySync Heritage Inn",
    "status": "on_time",  # on_time | delayed | cancelled | diverted
    "delay": 0,
    "size": PLANNED_GROUP_SIZE,
    "weather": deepcopy(WEATHER_PRESETS["clear"]),
    "votes": {},
    "voters": {},  # option_id -> [voter names]
    "consensus_plan": None,
    "ticket_acks": {},  # ticket_key -> {"status": "pending"|"in_progress"|"done", "by": str, "at": str}
    "room_overrides": {},  # room_id -> status
    "note": "",
    "last_source": "SYSTEM",
    "updated_at": "",
    "log": [],
}


def hhmm(minutes: int) -> str:
    m = int(minutes) % 1440
    return f"{m // 60:02d}:{m % 60:02d}"


def dur(minutes: int) -> str:
    m = int(minutes)
    if m <= 0:
        return "0 min"
    if m < 60:
        return f"{m} min"
    hrs, rem = divmod(m, 60)
    return f"{hrs}h {rem}m" if rem else f"{hrs}h"


def now_str() -> str:
    return datetime.now().strftime("%H:%M:%S")


def _wmo_to_weather(code: int, temp: float, wind: float, precip: float) -> dict:
    if code >= 95:
        preset = deepcopy(WEATHER_PRESETS["storm"])
        preset["label"] = "Thunderstorm (live)"
    elif code in (45, 48):
        preset = deepcopy(WEATHER_PRESETS["fog"])
        preset["label"] = "Fog / mist (live)"
    elif code in (51, 53, 55, 56, 57, 61, 63, 65, 66, 67, 80, 81, 82):
        preset = deepcopy(WEATHER_PRESETS["rain"])
        preset["label"] = "Rain / showers (live)"
        if code in (65, 82) or precip >= 15:
            preset["severity"] = 2
            preset["label"] = "Heavy rain (live)"
    elif code in (71, 73, 75, 77, 85, 86):
        preset = deepcopy(WEATHER_PRESETS["storm"])
        preset["label"] = "Snowfall (live)"
        preset["severity"] = 2
    else:
        preset = deepcopy(WEATHER_PRESETS["clear"])
        preset["label"] = "Clear / partly cloudy (live)" if code <= 3 else f"Cloudy (live)"
    preset["temp_c"] = round(float(temp), 1)
    preset["wind_kmh"] = round(float(wind), 1)
    preset["precip_mm"] = round(float(precip), 1)
    preset["source"] = "open-meteo"
    return preset


def fetch_live_weather(city: str, timeout: float = 4.0) -> dict:
    """Fetch live weather from Open-Meteo (free, no API key). Raises on failure."""
    q = urllib.parse.urlencode({"name": city, "count": 1, "language": "en", "format": "json"})
    geo_url = f"https://geocoding-api.open-meteo.com/v1/search?{q}"
    req = urllib.request.Request(geo_url, headers={"User-Agent": "StaySync/2.0"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        geo = json.loads(resp.read().decode("utf-8"))
    results = geo.get("results") or []
    if not results:
        raise ValueError(f"City not found: {city}")
    lat = results[0]["latitude"]
    lon = results[0]["longitude"]
    resolved = results[0].get("name", city)
    w_params = urllib.parse.urlencode(
        {
            "latitude": lat,
            "longitude": lon,
            "current": "temperature_2m,precipitation,weather_code,wind_speed_10m",
            "timezone": "auto",
        }
    )
    w_url = f"https://api.open-meteo.com/v1/forecast?{w_params}"
    req2 = urllib.request.Request(w_url, headers={"User-Agent": "StaySync/2.0"})
    with urllib.request.urlopen(req2, timeout=timeout) as resp2:
        data = json.loads(resp2.read().decode("utf-8"))
    cur = data.get("current") or {}
    weather = _wmo_to_weather(
        int(cur.get("weather_code", 0)),
        float(cur.get("temperature_2m", 24)),
        float(cur.get("wind_speed_10m", 10)),
        float(cur.get("precipitation", 0)),
    )
    weather["city"] = resolved
    weather["fetched_at"] = now_str()
    return weather


class EventBroker:
    """Thread-safe in-process pub/sub broker powering Server-Sent Events."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._subscribers: list[queue.Queue] = []

    def subscribe(self) -> queue.Queue:
        q: queue.Queue = queue.Queue(maxsize=32)
        with self._lock:
            self._subscribers.append(q)
        return q

    def unsubscribe(self, q: queue.Queue) -> None:
        with self._lock:
            if q in self._subscribers:
                self._subscribers.remove(q)

    def publish(self, event_name: str, payload: dict) -> None:
        message = (event_name, payload)
        with self._lock:
            dead = []
            for q in self._subscribers:
                try:
                    q.put_nowait(message)
                except queue.Full:
                    dead.append(q)
            for q in dead:
                if q in self._subscribers:
                    self._subscribers.remove(q)

    @property
    def subscriber_count(self) -> int:
        with self._lock:
            return len(self._subscribers)


class StaySyncStore:
    """Thread-safe state manager backed by SQLite so disruptions survive restarts."""

    def __init__(self, db_path: str = DB_PATH) -> None:
        self.db_path = db_path
        self._lock = threading.RLock()
        self.broker = EventBroker()
        self._init_db()
        self.state = self._load_state()
        if not self.state.get("log"):
            self._append_log("SYSTEM", "StaySync Event Bus online. Traveler & Hotel systems linked.")
            self._save_state()

    def _connect(self) -> sqlite3.Connection:
        parent = os.path.dirname(os.path.abspath(self.db_path))
        if parent and not os.path.exists(parent):
            os.makedirs(parent, exist_ok=True)
        conn = sqlite3.connect(self.db_path, timeout=5)
        conn.execute("PRAGMA journal_mode=WAL;")
        return conn

    def _init_db(self) -> None:
        with closing(self._connect()) as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS kv_state (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL,
                    updated_at REAL NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS event_history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts TEXT NOT NULL,
                    src TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    msg TEXT NOT NULL,
                    created_at REAL NOT NULL
                )
                """
            )
            conn.commit()

    def _load_state(self) -> dict:
        with closing(self._connect()) as conn:
            row = conn.execute("SELECT value FROM kv_state WHERE key='current'").fetchone()
        state = deepcopy(DEFAULT_STATE)
        if row:
            try:
                saved = json.loads(row[0])
                for k, v in saved.items():
                    if k == "weather" and isinstance(v, dict):
                        merged = deepcopy(DEFAULT_STATE["weather"])
                        merged.update(v)
                        state["weather"] = merged
                    else:
                        state[k] = v
            except (ValueError, TypeError):
                pass
        state["updated_at"] = state.get("updated_at") or now_str()
        return state

    def _save_state(self) -> None:
        self.state["updated_at"] = now_str()
        payload = json.dumps(self.state)
        with closing(self._connect()) as conn:
            conn.execute(
                "INSERT OR REPLACE INTO kv_state (key, value, updated_at) VALUES (?, ?, ?)",
                ("current", payload, time.time()),
            )
            conn.commit()

    def _append_log(self, src: str, msg: str, kind: str = "info") -> None:
        entry = {"t": now_str(), "src": src, "kind": kind, "msg": msg}
        self.state.setdefault("log", []).insert(0, entry)
        del self.state["log"][60:]
        with closing(self._connect()) as conn:
            conn.execute(
                "INSERT INTO event_history (ts, src, kind, msg, created_at) VALUES (?, ?, ?, ?, ?)",
                (entry["t"], src, kind, msg, time.time()),
            )
            conn.commit()

    def _compute_snapshot(self) -> dict:
        s = self.state
        d = int(s.get("delay", 0))
        n = int(s.get("size", PLANNED_GROUP_SIZE))
        mode = s.get("mode", "train")
        status = s.get("status", "on_time")
        weather = s.get("weather") or deepcopy(WEATHER_PRESETS["clear"])
        w_sev = int(weather.get("severity", 0))
        w_buffer = 0 if w_sev == 0 else 15 if w_sev == 1 else 25 if w_sev == 2 else 40

        effective_delay = d
        if status == "cancelled":
            effective_delay = max(d, 480)
        elif status == "diverted":
            effective_delay = max(d, 150)
        effective_delay_with_weather = effective_delay + w_buffer

        eta_min = BASE_ETA + effective_delay_with_weather
        next_day = eta_min >= 1440

        # Logistic no-show probability adjusted for cancellation, weather, and diversion
        p = 1.0 / (1.0 + math.exp(-(effective_delay - 165) / 42))
        if eta_min > 1500:
            p += 0.14
        if w_sev >= 2:
            p += 0.06 * (w_sev - 1)
        if status == "diverted":
            p += 0.10
        if status == "cancelled":
            p = max(p, 0.86)
        p = round(min(0.97, max(0.02, p)), 3)

        rooms_needed = max(1, math.ceil(n / 2))
        delta_rooms = rooms_needed - PLANNED_ROOMS

        if status == "cancelled":
            band = 3
        elif effective_delay_with_weather < 30:
            band = 0
        elif effective_delay_with_weather < 90:
            band = 1
        elif effective_delay_with_weather < 180:
            band = 2
        else:
            band = 3

        disrupted = band > 0 or delta_rooms != 0 or w_sev > 0 or status in ("cancelled", "diverted")
        mode_label = "Flight" if mode == "flight" else "Train"
        ref = s.get("ref") or ("AI-865" if mode == "flight" else "12951 Rajdhani Express")

        # Auto-dispatched hotel operations tickets
        tickets = []
        acks = s.get("ticket_acks", {})

        def add_ticket(key: str, dept: str, title: str, msg: str, severity: str = "normal", sla_min: int = 15):
            ack = acks.get(key, {})
            tickets.append(
                {
                    "id": key,
                    "k": dept,
                    "t": title,
                    "m": msg,
                    "severity": severity,
                    "sla_min": sla_min,
                    "ack_status": ack.get("status", "pending"),
                    "ack_by": ack.get("by", ""),
                    "ack_at": ack.get("at", ""),
                }
            )

        if not disrupted:
            add_ticket(
                "HOLD",
                "SYNC",
                "All systems aligned",
                f"{mode_label} {ref} on schedule. Rooms 201-204 ready for {hhmm(eta_min)} check-in.",
                "ok",
                0,
            )

        if status == "cancelled":
            add_ticket(
                "CANCEL",
                "DESK",
                "Cancellation rescue active",
                f"{mode_label} {ref} cancelled. Hold {rooms_needed} rooms 2h pending group vote, waive early no-show fee, prepare next-day credit.",
                "critical",
                5,
            )
        elif status == "diverted":
            add_ticket(
                "DIVERT",
                "DESK",
                "Diversion transfer alert",
                f"{mode_label} {ref} diverted. Confirm alternate terminal transfer & revise check-in to {hhmm(eta_min)}.",
                "high",
                10,
            )
        elif band >= 1:
            add_ticket(
                "DESK",
                "DESK",
                "Front desk ETA shifted",
                f"{mode_label} {ref} delayed {dur(effective_delay)}. Revised ETA {hhmm(eta_min)}{' (+1 day)' if next_day else ''}. Night receptionist notified.",
                "warn" if band == 1 else "high",
                10,
            )

        if band >= 1 or delta_rooms != 0:
            if status == "cancelled":
                kitchen_msg = f"Pause hot dinner for {n} covers immediately. Hold dry welcome kits & switch stock to breakfast shift."
                kitchen_sev = "high"
            elif band >= 2:
                kitchen_msg = f"Convert {n} dinner covers to packed hot-box meals + tea flask. Shift kitchen cleanup +{dur(min(effective_delay, 180))}."
                kitchen_sev = "warn"
            else:
                kitchen_msg = f"Hold {n} dinner covers until {hhmm(eta_min - 15)}. Re-time chef prep to avoid cold food & waste."
                kitchen_sev = "normal"
            add_ticket("KITCHEN", "KITCHEN", "Food & meal prep sync", kitchen_msg, kitchen_sev, 15)

        if band >= 2 or status in ("cancelled", "diverted"):
            hold_until = hhmm(eta_min + 60)
            add_ticket(
                "ROOMS",
                "ROOMS",
                "Room hold & self check-in",
                f"Lock {rooms_needed} room(s) until {hold_until}. Auto-issue digital key & WhatsApp self check-in pass.",
                "high" if band == 3 else "warn",
                10,
            )
            add_ticket(
                "HKP",
                "HKP",
                "Housekeeping reschedule",
                f"Shift turn-down & AC pre-cool for {rooms_needed} room(s) to {hhmm(eta_min - 45)} so rooms stay fresh on arrival.",
                "normal",
                20,
            )

        if w_sev >= 1:
            add_ticket(
                "WEATHER",
                "CONCIERGE",
                f"Weather protocol · {weather['label']}",
                weather["advisory"] + (f" Added +{w_buffer}m ETA buffer." if w_buffer else ""),
                "critical" if w_sev >= 3 else "warn",
                15,
            )

        if delta_rooms < 0:
            freed = abs(delta_rooms)
            add_ticket(
                "GROUP_SHRINK",
                "INVENTORY",
                "Group shrank · rooms freed",
                f"Release {freed} room(s) back to OTA inventory now. Cut {freed * 2} amenity & linen packs to stop waste.",
                "normal",
                10,
            )
        elif delta_rooms > 0:
            extra = delta_rooms
            add_ticket(
                "GROUP_GROW",
                "INVENTORY",
                "Group grew · extra capacity",
                f"Allocate {extra} extra room(s) from Flex Reserve. Add {extra * 2} linen/towel kits & welcome drinks.",
                "high",
                10,
            )

        if band >= 2 or delta_rooms > 0 or w_sev >= 2:
            if band >= 3 or status == "cancelled":
                staff_msg = "Extend 1 night desk + 1 bell attendant shift by 3h. Keep 1 standby cab partner on call."
                staff_sev = "high"
            elif delta_rooms > 0:
                staff_msg = "Add 1 housekeeping float & 1 F&B runner for expanded group check-in rush."
                staff_sev = "warn"
            else:
                staff_msg = "Stagger 1 night receptionist break until after ETA. Alert night security for late gate entry."
                staff_sev = "normal"
            add_ticket("STAFF", "STAFFING", "Shift & roster adjustment", staff_msg, staff_sev, 20)

        if band >= 3 or status == "cancelled":
            resale_count = max(1, rooms_needed // 2)
            add_ticket(
                "REV",
                "REVENUE",
                "No-show protection & resale",
                f"No-show risk {round(p * 100)}%. Queue {resale_count} room(s) for dynamic resale after {hhmm(min(eta_min, 1500))} unless group confirms.",
                "critical",
                10,
            )

        # Build live room allocation grid (201..208)
        overrides = s.get("room_overrides", {})
        rooms_grid = []
        for idx, tmpl in enumerate(ROOM_INVENTORY_TEMPLATE):
            rid = tmpl["id"]
            if idx < rooms_needed:
                default_st = (
                    "resale_queued"
                    if (band >= 3 and idx >= rooms_needed - max(1, rooms_needed // 2) and s.get("consensus_plan") != "late")
                    else "held"
                    if band >= 2
                    else "turndown_shifted"
                    if band == 1
                    else "ready"
                )
                if delta_rooms > 0 and idx >= PLANNED_ROOMS:
                    default_st = "extra_assigned"
            elif idx < PLANNED_ROOMS and delta_rooms < 0:
                default_st = "released"
            else:
                default_st = "available"
            rooms_grid.append(
                {
                    "id": rid,
                    "type": tmpl["type"],
                    "floor": tmpl["floor"],
                    "housekeeper": tmpl["housekeeper"],
                    "assigned": idx < rooms_needed,
                    "status": overrides.get(rid, default_st),
                    "auto_status": default_st,
                }
            )

        # Departmental operations summaries
        hk_schedule = [
            {
                "room": r["id"],
                "staff": r["housekeeper"],
                "task": (
                    "Release & reset for walk-in"
                    if r["status"] == "released"
                    else "Late turn-down + AC pre-cool"
                    if r["assigned"] and band >= 1
                    else "Extra bed + fresh setup"
                    if r["status"] == "extra_assigned"
                    else "Standard check-in ready"
                    if r["assigned"]
                    else "Standby inventory"
                ),
                "target_time": hhmm(eta_min - 45) if r["assigned"] and status != "cancelled" else "On hold",
            }
            for r in rooms_grid
            if r["assigned"] or r["status"] == "released"
        ]

        kitchen_ops = {
            "covers": 0 if status == "cancelled" else n,
            "service_mode": (
                "Paused (credit shifted)"
                if status == "cancelled"
                else "Packed hot-box + flask"
                if band >= 2
                else "Late dining table hold"
                if band == 1
                else "Regular dinner service"
            ),
            "prep_window": "Next morning breakfast" if status == "cancelled" else f"{hhmm(eta_min - 35)} – {hhmm(eta_min + 20)}",
            "meals_saved_from_waste": n if (status == "cancelled" or delta_rooms < 0 or band >= 2) else 0,
            "food_waste_saved_rs": (n if status == "cancelled" else abs(delta_rooms) * 2 if delta_rooms < 0 else (n if band >= 2 else 0)) * MEAL_COST_PER_GUEST,
        }

        staffing_ops = {
            "front_desk": 2 if (band >= 2 or delta_rooms > 0 or status == "cancelled") else 1,
            "housekeeping": 2 if delta_rooms > 0 else 1 if band >= 1 else 2,
            "kitchen": 1 if status == "cancelled" else 2 if (band >= 1 or delta_rooms > 0) else 2,
            "bell_transport": 2 if (w_sev >= 2 or status == "diverted") else 1,
            "overtime_hours": 0 if band == 0 and delta_rooms <= 0 else (3 if band >= 3 else 2 if band >= 2 else 1),
            "roster_note": (
                "Surge staffing activated for late arrival / disruption."
                if (band >= 2 or status in ("cancelled", "diverted") or delta_rooms > 0)
                else "Minor shift stagger for updated ETA."
                if band == 1
                else "Baseline night roster sufficient."
            ),
        }

        inventory_ops = {
            "rooms_planned": PLANNED_ROOMS,
            "rooms_needed": rooms_needed,
            "rooms_freed": max(0, -delta_rooms),
            "rooms_extra": max(0, delta_rooms),
            "linen_packs_needed": rooms_needed * 2,
            "amenity_kits_needed": n,
            "umbrellas_staged": n if w_sev >= 1 else 0,
            "late_meal_boxes": n if (band >= 2 and status != "cancelled") else 0,
            "welcome_kits_saved": max(0, PLANNED_GROUP_SIZE - n),
        }

        # Traveler group replan options
        alts = []
        if disrupted:
            if status == "cancelled":
                alts = [
                    {
                        "id": "rebook",
                        "name": "Rebook earliest next flight/train",
                        "desc": f"Arrive tomorrow morning (~09:30). Hotel holds {rooms_needed} room(s) at 30% night credit.",
                        "fit": 88 - (w_sev * 5),
                        "cost": "Rs 1,200/guest est.",
                    },
                    {
                        "id": "next",
                        "name": "Shift entire stay to tomorrow",
                        "desc": "Release rooms tonight for resale, transfer 100% booking credit to tomorrow night.",
                        "fit": 92 if w_sev >= 2 else 79,
                        "cost": "Rs 0 hotel penalty",
                    },
                    {
                        "id": "cab",
                        "name": "Overnight road transfer (SUV convoy)",
                        "desc": f"Hire {math.ceil(n / 4)} cab(s) directly to hotel. ETA ~04:30.",
                        "fit": 42 if w_sev >= 2 else 68,
                        "cost": f"Rs {n * 1100:,} est.",
                    },
                ]
            else:
                alts = [
                    {
                        "id": "late",
                        "name": "Continue, confirmed late check-in",
                        "desc": f"Stay on {mode_label.lower()}. Rooms held, digital key active, packed dinner. ETA {hhmm(eta_min)}.",
                        "fit": 98 - effective_delay / 4.2 - (22 if eta_min > 1500 else 0) - (w_sev * 4),
                        "cost": "Rs 0 extra",
                    },
                    {
                        "id": "cab",
                        "name": "Break journey, shared cab transfer",
                        "desc": f"Switch to highway cab at next hub. Save ~{dur(round(effective_delay * 0.42))}, arrive {hhmm(BASE_ETA + round(effective_delay * 0.58) + w_buffer)}.",
                        "fit": (84 - (12 if effective_delay > 300 else 0) - (18 if w_sev >= 3 else 0)) if effective_delay > 100 else 46,
                        "cost": f"Rs {n * 380:,} est.",
                    },
                    {
                        "id": "next",
                        "name": "Shift stay to tomorrow night",
                        "desc": "Rooms resold tonight; 50-100% credit rolls forward so group avoids overnight exhaustion.",
                        "fit": (82 if effective_delay > 240 else 32) + (8 if w_sev >= 3 else 0),
                        "cost": "50-100% credit",
                    },
                ]
            votes_map = s.get("votes", {})
            voters_map = s.get("voters", {})
            for a in alts:
                a["fit"] = max(5, min(98, round(a["fit"])))
                a["votes"] = int(votes_map.get(a["id"], 0))
                a["voters"] = voters_map.get(a["id"], [])
            alts.sort(key=lambda x: -x["fit"])

        total_votes = sum(int(v) for v in s.get("votes", {}).values())
        majority_needed = max(2, math.ceil(n / 2))
        win = None
        win_obj = None
        if total_votes and alts:
            top = max(alts, key=lambda x: x["votes"])
            if top["votes"] > total_votes / 2 and top["votes"] >= majority_needed:
                win = top["id"]
                win_obj = top

        risk_rs = round(rooms_needed * RATE_PER_ROOM * p)
        food_saved = kitchen_ops["food_waste_saved_rs"]
        freed_rev = max(0, -delta_rooms) * RATE_PER_ROOM
        protected_rs = (round(risk_rs * 0.68) if (band >= 2 or win) else round(risk_rs * 0.25) if band == 1 else 0) + freed_rev
        linen_saved = max(0, -delta_rooms) * 2 * LINEN_PACK_COST

        digital_pass = {
            "code": f"SYNC-{s['booking_ref'][-3:]}-{rooms_needed}{n}",
            "pin": str((sum(ord(c) for c in s["booking_ref"]) + rooms_needed * 17 + d) % 9000 + 1000),
            "rooms": [r["id"] for r in rooms_grid if r["assigned"]],
            "valid_until": hhmm(eta_min + 90) if status != "cancelled" else "Extended 24h",
            "whatsapp_ready": disrupted,
        }

        return {
            "booking_ref": s["booking_ref"],
            "group_name": s["group_name"],
            "hotel_name": s["hotel_name"],
            "mode": mode,
            "ref": ref,
            "origin": s["origin"],
            "destination": s["destination"],
            "city": s["city"],
            "status": status,
            "delay": d,
            "effective_delay": effective_delay_with_weather,
            "weather_buffer": w_buffer,
            "size": n,
            "scheduled_eta": hhmm(BASE_ETA),
            "eta": hhmm(eta_min),
            "nextday": next_day,
            "p": p,
            "band": band,
            "disrupted": disrupted,
            "rooms": rooms_needed,
            "rooms_delta": delta_rooms,
            "weather": weather,
            "note": s.get("note", ""),
            "last_source": s.get("last_source", "SYSTEM"),
            "updated_at": s.get("updated_at", now_str()),
            "actions": tickets,
            "rooms_grid": rooms_grid,
            "housekeeping": hk_schedule,
            "kitchen": kitchen_ops,
            "staffing": staffing_ops,
            "inventory": inventory_ops,
            "alts": alts,
            "majority_needed": majority_needed,
            "total_votes": total_votes,
            "win": win,
            "win_name": win_obj["name"] if win_obj else None,
            "consensus_plan": s.get("consensus_plan"),
            "digital_pass": digital_pass,
            "risk": risk_rs,
            "protected": protected_rs,
            "food_saved": food_saved,
            "linen_saved": linen_saved,
            "total_value_protected": protected_rs + food_saved + linen_saved,
            "manual": 48 if disrupted else 0,
            "ss": (2 if win else 4) if disrupted else 0,
            "subscribers": self.broker.subscriber_count,
            "log": s.get("log", []),
        }

    def snapshot(self) -> dict:
        with self._lock:
            return self._compute_snapshot()

    def _commit_and_broadcast(self, event_name: str = "state") -> dict:
        self._save_state()
        snap = self._compute_snapshot()
        self.broker.publish(event_name, snap)
        return snap

    def _log_hotel_dispatches(self, snap: dict) -> None:
        for t in snap["actions"]:
            if t["k"] != "SYNC":
                self._append_log("HOTEL", f"[{t['k']}] {t['t']}: {t['m']}", t["severity"])

    def set_delay(self, minutes: int, mode: str | None = None, ref: str | None = None, status: str | None = None, src: str = "TRAVEL") -> dict:
        with self._lock:
            m = max(0, min(720, int(minutes)))
            self.state["delay"] = m
            if mode in ("train", "flight"):
                self.state["mode"] = mode
            if ref:
                self.state["ref"] = str(ref)[:80]
            if status in ("on_time", "delayed", "cancelled", "diverted"):
                self.state["status"] = status
            else:
                self.state["status"] = "on_time" if m == 0 else "delayed"
            self.state["votes"] = {}
            self.state["voters"] = {}
            self.state["consensus_plan"] = None
            self.state["ticket_acks"] = {}
            self.state["last_source"] = src
            snap = self._compute_snapshot()
            mode_word = "Flight" if self.state["mode"] == "flight" else "Train"
            if self.state["status"] == "cancelled":
                self._append_log(src, f"{mode_word} {self.state['ref']} CANCELLED. Emergency sync fired.", "critical")
            else:
                self._append_log(
                    src,
                    f"{mode_word} {self.state['ref']} delay: {dur(m) if m else 'on time'}. Revised ETA {snap['eta']}.",
                    "warn" if m >= 30 else "ok",
                )
            self._log_hotel_dispatches(snap)
            return self._commit_and_broadcast()

    def apply_disruption(self, data: dict) -> dict:
        """Rich multi-signal webhook endpoint for rail/flight/weather/group feeds."""
        with self._lock:
            src = str(data.get("source") or "WEBHOOK").upper()[:20]
            if data.get("mode") in ("train", "flight"):
                self.state["mode"] = data["mode"]
            if data.get("ref"):
                self.state["ref"] = str(data["ref"])[:80]
            if data.get("origin"):
                self.state["origin"] = str(data["origin"])[:80]
            if data.get("destination"):
                self.state["destination"] = str(data["destination"])[:80]
            if data.get("city"):
                self.state["city"] = str(data["city"])[:60]
            if data.get("minutes") is not None:
                self.state["delay"] = max(0, min(720, int(data["minutes"])))
            if data.get("size") is not None:
                self.state["size"] = max(1, min(16, int(data["size"])))
                self.state["group_name"] = f"Aarav & Friends ({self.state['size']} guests)"
            if data.get("status") in ("on_time", "delayed", "cancelled", "diverted"):
                self.state["status"] = data["status"]
            elif data.get("minutes") is not None:
                self.state["status"] = "on_time" if self.state["delay"] == 0 else "delayed"
            if data.get("weather") in WEATHER_PRESETS:
                w = deepcopy(WEATHER_PRESETS[data["weather"]])
                w["city"] = self.state["city"]
                self.state["weather"] = w
            elif isinstance(data.get("weather"), dict):
                w = deepcopy(self.state["weather"])
                w.update(data["weather"])
                self.state["weather"] = w
            if "note" in data:
                self.state["note"] = str(data.get("note") or "")[:240]
            self.state["votes"] = {}
            self.state["voters"] = {}
            self.state["consensus_plan"] = None
            self.state["ticket_acks"] = {}
            self.state["room_overrides"] = {}
            self.state["last_source"] = src
            snap = self._compute_snapshot()
            summary = data.get("note") or (
                f"{self.state['mode'].title()} {self.state['ref']} · {self.state['status'].upper()} · "
                f"delay {dur(self.state['delay'])} · group {self.state['size']} · weather {self.state['weather']['label']}"
            )
            self._append_log(src, summary, "critical" if self.state["status"] == "cancelled" else "warn")
            self._log_hotel_dispatches(snap)
            return self._commit_and_broadcast()

    def set_group_size(self, size: int, src: str = "TRAVEL") -> dict:
        with self._lock:
            old_size = self.state["size"]
            new_size = max(1, min(16, int(size)))
            self.state["size"] = new_size
            self.state["group_name"] = f"Aarav & Friends ({new_size} guests)"
            self.state["votes"] = {}
            self.state["voters"] = {}
            self.state["consensus_plan"] = None
            self.state["last_source"] = src
            snap = self._compute_snapshot()
            self._append_log(src, f"Group size changed {old_size} → {new_size}. Rooms needed: {snap['rooms']}.", "warn")
            for t in snap["actions"]:
                if t["k"] in ("INVENTORY", "KITCHEN", "STAFFING"):
                    self._append_log("HOTEL", f"[{t['k']}] {t['m']}", t["severity"])
            return self._commit_and_broadcast()

    def set_weather(self, condition: str | None = None, custom_weather: dict | None = None, src: str = "WEATHER") -> dict:
        with self._lock:
            if custom_weather:
                self.state["weather"] = custom_weather
            elif condition in WEATHER_PRESETS:
                w = deepcopy(WEATHER_PRESETS[condition])
                w["city"] = self.state["city"]
                self.state["weather"] = w
            else:
                raise ValueError("Unknown weather condition")
            self.state["last_source"] = src
            snap = self._compute_snapshot()
            w = self.state["weather"]
            self._append_log(
                src,
                f"Weather update ({w.get('city', self.state['city'])}): {w['label']}, {w['temp_c']}°C, wind {w['wind_kmh']} km/h. ETA now {snap['eta']}.",
                "critical" if w.get("severity", 0) >= 3 else "warn" if w.get("severity", 0) >= 1 else "ok",
            )
            return self._commit_and_broadcast()

    def cast_vote(self, opt_id: str, voter: str = "Guest") -> dict:
        with self._lock:
            snap_before = self._compute_snapshot()
            valid_ids = {a["id"] for a in snap_before["alts"]}
            if opt_id not in valid_ids:
                raise ValueError("Invalid replan option")
            self.state["votes"][opt_id] = int(self.state["votes"].get(opt_id, 0)) + 1
            voter_name = str(voter or "Guest").strip()[:24]
            self.state.setdefault("voters", {}).setdefault(opt_id, []).append(voter_name)
            self.state["last_source"] = "GROUP"
            self._append_log("GROUP", f"{voter_name} voted for '{opt_id}'.", "info")
            snap = self._compute_snapshot()
            if snap["win"] and self.state.get("consensus_plan") != snap["win"]:
                self.state["consensus_plan"] = snap["win"]
                self._append_log(
                    "SYNC",
                    f"Majority consensus: '{snap['win_name']}'. Hotel plan & digital key locked automatically.",
                    "ok",
                )
            return self._commit_and_broadcast()

    def simulate_vote(self) -> dict:
        with self._lock:
            snap = self._compute_snapshot()
            if not snap["alts"]:
                return snap
            top = snap["alts"]
            n = self.state["size"]
            maj = max(2, math.ceil(n / 2))
            v1 = min(n, maj + 1)
            rem = max(0, n - v1)
            v2 = rem // 2 if len(top) > 1 else 0
            v3 = max(0, rem - v2) if len(top) > 2 else 0
            names = ["Aarav", "Priya", "Rohan", "Neha", "Kabir", "Ananya", "Vikram", "Diya", "Isha", "Dev", "Zoya", "Arjun", "Meera", "Sid", "Tara", "Karan"]
            votes = {top[0]["id"]: v1}
            voters = {top[0]["id"]: names[:v1]}
            idx = v1
            if len(top) > 1 and v2:
                votes[top[1]["id"]] = v2
                voters[top[1]["id"]] = names[idx : idx + v2]
                idx += v2
            if len(top) > 2 and v3:
                votes[top[2]["id"]] = v3
                voters[top[2]["id"]] = names[idx : idx + v3]
            self.state["votes"] = votes
            self.state["voters"] = voters
            self.state["consensus_plan"] = top[0]["id"]
            self.state["last_source"] = "GROUP"
            self._append_log(
                "SYNC",
                f"Group vote closed ({v1}/{n} majority). Executing '{top[0]['name']}' across hotel desks.",
                "ok",
            )
            return self._commit_and_broadcast()

    def ack_ticket(self, ticket_id: str, status: str = "done", by: str = "Ops Desk") -> dict:
        with self._lock:
            if status not in ("pending", "in_progress", "done"):
                raise ValueError("Invalid ticket status")
            self.state.setdefault("ticket_acks", {})[ticket_id] = {
                "status": status,
                "by": str(by or "Ops Desk")[:30],
                "at": now_str(),
            }
            self.state["last_source"] = "HOTEL"
            self._append_log("HOTEL", f"Ticket {ticket_id} marked '{status}' by {by}. Confirmation pushed to travelers.", "ok")
            return self._commit_and_broadcast()

    def update_room(self, room_id: str, status: str) -> dict:
        allowed = {"ready", "held", "cleaning", "turndown_shifted", "released", "available", "extra_assigned", "resale_queued"}
        if status not in allowed:
            raise ValueError("Invalid room status")
        with self._lock:
            valid_rooms = {r["id"] for r in ROOM_INVENTORY_TEMPLATE}
            if room_id not in valid_rooms:
                raise ValueError("Unknown room")
            self.state.setdefault("room_overrides", {})[room_id] = status
            self.state["last_source"] = "HOTEL"
            self._append_log("HOTEL", f"Room {room_id} status updated to '{status.replace('_', ' ')}'.", "info")
            return self._commit_and_broadcast()

    def run_scenario(self, scenario_id: str) -> dict:
        scenarios = {
            "on_time": {
                "mode": "train",
                "ref": "12951 Rajdhani Express",
                "origin": "Mumbai Central (MMCT)",
                "destination": "Jaipur Jn (JP)",
                "city": "Jaipur",
                "status": "on_time",
                "minutes": 0,
                "size": 8,
                "weather": "clear",
                "note": "Baseline: Rajdhani Express running on time under clear skies.",
                "source": "SCENARIO",
            },
            "delayed_train": {
                "mode": "train",
                "ref": "12951 Rajdhani Express",
                "origin": "Mumbai Central (MMCT)",
                "destination": "Jaipur Jn (JP)",
                "city": "Jaipur",
                "status": "delayed",
                "minutes": 150,
                "size": 8,
                "weather": "rain",
                "note": "Signal congestion near Kota + heavy rain. Train delayed 2h 30m.",
                "source": "RAIL_API",
            },
            "cancelled_flight": {
                "mode": "flight",
                "ref": "AI-865 (DEL → JAI)",
                "origin": "Indira Gandhi Intl (DEL)",
                "destination": "Jaipur Intl (JAI)",
                "city": "Jaipur",
                "status": "cancelled",
                "minutes": 480,
                "size": 8,
                "weather": "fog",
                "note": "Flight AI-865 cancelled due to dense fog. Hotel rescue protocol triggered.",
                "source": "FLIGHT_API",
            },
            "storm_shrink": {
                "mode": "flight",
                "ref": "6E-6114 (BLR → JAI)",
                "origin": "Kempegowda Intl (BLR)",
                "destination": "Jaipur Intl (JAI)",
                "city": "Jaipur",
                "status": "diverted",
                "minutes": 165,
                "size": 4,
                "weather": "storm",
                "note": "Severe storm forced diversion; 4 travelers dropped out (group 8 → 4).",
                "source": "WEATHER_API",
            },
            "peak_surge": {
                "mode": "train",
                "ref": "22413 Madgaon Rajdhani",
                "origin": "Panvel (PNVL)",
                "destination": "Jaipur Jn (JP)",
                "city": "Jaipur",
                "status": "delayed",
                "minutes": 195,
                "size": 12,
                "weather": "rain",
                "note": "Train delayed 3h 15m and 4 extra friends joined (group 8 → 12).",
                "source": "RAIL_API",
            },
        }
        if scenario_id not in scenarios:
            raise ValueError(f"Unknown scenario: {scenario_id}")
        return self.apply_disruption(scenarios[scenario_id])

    def reset(self) -> dict:
        with self._lock:
            self.state = deepcopy(DEFAULT_STATE)
            self._append_log("SYSTEM", "State reset to clean baseline (8 guests, on-time).", "info")
            return self._commit_and_broadcast()
