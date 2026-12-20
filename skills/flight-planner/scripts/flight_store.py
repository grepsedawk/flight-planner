from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import heapq
import json
import re
import sqlite3
from pathlib import Path
from typing import Any

DEFAULT_DB = Path("data/flights.db")
DEFAULT_GRAPH = Path("data/flight_graph.json")

SCHEMA = """
CREATE TABLE IF NOT EXISTS airports (
    iata TEXT PRIMARY KEY,
    role TEXT NOT NULL DEFAULT 'hub'
);

CREATE TABLE IF NOT EXISTS flights (
    id TEXT PRIMARY KEY,
    checked_at TEXT NOT NULL,
    source TEXT NOT NULL,
    source_url TEXT,
    origin TEXT NOT NULL,
    destination TEXT NOT NULL,
    dep_date TEXT NOT NULL,
    dep_time TEXT,
    arr_date TEXT,
    arr_time TEXT,
    day_offset INTEGER NOT NULL DEFAULT 0,
    duration_min INTEGER,
    stops INTEGER,
    via_airports TEXT NOT NULL DEFAULT '[]',
    layover_note TEXT,
    carriers TEXT,
    cabin TEXT NOT NULL DEFAULT 'economy',
    price_usd INTEGER NOT NULL,
    self_transfer INTEGER NOT NULL DEFAULT 0,
    airport_change INTEGER NOT NULL DEFAULT 0,
    bags_note TEXT,
    co2_kg INTEGER,
    raw_text TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS round_trips (
    id TEXT PRIMARY KEY,
    checked_at TEXT NOT NULL,
    source TEXT NOT NULL,
    source_url TEXT,
    out_origin TEXT NOT NULL,
    out_dest TEXT NOT NULL,
    out_date TEXT NOT NULL,
    out_dep_time TEXT,
    out_arr_date TEXT,
    out_arr_time TEXT,
    out_duration_min INTEGER,
    out_stops INTEGER,
    out_via TEXT NOT NULL DEFAULT '[]',
    out_layover_note TEXT,
    ret_origin TEXT NOT NULL,
    ret_dest TEXT NOT NULL,
    ret_date TEXT NOT NULL,
    ret_dep_time TEXT,
    ret_arr_date TEXT,
    ret_arr_time TEXT,
    ret_duration_min INTEGER,
    ret_stops INTEGER,
    ret_via TEXT NOT NULL DEFAULT '[]',
    ret_layover_note TEXT,
    carriers TEXT,
    cabin TEXT NOT NULL DEFAULT 'economy',
    price_usd INTEGER NOT NULL,
    self_transfer INTEGER NOT NULL DEFAULT 0,
    bags_note TEXT,
    raw_text TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS ground_legs (
    id TEXT PRIMARY KEY,
    checked_at TEXT NOT NULL,
    operator TEXT NOT NULL,
    origin TEXT NOT NULL,
    destination TEXT NOT NULL,
    duration_min INTEGER,
    price_usd REAL,
    buffer_min INTEGER NOT NULL DEFAULT 15,
    intl_buffer_min INTEGER NOT NULL DEFAULT 45,
    schedule_json TEXT,
    schedule_summary TEXT,
    notes TEXT,
    source_url TEXT
);

CREATE TABLE IF NOT EXISTS baggage_rules (
    carrier TEXT PRIMARY KEY,
    checked_at TEXT NOT NULL,
    fare_tier TEXT,
    carryon_included INTEGER NOT NULL DEFAULT 0,
    carryon_est_usd REAL,
    checked_included INTEGER NOT NULL DEFAULT 0,
    checked_est_usd REAL,
    notes TEXT,
    source_url TEXT
);

CREATE INDEX IF NOT EXISTS idx_flights_route_date ON flights(origin, destination, dep_date);
CREATE INDEX IF NOT EXISTS idx_flights_origin_date ON flights(origin, dep_date);
CREATE INDEX IF NOT EXISTS idx_flights_dest_date ON flights(destination, dep_date);
CREATE INDEX IF NOT EXISTS idx_flights_cabin_price ON flights(cabin, price_usd);
CREATE INDEX IF NOT EXISTS idx_rt_route_dates ON round_trips(out_origin, out_dest, out_date, ret_date);
"""

METRO_GROUPS = [
    ("LHR", "LGW", "LTN", "STN"),
    ("CDG", "ORY"),
    ("MXP", "LIN", "BGY"),
    ("FCO", "CIA"),
    ("IST", "SAW"),
    ("JFK", "LGA", "EWR"),
    ("IAD", "DCA", "BWI"),
    ("ORD", "MDW"),
    ("HND", "NRT"),
    ("ICN", "GMP"),
    ("LAX", "BUR", "ONT", "SNA", "LGB"),
    ("SFO", "OAK", "SJC"),
]
METRO_PEERS: dict[str, tuple[str, ...]] = {
    ap: grp for grp in METRO_GROUPS for ap in grp
}


def init_db(db_path: Path = DEFAULT_DB) -> sqlite3.Connection:
    """Create database schema if needed and return a Row-enabled connection."""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    return conn


def _hash_fields(row: dict[str, Any], fields: tuple[str, ...]) -> str:
    key = "|".join(str(row.get(k) or "") for k in fields)
    return hashlib.sha256(key.encode()).hexdigest()[:16]


def flight_id(row: dict[str, Any]) -> str:
    """Return a deterministic 16-char content hash for a one-way flight row."""
    return _hash_fields(
        row,
        (
            "source", "origin", "destination", "dep_date", "dep_time",
            "arr_time", "duration_min", "stops", "via_airports",
            "carriers", "cabin", "price_usd", "self_transfer",
        ),
    )


def round_trip_id(row: dict[str, Any]) -> str:
    """Return a deterministic 16-char content hash for a round-trip row."""
    return _hash_fields(
        row,
        (
            "source", "out_origin", "out_dest", "out_date", "out_dep_time",
            "out_arr_time", "out_duration_min", "out_stops", "out_via",
            "ret_origin", "ret_dest", "ret_date", "ret_dep_time",
            "carriers", "cabin", "price_usd", "self_transfer",
        ),
    )


def ground_leg_id(row: dict[str, Any]) -> str:
    """Return a deterministic 16-char content hash for a ground transit row."""
    return _hash_fields(
        row, ("operator", "origin", "destination", "price_usd", "duration_min")
    )


def parse_12h_time(text: str) -> tuple[str | None, int]:
    """Parse 12-hour clock strings like '8:15 PM+1' into ('20:15', 1)."""
    m = re.match(r"^\s*(\d{1,2}):(\d{2})\s*(AM|PM)(?:\+(\d+))?\s*$", text.strip())
    if not m:
        return None, 0
    hour = int(m.group(1))
    minute = int(m.group(2))
    ampm = m.group(3)
    plus = int(m.group(4) or 0)
    if ampm == "AM":
        hour = 0 if hour == 12 else hour
    else:
        hour = 12 if hour == 12 else hour + 12
    return f"{hour:02d}:{minute:02d}", plus


def parse_duration_min(text: str) -> int | None:
    """Parse duration strings like '11 hr 25 min' or '45m' into total minutes."""
    h = re.search(r"(\d+)\s*h(?:r)?", text)
    m = re.search(r"(\d+)\s*m(?:in)?", text)
    if not h and not m:
        return None
    return (int(h.group(1)) if h else 0) * 60 + (int(m.group(1)) if m else 0)


def add_days(iso_date: str, offset: int) -> str:
    """Offset an ISO YYYY-MM-DD date string by N days."""
    return (dt.date.fromisoformat(iso_date) + dt.timedelta(days=offset)).isoformat()


def parse_dt(date_str: str | None, time_str: str | None) -> dt.datetime | None:
    """Combine YYYY-MM-DD and HH:MM strings into a naive datetime."""
    if not date_str or not time_str:
        return None
    return dt.datetime.fromisoformat(f"{date_str}T{time_str}:00")


def parse_google_flights_item(
    item: str,
    dep_date: str,
    cabin: str,
    checked_at: str,
    source_url: str | None,
) -> dict[str, Any] | None:
    """Parse a pipe-joined Google Flights DOM list item into a flight row dict."""
    if " | " not in item:
        return None
    parts = [p.strip() for p in item.split(" | ") if p.strip()]
    if len(parts) < 6:
        return None

    route_idx = None
    origin = dest = None
    for idx, p in enumerate(parts):
        m = re.match(r"^([A-Z]{3})[\u2013-]([A-Z]{3})$", p)
        if m:
            route_idx = idx
            origin, dest = m.group(1), m.group(2)
            break
    if route_idx is None or not origin or not dest:
        return None

    prices = []
    for p in parts:
        for m in re.finditer(r"(\+)?\s*\$([0-9,]+)", p):
            if m.group(1):
                continue
            prices.append(int(m.group(2).replace(",", "")))
    if not prices:
        return None
    price_usd = prices[-1]

    dep_idx = None
    dep_time = None
    for idx in range(len(parts) - 1):
        t, _ = parse_12h_time(parts[idx])
        if t:
            dep_idx = idx
            dep_time = t
            break
    if dep_idx is None:
        return None

    arr_idx = dep_idx + 2 if len(parts) > dep_idx + 2 and parts[dep_idx + 1] in ("\u2013", "-") else dep_idx + 1
    if arr_idx >= len(parts):
        return None
    arr_time, day_offset = parse_12h_time(parts[arr_idx])
    start_c = arr_idx + 1
    if start_c < len(parts) and re.match(r"^\+(\d+)$", parts[start_c]):
        day_offset = int(parts[start_c][1:])
        start_c += 1
    arr_date = add_days(dep_date, day_offset) if dep_date else None

    dur_min = None
    for p in parts:
        if re.search(r"\b\d+\s*(?:hr|min)\b", p) and "layover" not in p.lower() and not re.search(r"\b[A-Z]{3}\b", p):
            dur_min = parse_duration_min(p)
            if dur_min:
                break

    stops = None
    via: list[str] = []
    layover_note = None
    airport_change = 0
    for idx, p in enumerate(parts):
        if p == "Nonstop":
            stops = 0
        else:
            sm = re.match(r"^(\d+)\s+stops?$", p)
            if sm:
                stops = int(sm.group(1))
                if idx + 1 < len(parts):
                    nxt = parts[idx + 1]
                    if "Change of airport" in nxt or "Airport change" in nxt:
                        airport_change = 1
                        layover_note = nxt
                        via = re.findall(r"\b([A-Z]{3})\b", nxt)
                    elif "kg CO2e" not in nxt and "$" not in nxt:
                        layover_note = nxt
                        via = re.findall(r"\b([A-Z]{3})\b", nxt)

    self_transfer = 1 if any(
        "Self transfer" in p or "Separate tickets booked together" in p for p in parts
    ) else 0
    co2_kg = None
    for p in parts:
        m = re.search(r"([0-9,]+)\s*kg CO2e", p)
        if m:
            co2_kg = int(m.group(1).replace(",", ""))
            break

    carrier_candidates = []
    for p in parts[start_c:route_idx]:
        if (
            "Self transfer" in p
            or "Separate tickets" in p
            or re.search(r"\b\d+\s*(?:hr|min)\b", p)
            or re.match(r"^\+\d+$", p)
        ):
            continue
        cleaned = re.sub(r"Operated by.*$", "", p).strip()
        if cleaned:
            carrier_candidates.append(cleaned)
    carriers = ", ".join(carrier_candidates) if carrier_candidates else None

    row: dict[str, Any] = {
        "checked_at": checked_at,
        "source": "google_flights",
        "source_url": source_url,
        "origin": origin,
        "destination": dest,
        "dep_date": dep_date,
        "dep_time": dep_time,
        "arr_date": arr_date,
        "arr_time": arr_time,
        "day_offset": day_offset,
        "duration_min": dur_min,
        "stops": stops,
        "via_airports": json.dumps(via),
        "layover_note": layover_note,
        "carriers": carriers,
        "cabin": cabin,
        "price_usd": price_usd,
        "self_transfer": self_transfer,
        "airport_change": airport_change,
        "bags_note": None,
        "co2_kg": co2_kg,
        "raw_text": item,
    }
    row["id"] = flight_id(row)
    return row


def _register_airports(conn: sqlite3.Connection, codes: set[str]) -> None:
    for code in sorted(codes):
        if code:
            conn.execute(
                "INSERT OR IGNORE INTO airports (iata, role) VALUES (?, 'hub')",
                (code,),
            )


def _normalize_json_list_field(val: Any) -> str:
    if isinstance(val, str):
        return val
    return json.dumps(val or [])


def upsert_flights(conn: sqlite3.Connection, rows: list[dict[str, Any]], checked_at: str | None = None) -> int:
    """Insert or replace one-way flight rows and register referenced airports."""
    cols = [
        "id", "checked_at", "source", "source_url", "origin", "destination",
        "dep_date", "dep_time", "arr_date", "arr_time", "day_offset",
        "duration_min", "stops", "via_airports", "layover_note", "carriers",
        "cabin", "price_usd", "self_transfer", "airport_change", "bags_note",
        "co2_kg", "raw_text",
    ]
    sql = f"INSERT OR REPLACE INTO flights ({','.join(cols)}) VALUES ({','.join('?' for _ in cols)})"
    airports: set[str] = set()
    today = checked_at or dt.date.today().isoformat()
    count = 0
    for r in rows:
        item = dict(r)
        item.setdefault("checked_at", today)
        item.setdefault("source", "manual")
        item.setdefault("cabin", "economy")
        item["via_airports"] = _normalize_json_list_field(item.get("via_airports"))
        item["self_transfer"] = int(bool(item.get("self_transfer")))
        item["airport_change"] = int(bool(item.get("airport_change")))
        if "day_offset" not in item or item["day_offset"] is None:
            if item.get("arr_date") and item.get("dep_date"):
                try:
                    item["day_offset"] = (
                        dt.date.fromisoformat(item["arr_date"]) - dt.date.fromisoformat(item["dep_date"])
                    ).days
                except ValueError:
                    item["day_offset"] = 0
            else:
                item["day_offset"] = 0
        item.setdefault("raw_text", f"{item.get('origin')}-{item.get('destination')} {item.get('dep_date')} ${item.get('price_usd')}")
        if not item.get("id"):
            item["id"] = flight_id(item)
        conn.execute(sql, [item.get(c) for c in cols])
        airports.add(item["origin"])
        airports.add(item["destination"])
        for via in json.loads(item["via_airports"]):
            airports.add(via)
        count += 1
    _register_airports(conn, airports)
    conn.commit()
    return count


def upsert_round_trips(conn: sqlite3.Connection, rows: list[dict[str, Any]], checked_at: str | None = None) -> int:
    """Insert or replace round-trip/open-jaw rows and register referenced airports."""
    cols = [
        "id", "checked_at", "source", "source_url",
        "out_origin", "out_dest", "out_date", "out_dep_time",
        "out_arr_date", "out_arr_time", "out_duration_min", "out_stops",
        "out_via", "out_layover_note",
        "ret_origin", "ret_dest", "ret_date", "ret_dep_time",
        "ret_arr_date", "ret_arr_time", "ret_duration_min", "ret_stops",
        "ret_via", "ret_layover_note",
        "carriers", "cabin", "price_usd", "self_transfer", "bags_note", "raw_text",
    ]
    sql = f"INSERT OR REPLACE INTO round_trips ({','.join(cols)}) VALUES ({','.join('?' for _ in cols)})"
    airports: set[str] = set()
    today = checked_at or dt.date.today().isoformat()
    count = 0
    for r in rows:
        item = dict(r)
        item.setdefault("checked_at", today)
        item.setdefault("source", "manual")
        item.setdefault("cabin", "economy")
        item["out_via"] = _normalize_json_list_field(item.get("out_via"))
        item["ret_via"] = _normalize_json_list_field(item.get("ret_via"))
        item["self_transfer"] = int(bool(item.get("self_transfer")))
        item.setdefault(
            "raw_text",
            f"RT {item.get('out_origin')}-{item.get('out_dest')} {item.get('out_date')} / {item.get('ret_date')} ${item.get('price_usd')}",
        )
        if not item.get("id"):
            item["id"] = round_trip_id(item)
        conn.execute(sql, [item.get(c) for c in cols])
        for field in ("out_origin", "out_dest", "ret_origin", "ret_dest"):
            if item.get(field):
                airports.add(item[field])
        for via_field in ("out_via", "ret_via"):
            for via in json.loads(item[via_field]):
                airports.add(via)
        count += 1
    _register_airports(conn, airports)
    conn.commit()
    return count


def upsert_ground_legs(conn: sqlite3.Connection, rows: list[dict[str, Any]], checked_at: str | None = None) -> int:
    """Insert or replace ground transit edges."""
    cols = [
        "id", "checked_at", "operator", "origin", "destination",
        "duration_min", "price_usd", "buffer_min", "intl_buffer_min",
        "schedule_json", "schedule_summary", "notes", "source_url",
    ]
    sql = f"INSERT OR REPLACE INTO ground_legs ({','.join(cols)}) VALUES ({','.join('?' for _ in cols)})"
    today = checked_at or dt.date.today().isoformat()
    for r in rows:
        item = dict(r)
        item.setdefault("checked_at", today)
        if item.get("buffer_min") is None:
            item["buffer_min"] = 15
        if item.get("intl_buffer_min") is None:
            item["intl_buffer_min"] = 45
        sched = item.get("schedule_json")
        if isinstance(sched, (dict, list)):
            item["schedule_json"] = json.dumps(sched)
        if not item.get("id"):
            item["id"] = ground_leg_id(item)
        conn.execute(sql, [item.get(c) for c in cols])
    conn.commit()
    return len(rows)


def upsert_baggage_rules(conn: sqlite3.Connection, rows: list[dict[str, Any]], checked_at: str | None = None) -> int:
    """Insert or replace carrier baggage fee rules (fees are per-direction USD)."""
    cols = [
        "carrier", "checked_at", "fare_tier",
        "carryon_included", "carryon_est_usd",
        "checked_included", "checked_est_usd",
        "notes", "source_url",
    ]
    sql = f"INSERT OR REPLACE INTO baggage_rules ({','.join(cols)}) VALUES ({','.join('?' for _ in cols)})"
    today = checked_at or dt.date.today().isoformat()
    for r in rows:
        item = dict(r)
        item.setdefault("checked_at", today)
        item["carryon_included"] = int(bool(item.get("carryon_included")))
        item["checked_included"] = int(bool(item.get("checked_included")))
        conn.execute(sql, [item.get(c) for c in cols])
    conn.commit()
    return len(rows)


def ingest_google_batch(conn: sqlite3.Connection, path: Path, checked_at: str) -> int:
    """Ingest one-way Google Flights DOM scrape results."""
    data = json.loads(path.read_text())
    rows = []
    for entry in data:
        q = entry.get("query") or {}
        if q.get("ret_date"):
            continue
        d = entry.get("data") or {}
        dep_date = q.get("date")
        cabin = q.get("cabin") or "economy"
        url = d.get("url")
        for item in d.get("items") or []:
            parsed = parse_google_flights_item(item, dep_date, cabin, checked_at, url)
            if parsed:
                rows.append(parsed)
    return upsert_flights(conn, rows, checked_at)


def ingest_dom_rt_batch(conn: sqlite3.Connection, path: Path, checked_at: str) -> int:
    """Ingest round-trip or open-jaw Google Flights DOM scrape results."""
    data = json.loads(path.read_text())
    rows: list[dict[str, Any]] = []
    for entry in data:
        q = entry.get("query") or {}
        ret_date = q.get("ret_date")
        if not ret_date:
            continue
        d = entry.get("data") or {}
        dep_date = q.get("date")
        cabin = q.get("cabin") or "economy"
        url = d.get("url")
        q_ret_orig = q.get("ret_orig")
        q_ret_dest = q.get("ret_dest")
        for item in d.get("items") or []:
            parsed = parse_google_flights_item(item, dep_date, cabin, checked_at, url)
            if not parsed:
                continue
            out_orig = parsed["origin"]
            out_dest = parsed["destination"]
            rows.append({
                "checked_at": checked_at,
                "source": "google_flights",
                "source_url": url,
                "out_origin": out_orig,
                "out_dest": out_dest,
                "out_date": parsed["dep_date"],
                "out_dep_time": parsed["dep_time"],
                "out_arr_date": parsed["arr_date"],
                "out_arr_time": parsed["arr_time"],
                "out_duration_min": parsed["duration_min"],
                "out_stops": parsed["stops"],
                "out_via": parsed["via_airports"],
                "out_layover_note": parsed["layover_note"],
                "ret_origin": q_ret_orig or out_dest,
                "ret_dest": q_ret_dest or out_orig,
                "ret_date": ret_date,
                "ret_dep_time": None,
                "ret_arr_date": None,
                "ret_arr_time": None,
                "ret_duration_min": None,
                "ret_stops": None,
                "ret_via": [],
                "ret_layover_note": None,
                "carriers": parsed["carriers"],
                "cabin": cabin,
                "price_usd": parsed["price_usd"],
                "self_transfer": parsed["self_transfer"],
                "bags_note": parsed["bags_note"],
                "raw_text": parsed["raw_text"],
            })
    return upsert_round_trips(conn, rows, checked_at)


def ingest_ssr_batch(conn: sqlite3.Connection, path: Path, checked_at: str) -> int:
    """Ingest one-way Google Flights SSR scrape results."""
    data = json.loads(path.read_text())
    rows: list[dict[str, Any]] = []
    for entry in data:
        q = entry.get("query") or {}
        if q.get("ret_date"):
            continue
        d = entry.get("data") or {}
        cabin = q.get("cabin") or "economy"
        url = d.get("url")
        for item in d.get("items") or []:
            origin = item.get("origin") or q.get("orig")
            dest = item.get("destination") or q.get("dest")
            dep_date = item.get("dep_date") or q.get("date")
            arr_date = item.get("arr_date")
            price = item.get("price_usd")
            if not origin or not dest or not dep_date or price is None:
                continue
            via = item.get("via_airports") or []
            carriers = item.get("carriers")
            flights_str = item.get("flights") or ""
            raw_text = " | ".join(
                str(x)
                for x in (
                    f"{dep_date} {item.get('dep_time') or '?'}",
                    f"{arr_date or '?'} {item.get('arr_time') or '?'}",
                    carriers or "",
                    flights_str,
                    f"{origin}-{dest}",
                    f"stops={item.get('stops')}",
                    f"${int(price)}",
                )
                if x
            )
            rows.append({
                "checked_at": checked_at,
                "source": "google_flights",
                "source_url": url,
                "origin": origin,
                "destination": dest,
                "dep_date": dep_date,
                "dep_time": item.get("dep_time"),
                "arr_date": arr_date,
                "arr_time": item.get("arr_time"),
                "duration_min": item.get("duration_min"),
                "stops": item.get("stops"),
                "via_airports": via,
                "layover_note": item.get("layover_note"),
                "carriers": carriers,
                "cabin": cabin,
                "price_usd": int(price),
                "self_transfer": int(item.get("self_transfer") or 0),
                "airport_change": int(item.get("airport_change") or 0),
                "bags_note": item.get("bags_note"),
                "co2_kg": item.get("co2_kg"),
                "raw_text": raw_text,
            })
    return upsert_flights(conn, rows, checked_at)


def ingest_ssr_rt_batch(conn: sqlite3.Connection, path: Path, checked_at: str) -> int:
    """Ingest round-trip or open-jaw Google Flights SSR scrape results."""
    data = json.loads(path.read_text())
    rows: list[dict[str, Any]] = []
    for entry in data:
        q = entry.get("query") or {}
        ret_date = q.get("ret_date")
        if not ret_date:
            continue
        d = entry.get("data") or {}
        cabin = q.get("cabin") or "economy"
        url = d.get("url")
        q_ret_orig = q.get("ret_orig")
        q_ret_dest = q.get("ret_dest")
        for item in d.get("items") or []:
            out_orig = item.get("origin") or q.get("orig")
            out_dest = item.get("destination") or q.get("dest")
            out_date = item.get("dep_date") or q.get("date")
            price = item.get("price_usd")
            if not out_orig or not out_dest or not out_date or price is None:
                continue
            ret_orig = item.get("ret_origin") or q_ret_orig or out_dest
            ret_dest = item.get("ret_dest") or q_ret_dest or out_orig
            carriers = item.get("carriers")
            flights_str = item.get("flights") or ""
            raw_text = " | ".join(
                str(x)
                for x in (
                    f"RT {out_orig}-{out_dest} {out_date} {item.get('dep_time') or '?'}->{item.get('arr_time') or '?'}",
                    f"RET {ret_orig}-{ret_dest} {ret_date}",
                    carriers or "",
                    flights_str,
                    f"stops={item.get('stops')}",
                    f"${int(price)}",
                )
                if x
            )
            rows.append({
                "checked_at": checked_at,
                "source": "google_flights",
                "source_url": url,
                "out_origin": out_orig,
                "out_dest": out_dest,
                "out_date": out_date,
                "out_dep_time": item.get("dep_time"),
                "out_arr_date": item.get("arr_date"),
                "out_arr_time": item.get("arr_time"),
                "out_duration_min": item.get("duration_min"),
                "out_stops": item.get("stops"),
                "out_via": item.get("via_airports") or [],
                "out_layover_note": item.get("layover_note"),
                "ret_origin": ret_orig,
                "ret_dest": ret_dest,
                "ret_date": item.get("ret_date") or ret_date,
                "ret_dep_time": item.get("ret_dep_time"),
                "ret_arr_date": item.get("ret_arr_date"),
                "ret_arr_time": item.get("ret_arr_time"),
                "ret_duration_min": item.get("ret_duration_min"),
                "ret_stops": item.get("ret_stops"),
                "ret_via": item.get("ret_via") or [],
                "ret_layover_note": item.get("ret_layover_note"),
                "carriers": carriers,
                "cabin": cabin,
                "price_usd": int(price),
                "self_transfer": int(item.get("self_transfer") or 0),
                "bags_note": item.get("bags_note"),
                "raw_text": raw_text,
            })
    return upsert_round_trips(conn, rows, checked_at)


def export_graph(conn: sqlite3.Connection, out_path: Path = DEFAULT_GRAPH) -> dict[str, Any]:
    """Export the SQLite tables into an adjacency/graph JSON snapshot."""
    airports = [dict(r) for r in conn.execute("SELECT iata, role FROM airports ORDER BY iata")]
    edges = []
    out_counts: dict[str, int] = {}
    in_counts: dict[str, int] = {}
    for r in conn.execute("SELECT * FROM flights ORDER BY dep_date, origin, destination, price_usd"):
        d = dict(r)
        d["via_airports"] = json.loads(d["via_airports"])
        d["self_transfer"] = bool(d["self_transfer"])
        d["airport_change"] = bool(d["airport_change"])
        edges.append(d)
        out_counts[d["origin"]] = out_counts.get(d["origin"], 0) + 1
        in_counts[d["destination"]] = in_counts.get(d["destination"], 0) + 1

    round_trips = []
    for r in conn.execute("SELECT * FROM round_trips ORDER BY out_date, ret_date, out_origin, out_dest, price_usd"):
        d = dict(r)
        d["out_via"] = json.loads(d["out_via"])
        d["ret_via"] = json.loads(d["ret_via"])
        d["self_transfer"] = bool(d["self_transfer"])
        round_trips.append(d)

    nodes = [
        {
            "iata": a["iata"],
            "role": a["role"],
            "out_edges": out_counts.get(a["iata"], 0),
            "in_edges": in_counts.get(a["iata"], 0),
        }
        for a in airports
    ]
    ground_legs = [
        dict(r)
        for r in conn.execute("SELECT * FROM ground_legs ORDER BY origin, destination, price_usd, operator")
    ]
    baggage_rules = [
        dict(r)
        for r in conn.execute("SELECT * FROM baggage_rules ORDER BY carrier")
    ]
    sources = sorted({e["source"] for e in edges} | {rt["source"] for rt in round_trips})
    checked_dates = sorted({e["checked_at"] for e in edges} | {rt["checked_at"] for rt in round_trips})
    graph = {
        "meta": {
            "checked_at": checked_dates[-1] if checked_dates else None,
            "node_count": len(nodes),
            "edge_count": len(edges),
            "round_trip_count": len(round_trips),
            "ground_leg_count": len(ground_legs),
            "baggage_rule_count": len(baggage_rules),
            "sources": sources,
        },
        "nodes": nodes,
        "edges": edges,
        "round_trips": round_trips,
        "ground_legs": ground_legs,
        "baggage_rules": baggage_rules,
    }
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(graph, indent=2))
    return graph


def audit_db(conn: sqlite3.Connection) -> dict[str, Any]:
    """Audit row counts, invalid fields, sources, and checked_at coverage."""
    counts = {
        tbl: conn.execute(f"SELECT COUNT(*) FROM {tbl}").fetchone()[0]
        for tbl in ("airports", "flights", "round_trips", "ground_legs", "baggage_rules")
    }
    invalid = {
        "flights_bad_price": conn.execute(
            "SELECT COUNT(*) FROM flights WHERE price_usd IS NULL OR price_usd <= 0"
        ).fetchone()[0],
        "flights_bad_duration": conn.execute(
            "SELECT COUNT(*) FROM flights WHERE duration_min IS NOT NULL AND duration_min <= 0"
        ).fetchone()[0],
        "flights_missing_keys": conn.execute(
            "SELECT COUNT(*) FROM flights WHERE origin IS NULL OR destination IS NULL OR dep_date IS NULL"
        ).fetchone()[0],
        "rt_bad_price": conn.execute(
            "SELECT COUNT(*) FROM round_trips WHERE price_usd IS NULL OR price_usd <= 0"
        ).fetchone()[0],
        "rt_bad_duration": conn.execute(
            "SELECT COUNT(*) FROM round_trips WHERE (out_duration_min IS NOT NULL AND out_duration_min <= 0) OR (ret_duration_min IS NOT NULL AND ret_duration_min <= 0)"
        ).fetchone()[0],
        "ground_bad_price": conn.execute(
            "SELECT COUNT(*) FROM ground_legs WHERE price_usd IS NULL OR price_usd < 0"
        ).fetchone()[0],
    }
    warnings = {
        "flights_missing_times": conn.execute(
            "SELECT COUNT(*) FROM flights WHERE dep_time IS NULL OR arr_time IS NULL"
        ).fetchone()[0],
    }
    sources = sorted(
        {r[0] for r in conn.execute("SELECT DISTINCT source FROM flights")}
        | {r[0] for r in conn.execute("SELECT DISTINCT source FROM round_trips")}
    )
    dates = sorted(
        {r[0] for r in conn.execute("SELECT DISTINCT checked_at FROM flights")}
        | {r[0] for r in conn.execute("SELECT DISTINCT checked_at FROM round_trips")}
    )
    cabins: dict[str, int] = {}
    for tbl in ("flights", "round_trips"):
        for r in conn.execute(f"SELECT cabin, COUNT(*) FROM {tbl} GROUP BY cabin"):
            cabins[r[0]] = cabins.get(r[0], 0) + r[1]

    return {
        "ok": all(v == 0 for v in invalid.values()),
        "counts": counts,
        "invalid": invalid,
        "warnings": warnings,
        "sources": sources,
        "checked_at_range": [dates[0], dates[-1]] if dates else None,
        "cabins": cabins,
    }


def _parse_hhmm(day: dt.date, hhmm: str) -> dt.datetime:
    h, m = map(int, hhmm.split(":"))
    return dt.datetime(day.year, day.month, day.day, h, m)


def _match_carrier_rules(
    carriers_raw: str | None,
    rules_by_carrier: dict[str, dict[str, Any]],
) -> list[dict[str, Any]]:
    if not carriers_raw:
        return []
    parts = [p.strip().lower() for p in carriers_raw.split(",") if p.strip()]
    matched: list[dict[str, Any]] = []
    seen_keys: set[str] = set()
    for part in parts:
        if part in rules_by_carrier and part not in seen_keys:
            matched.append(rules_by_carrier[part])
            seen_keys.add(part)
            continue
        for key, rule in rules_by_carrier.items():
            if key not in seen_keys and (key in part or part in key):
                matched.append(rule)
                seen_keys.add(key)
    return matched


def _estimate_bag_fee(
    flight: dict[str, Any],
    bags_mode: str,
    rules_by_carrier: dict[str, dict[str, Any]],
    directions: int = 1,
) -> tuple[float, bool]:
    """Estimate bag fee USD across matched carrier rules; fees apply per direction."""
    if bags_mode == "none":
        return 0.0, True
    note = (flight.get("bags_note") or "").lower()
    matched_rules = _match_carrier_rules(flight.get("carriers"), rules_by_carrier)

    if bags_mode == "carryon":
        if "carryon:1" in note:
            return 0.0, True
        if matched_rules:
            fee = 0.0
            known = True
            for rule in matched_rules:
                if not rule["carryon_included"]:
                    est = rule.get("carryon_est_usd")
                    if est is None:
                        known = False
                    else:
                        fee = max(fee, float(est))
            if "carryon:0" in note and fee == 0.0:
                return 0.0, False
            return fee * directions, known
        return 0.0, False

    if "checked:1" in note:
        return 0.0, True
    if matched_rules:
        fee = 0.0
        known = True
        for rule in matched_rules:
            if not rule["checked_included"]:
                est = rule.get("checked_est_usd")
                if est is None:
                    known = False
                else:
                    fee = max(fee, float(est))
        if fee == 0.0 and any(not r["checked_included"] for r in matched_rules):
            return 0.0, False
        return fee * directions, known
    return 0.0, False


def _next_ground_options(
    leg: dict[str, Any],
    ready_dt: dt.datetime,
    intl_arrival: bool,
) -> list[tuple[dt.datetime, dt.datetime, float, str]]:
    """Compute next departure option(s) for a ground leg from schedule_json."""
    op = leg["operator"]
    dur = int(leg.get("duration_min") or 0)
    base_price = float(leg.get("price_usd") or 0.0)
    buf_min = int(leg.get("intl_buffer_min") or 0) if intl_arrival else int(leg.get("buffer_min") or 0)
    earliest = ready_dt + dt.timedelta(minutes=buf_min)

    sched_raw = leg.get("schedule_json")
    sched: dict[str, Any] = {}
    if isinstance(sched_raw, dict):
        sched = sched_raw
    elif isinstance(sched_raw, str) and sched_raw.strip():
        try:
            sched = json.loads(sched_raw)
        except json.JSONDecodeError:
            sched = {}

    mode = sched.get("mode")
    if not sched or mode == "on_demand":
        return [(earliest, earliest + dt.timedelta(minutes=dur), base_price, op)]

    if mode == "frequency":
        interval = max(1, int(sched.get("interval_min") or 15))
        first_s = sched.get("first") or "00:00"
        last_s = sched.get("last") or "23:59"
        for day_off in (-1, 0, 1):
            day = earliest.date() + dt.timedelta(days=day_off)
            start_dt = _parse_hhmm(day, first_s)
            end_dt = _parse_hhmm(day, last_s)
            if end_dt < start_dt:
                end_dt += dt.timedelta(days=1)
            cur = start_dt
            while cur <= end_dt:
                if cur >= earliest:
                    return [(cur, cur + dt.timedelta(minutes=dur), base_price, f"{op} {cur.strftime('%H:%M')}")]
                cur += dt.timedelta(minutes=interval)
        return []

    dates_map = sched.get("dates") or {}
    default_times = sched.get("times") or []
    for day_off in (0, 1):
        day = earliest.date() + dt.timedelta(days=day_off)
        day_entries = dates_map.get(day.isoformat())
        if day_entries is None:
            day_entries = default_times
        for entry in day_entries:
            if isinstance(entry, (list, tuple)):
                hhmm = str(entry[0])
                fare = float(entry[1]) if len(entry) > 1 and entry[1] is not None else base_price
            elif isinstance(entry, dict):
                hhmm = str(entry["time"])
                fare = float(entry.get("price_usd", base_price))
            else:
                hhmm = str(entry)
                fare = base_price
            dep = _parse_hhmm(day, hhmm)
            if dep >= earliest:
                return [(dep, dep + dt.timedelta(minutes=dur), fare, f"{op} {hhmm}")]
    return []


def find_weighted_paths(
    conn: sqlite3.Connection,
    origin: str,
    targets: tuple[str, ...],
    max_price: int = 1500,
    cabin: str = "economy",
    mixed_cabin: str | None = None,
    min_connect_hours: float = 3.0,
    max_stopover_hours: float = 96.0,
    usd_per_hour: float = 5.0,
    self_transfer_penalty: float = 40.0,
    airport_change_penalty: float = 40.0,
    earliest_departure: str | None = None,
    latest_departure: str | None = None,
    sort_by: str = "score",
    allow_metro_transfer: bool = True,
    limit: int = 15,
) -> list[dict[str, Any]]:
    """Find top 1-hop or 2-hop flight paths weighted by fare, travel hours, and transfer penalties."""
    target_set = set(targets)
    if mixed_cabin:
        rows = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM flights WHERE ((origin = ? AND cabin = ?) OR (destination IN ({}) AND cabin = ?)) AND price_usd <= ? ORDER BY price_usd".format(
                    ",".join("?" for _ in targets)
                ),
                (origin, cabin, *targets, mixed_cabin, max_price),
            )
        ]
    else:
        rows = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM flights WHERE cabin = ? AND price_usd <= ? ORDER BY price_usd",
                (cabin, max_price),
            )
        ]

    by_origin: dict[str, list[dict[str, Any]]] = {}
    for r in rows:
        by_origin.setdefault(r["origin"], []).append(r)

    candidates: list[dict[str, Any]] = []
    for leg1 in by_origin.get(origin, []):
        if leg1["cabin"] != cabin:
            continue
        if earliest_departure and leg1["dep_date"] < earliest_departure:
            continue
        if latest_departure and leg1["dep_date"] > latest_departure:
            continue
        if not mixed_cabin and leg1["destination"] in target_set:
            dur_h = (leg1["duration_min"] or 0) / 60.0
            score = leg1["price_usd"] + usd_per_hour * dur_h + self_transfer_penalty * leg1["self_transfer"]
            candidates.append({
                "score": round(score, 1),
                "total_usd": leg1["price_usd"],
                "total_hours": round(dur_h, 1),
                "legs": [leg1],
                "stopover_hours": 0.0,
                "metro_transfer": False,
            })
            continue

        arr1 = parse_dt(leg1["arr_date"], leg1["arr_time"])
        if not arr1:
            continue
        hub1 = leg1["destination"]
        leg2_origins = [hub1]
        if allow_metro_transfer:
            leg2_origins.extend(ap for ap in METRO_PEERS.get(hub1, ()) if ap != hub1)
        leg2_cabin = mixed_cabin or cabin
        for hub2 in leg2_origins:
            metro_transfer = hub2 != hub1
            req_gap = max(min_connect_hours, 5.0) if metro_transfer else min_connect_hours
            for leg2 in by_origin.get(hub2, []):
                if leg2["cabin"] != leg2_cabin or leg2["destination"] not in target_set:
                    continue
                total_usd = leg1["price_usd"] + leg2["price_usd"]
                if total_usd > max_price:
                    continue
                dep2 = parse_dt(leg2["dep_date"], leg2["dep_time"])
                if not dep2:
                    continue
                gap_h = (dep2 - arr1).total_seconds() / 3600.0
                if gap_h < req_gap or gap_h > max_stopover_hours:
                    continue
                total_h = ((leg1["duration_min"] or 0) + (leg2["duration_min"] or 0)) / 60.0 + gap_h
                transfers = 1 + leg1["self_transfer"] + leg2["self_transfer"]
                ap_penalty = airport_change_penalty if (metro_transfer or leg1["airport_change"] or leg2["airport_change"]) else 0.0
                score = total_usd + usd_per_hour * total_h + self_transfer_penalty * transfers + ap_penalty
                candidates.append({
                    "score": round(score, 1),
                    "total_usd": total_usd,
                    "total_hours": round(total_h, 1),
                    "legs": [leg1, leg2],
                    "stopover_hours": round(gap_h, 1),
                    "metro_transfer": metro_transfer,
                })

    if sort_by == "price":
        candidates.sort(key=lambda c: (c["total_usd"], c["total_hours"], c["score"]))
    else:
        candidates.sort(key=lambda c: (c["score"], c["total_usd"]))

    seen = set()
    unique = []
    for c in candidates:
        sig = tuple((l["origin"], l["destination"], l["dep_date"], l["dep_time"], l["carriers"]) for l in c["legs"])
        if sig in seen:
            continue
        seen.add(sig)
        unique.append(c)
        if len(unique) >= limit:
            break
    return unique


def find_dijkstra_paths(
    conn: sqlite3.Connection,
    origin: str,
    targets: tuple[str, ...],
    max_price: int = 1500,
    max_air_legs: int = 3,
    max_ground_legs: int = 4,
    cabin: str = "economy",
    mixed_cabin: str | None = None,
    min_connect_hours: float = 3.0,
    max_stopover_hours: float = 96.0,
    earliest_departure: str | None = None,
    latest_departure: str | None = None,
    latest_arrival: str | None = None,
    usd_per_hour: float = 5.0,
    self_transfer_penalty: float = 40.0,
    airport_change_penalty: float = 40.0,
    bags: str = "none",
    sort_by: str = "score",
    allow_metro_transfer: bool = True,
    limit: int = 15,
) -> list[dict[str, Any]]:
    """Run time-expanded multi-hop Dijkstra over air, metro-transfer, and ground-transit edges."""
    target_set = set(targets)
    latest_arr_dt = None
    if latest_arrival:
        latest_arr_dt = dt.datetime.fromisoformat(
            latest_arrival if len(latest_arrival) > 10 else f"{latest_arrival}T23:59:00"
        )
    rules_by_carrier = {
        r["carrier"].lower(): dict(r)
        for r in conn.execute("SELECT * FROM baggage_rules")
    }

    cabins_needed = {cabin}
    if mixed_cabin:
        cabins_needed.add(mixed_cabin)
    placeholders = ",".join("?" for _ in cabins_needed)
    air_rows = [
        dict(r)
        for r in conn.execute(
            f"SELECT * FROM flights WHERE cabin IN ({placeholders}) AND price_usd <= ? ORDER BY price_usd",
            (*cabins_needed, max_price),
        )
    ]
    air_by_orig: dict[str, list[dict[str, Any]]] = {}
    for r in air_rows:
        air_by_orig.setdefault(r["origin"], []).append(r)

    ground_by_orig: dict[str, list[dict[str, Any]]] = {}
    all_ground_legs = [dict(r) for r in conn.execute("SELECT * FROM ground_legs ORDER BY price_usd")]
    for d in all_ground_legs:
        ground_by_orig.setdefault(d["origin"], []).append(d)
    gateway_nodes = target_set | {g["origin"] for g in all_ground_legs} | {g["destination"] for g in all_ground_legs}

    pq: list[tuple[float, float, int, int, str, str, int, tuple[dict[str, Any], ...], bool, bool]] = []
    counter = 0

    for leg1 in air_by_orig.get(origin, []):
        if leg1["cabin"] != cabin:
            continue
        if earliest_departure and leg1["dep_date"] < earliest_departure:
            continue
        if latest_departure and leg1["dep_date"] > latest_departure:
            continue
        if mixed_cabin and leg1["destination"] in target_set:
            continue
        dep_dt = parse_dt(leg1["dep_date"], leg1["dep_time"])
        arr_dt = parse_dt(leg1["arr_date"], leg1["arr_time"])
        if not dep_dt or not arr_dt:
            continue
        if latest_arr_dt and arr_dt > latest_arr_dt:
            continue
        bag_fee, bag_known = _estimate_bag_fee(leg1, bags, rules_by_carrier, directions=1)
        usd = float(leg1["price_usd"]) + bag_fee
        if usd > max_price:
            continue
        dur_min = int(leg1["duration_min"] or ((arr_dt - dep_dt).total_seconds() // 60))
        pen = self_transfer_penalty * leg1["self_transfer"] + airport_change_penalty * leg1["airport_change"]
        score = usd + usd_per_hour * (dur_min / 60.0) + pen
        prio = usd + 1e-4 * dur_min if sort_by == "price" else score
        edge = {**leg1, "kind": "air", "bag_fee_usd": bag_fee, "bag_known": bag_known}
        counter += 1
        heapq.heappush(pq, (prio, score, counter, 1, leg1["destination"], arr_dt.isoformat(), dur_min, (edge,), True, bag_known))

    bucket_counts: dict[tuple[str, int, str], int] = {}
    results: list[dict[str, Any]] = []
    seen_sigs: set[tuple[Any, ...]] = set()

    while pq and len(results) < limit:
        _, score, _, air_used, node, cur_iso, total_min, path, is_air_node, all_bags_known = heapq.heappop(pq)
        cur_dt = dt.datetime.fromisoformat(cur_iso)
        cur_usd = sum(float(e.get("price_usd") or 0.0) + float(e.get("bag_fee_usd") or 0.0) for e in path)

        if node in target_set:
            sig = tuple((e["kind"], e["origin"], e["destination"], e.get("dep_date"), e.get("dep_time"), e.get("operator") or e.get("carriers")) for e in path)
            if sig not in seen_sigs:
                seen_sigs.add(sig)
                results.append({
                    "score": round(score, 1),
                    "total_usd": round(cur_usd, 2),
                    "total_hours": round(total_min / 60.0, 1),
                    "air_legs": air_used,
                    "all_bags_known": all_bags_known,
                    "legs": list(path),
                })
            continue

        bucket = (node, air_used, cur_dt.strftime("%Y-%m-%d %H"))
        cap = max(8, limit) if node in gateway_nodes else 4
        if bucket_counts.get(bucket, 0) >= cap:
            continue
        bucket_counts[bucket] = bucket_counts.get(bucket, 0) + 1

        visited = {e["origin"] for e in path} | {e["destination"] for e in path}

        if is_air_node and air_used < max_air_legs:
            next_origins = [node]
            if allow_metro_transfer:
                next_origins.extend(ap for ap in METRO_PEERS.get(node, ()) if ap != node)
            for ap2 in next_origins:
                metro_tx = ap2 != node
                req_gap_h = max(min_connect_hours, 5.0) if metro_tx else min_connect_hours
                for nxt in air_by_orig.get(ap2, []):
                    if nxt["destination"] in visited:
                        continue
                    if mixed_cabin and nxt["cabin"] != mixed_cabin:
                        continue
                    if not mixed_cabin and nxt["cabin"] != cabin:
                        continue
                    dep2 = parse_dt(nxt["dep_date"], nxt["dep_time"])
                    arr2 = parse_dt(nxt["arr_date"], nxt["arr_time"])
                    if not dep2 or not arr2:
                        continue
                    if latest_arr_dt and arr2 > latest_arr_dt:
                        continue
                    gap_h = (dep2 - cur_dt).total_seconds() / 3600.0
                    if gap_h < req_gap_h or gap_h > max_stopover_hours:
                        continue
                    bag_fee, bag_known = _estimate_bag_fee(nxt, bags, rules_by_carrier, directions=1)
                    new_usd = cur_usd + float(nxt["price_usd"]) + bag_fee
                    if new_usd > max_price:
                        continue
                    gap_min = int((dep2 - cur_dt).total_seconds() // 60)
                    added_min = gap_min + int(nxt["duration_min"] or ((arr2 - dep2).total_seconds() // 60))
                    new_min = total_min + added_min
                    pen = self_transfer_penalty * (1 + nxt["self_transfer"]) + (
                        airport_change_penalty if (metro_tx or nxt["airport_change"]) else 0.0
                    )
                    new_score = score + float(nxt["price_usd"]) + bag_fee + usd_per_hour * (added_min / 60.0) + pen
                    new_prio = new_usd + 1e-4 * new_min if sort_by == "price" else new_score
                    edge = {**nxt, "kind": "air", "bag_fee_usd": bag_fee, "bag_known": bag_known, "metro_transfer": metro_tx}
                    counter += 1
                    heapq.heappush(
                        pq,
                        (new_prio, new_score, counter, air_used + 1, nxt["destination"], arr2.isoformat(), new_min, path + (edge,), True, all_bags_known and bag_known),
                    )

        ground_used = sum(1 for e in path if e["kind"] == "ground")
        if ground_used < max_ground_legs:
            intl_arr = bool(is_air_node and (path[-1].get("duration_min") or 0) >= 300)
            for gleg in ground_by_orig.get(node, []):
                if gleg["destination"] in visited:
                    continue
                for dep_g, arr_g, fare_g, label_g in _next_ground_options(gleg, cur_dt, intl_arr):
                    if latest_arr_dt and arr_g > latest_arr_dt:
                        continue
                    new_usd = cur_usd + fare_g
                    if new_usd > max_price:
                        continue
                    added_min = max(0, int((arr_g - cur_dt).total_seconds() // 60))
                    new_min = total_min + added_min
                    new_score = score + fare_g + usd_per_hour * (added_min / 60.0)
                    new_prio = new_usd + 1e-4 * new_min if sort_by == "price" else new_score
                    edge = {
                        "kind": "ground",
                        "operator": label_g,
                        "origin": gleg["origin"],
                        "destination": gleg["destination"],
                        "dep_date": dep_g.date().isoformat(),
                        "dep_time": dep_g.strftime("%H:%M"),
                        "arr_date": arr_g.date().isoformat(),
                        "arr_time": arr_g.strftime("%H:%M"),
                        "duration_min": gleg["duration_min"],
                        "price_usd": fare_g,
                        "bag_fee_usd": 0.0,
                    }
                    counter += 1
                    heapq.heappush(
                        pq,
                        (new_prio, new_score, counter, air_used, gleg["destination"], arr_g.isoformat(), new_min, path + (edge,), False, all_bags_known),
                    )

    return results


def find_round_trips(
    conn: sqlite3.Connection,
    origins: tuple[str, ...] | None = None,
    dests: tuple[str, ...] | None = None,
    cabin: str = "economy",
    max_price: int = 3000,
    bags: str = "none",
    usd_per_hour: float = 5.0,
    self_transfer_penalty: float = 40.0,
    sort_by: str = "score",
    limit: int = 15,
) -> list[dict[str, Any]]:
    """Query and rank stored round-trip fares with estimated two-way bag fees."""
    rules_by_carrier = {
        r["carrier"].lower(): dict(r)
        for r in conn.execute("SELECT * FROM baggage_rules")
    }
    clauses = ["cabin = ?", "price_usd <= ?"]
    params: list[Any] = [cabin, max_price]
    if origins:
        clauses.append(f"out_origin IN ({','.join('?' for _ in origins)})")
        params.extend(origins)
    if dests:
        clauses.append(f"out_dest IN ({','.join('?' for _ in dests)})")
        params.extend(dests)

    sql = f"SELECT * FROM round_trips WHERE {' AND '.join(clauses)} ORDER BY price_usd"
    out: list[dict[str, Any]] = []
    for r in conn.execute(sql, params):
        d = dict(r)
        bag_fee, bag_known = _estimate_bag_fee(d, bags, rules_by_carrier, directions=2)
        total_usd = float(d["price_usd"]) + bag_fee
        if total_usd > max_price:
            continue
        dur_min = (d.get("out_duration_min") or 0) + (d.get("ret_duration_min") or 0)
        pen = self_transfer_penalty * int(d.get("self_transfer") or 0)
        score = total_usd + usd_per_hour * (dur_min / 60.0) + pen
        d["bag_fee_usd"] = bag_fee
        d["bag_known"] = bag_known
        d["total_usd"] = round(total_usd, 2)
        d["score"] = round(score, 1)
        out.append(d)

    if sort_by == "price":
        out.sort(key=lambda x: (x["total_usd"], x["score"]))
    else:
        out.sort(key=lambda x: (x["score"], x["total_usd"]))
    return out[:limit]


def _add_filter_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("--origin", required=True)
    p.add_argument("--targets", required=True, help="Comma-separated destination codes")
    p.add_argument("--max-price", type=int, default=1500)
    p.add_argument("--cabin", default="economy")
    p.add_argument("--mixed-cabin", choices=["premium", "business", "first"], default=None)
    p.add_argument("--min-connect-hours", type=float, default=3.0)
    p.add_argument("--max-stopover-hours", type=float, default=96.0)
    p.add_argument("--earliest-departure", default=None)
    p.add_argument("--latest-departure", default=None)
    p.add_argument("--usd-per-hour", type=float, default=5.0)
    p.add_argument("--self-transfer-penalty", type=float, default=40.0)
    p.add_argument("--airport-change-penalty", type=float, default=40.0)
    p.add_argument("--sort", choices=["score", "price"], default="score")
    p.add_argument("--no-metro-transfer", action="store_true")
    p.add_argument("--limit", type=int, default=15)


def main() -> None:
    parser = argparse.ArgumentParser(description="Durable SQLite flight graph & multi-hop router")
    parser.add_argument("--db", type=Path, default=DEFAULT_DB)
    parser.add_argument("--graph", type=Path, default=DEFAULT_GRAPH)
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("init", help="Initialize the SQLite database schema")

    ing = sub.add_parser("ingest", help="Ingest scrape JSON files and export graph JSON")
    ing.add_argument("--ssr", type=Path, nargs="*", default=[])
    ing.add_argument("--dom", type=Path, nargs="*", default=[])
    ing.add_argument("--flights-json", type=Path, nargs="*", default=[])
    ing.add_argument("--rt-json", type=Path, nargs="*", default=[])
    ing.add_argument("--checked-at", default=dt.date.today().isoformat())

    sg = sub.add_parser("seed-ground", help="Upsert ground_legs from a JSON array file")
    sg.add_argument("file", type=Path)
    sg.add_argument("--checked-at", default=dt.date.today().isoformat())

    sb = sub.add_parser("seed-bags", help="Upsert baggage_rules from a JSON array file")
    sb.add_argument("file", type=Path)
    sb.add_argument("--checked-at", default=dt.date.today().isoformat())

    sub.add_parser("export", help="Export SQLite database to graph JSON")

    aud = sub.add_parser("audit", help="Inspect database counts and integrity")
    aud.add_argument("--strict", action="store_true", help="Exit 1 if any integrity error count > 0")

    qry = sub.add_parser("paths", help="Run weighted 1-or-2-hop flight search")
    _add_filter_args(qry)

    rte = sub.add_parser("route", help="Run time-expanded Dijkstra air+ground routing")
    _add_filter_args(rte)
    rte.add_argument("--max-air-legs", type=int, default=3)
    rte.add_argument("--max-ground-legs", type=int, default=4)
    rte.add_argument("--latest-arrival", default=None)
    rte.add_argument("--bags", choices=["none", "carryon", "checked"], default="none")

    rts = sub.add_parser("round-trips", help="Rank stored round-trip fares with bag estimates")
    rts.add_argument("--origins", default=None, help="Comma-separated outbound origin codes")
    rts.add_argument("--dests", default=None, help="Comma-separated outbound destination codes")
    rts.add_argument("--cabin", default="economy")
    rts.add_argument("--max-price", type=int, default=3000)
    rts.add_argument("--bags", choices=["none", "carryon", "checked"], default="none")
    rts.add_argument("--usd-per-hour", type=float, default=5.0)
    rts.add_argument("--self-transfer-penalty", type=float, default=40.0)
    rts.add_argument("--sort", choices=["score", "price"], default="score")
    rts.add_argument("--limit", type=int, default=15)

    args = parser.parse_args()
    conn = init_db(args.db)

    if args.cmd == "init":
        print(f"Initialized {args.db}")
    elif args.cmd == "ingest":
        total = 0
        for p in args.ssr:
            total += ingest_ssr_batch(conn, p, args.checked_at) + ingest_ssr_rt_batch(conn, p, args.checked_at)
        for p in args.dom:
            total += ingest_google_batch(conn, p, args.checked_at) + ingest_dom_rt_batch(conn, p, args.checked_at)
        for p in args.flights_json:
            total += upsert_flights(conn, json.loads(p.read_text()), args.checked_at)
        for p in args.rt_json:
            total += upsert_round_trips(conn, json.loads(p.read_text()), args.checked_at)
        graph = export_graph(conn, args.graph)
        print(
            f"Ingested {total} rows -> {args.db} | Graph: {args.graph} "
            f"({graph['meta']['node_count']} airports, {graph['meta']['edge_count']} one-way edges, "
            f"{graph['meta']['round_trip_count']} round trips)"
        )
    elif args.cmd == "seed-ground":
        n = upsert_ground_legs(conn, json.loads(args.file.read_text()), args.checked_at)
        print(f"Upserted {n} ground legs into {args.db}")
    elif args.cmd == "seed-bags":
        n = upsert_baggage_rules(conn, json.loads(args.file.read_text()), args.checked_at)
        print(f"Upserted {n} baggage rules into {args.db}")
    elif args.cmd == "export":
        graph = export_graph(conn, args.graph)
        print(json.dumps(graph["meta"], indent=2))
    elif args.cmd == "audit":
        report = audit_db(conn)
        print(json.dumps(report, indent=2))
        if args.strict and not report["ok"]:
            raise SystemExit(1)
    elif args.cmd == "paths":
        targets = tuple(t.strip().upper() for t in args.targets.split(",") if t.strip())
        paths = find_weighted_paths(
            conn,
            origin=args.origin.upper(),
            targets=targets,
            max_price=args.max_price,
            cabin=args.cabin,
            mixed_cabin=args.mixed_cabin,
            min_connect_hours=args.min_connect_hours,
            max_stopover_hours=args.max_stopover_hours,
            earliest_departure=args.earliest_departure,
            latest_departure=args.latest_departure,
            usd_per_hour=args.usd_per_hour,
            self_transfer_penalty=args.self_transfer_penalty,
            airport_change_penalty=args.airport_change_penalty,
            sort_by=args.sort,
            allow_metro_transfer=not args.no_metro_transfer,
            limit=args.limit,
        )
        for i, p in enumerate(paths, 1):
            legs_str = " -> ".join(
                f"{l['origin']}-{l['destination']} ({l['dep_date']} {l['dep_time'] or '?'}, ${l['price_usd']}, {l['carriers'] or l['source']})"
                for l in p["legs"]
            )
            print(f"{i:2d}. score={p['score']:6.1f} | ${p['total_usd']:4d} | {p['total_hours']:4.1f}h (gap {p['stopover_hours']}h) | {legs_str}")
    elif args.cmd == "route":
        targets = tuple(t.strip().upper() for t in args.targets.split(",") if t.strip())
        paths = find_dijkstra_paths(
            conn,
            origin=args.origin.upper(),
            targets=targets,
            max_price=args.max_price,
            max_air_legs=args.max_air_legs,
            max_ground_legs=args.max_ground_legs,
            cabin=args.cabin,
            mixed_cabin=args.mixed_cabin,
            min_connect_hours=args.min_connect_hours,
            max_stopover_hours=args.max_stopover_hours,
            earliest_departure=args.earliest_departure,
            latest_departure=args.latest_departure,
            latest_arrival=args.latest_arrival,
            usd_per_hour=args.usd_per_hour,
            self_transfer_penalty=args.self_transfer_penalty,
            airport_change_penalty=args.airport_change_penalty,
            bags=args.bags,
            sort_by=args.sort,
            allow_metro_transfer=not args.no_metro_transfer,
            limit=args.limit,
        )
        for i, p in enumerate(paths, 1):
            bag_flag = "" if p["all_bags_known"] or args.bags == "none" else " [bag?]"
            legs_str = " -> ".join(
                f"{l['origin']}-{l['destination']} ({l['dep_date']} {l['dep_time'] or '?'}->{l['arr_time'] or '?'}, ${l['price_usd']:.2f}".rstrip("0").rstrip(".")
                + (f"+${l['bag_fee_usd']:.0f}bag" if l.get("bag_fee_usd") else "")
                + f", {l.get('carriers') or l.get('operator') or l.get('source')})"
                for l in p["legs"]
            )
            print(f"{i:2d}. score={p['score']:6.1f} | ${p['total_usd']:7.2f}{bag_flag} | {p['total_hours']:4.1f}h | {legs_str}")
    elif args.cmd == "round-trips":
        origins = tuple(o.strip().upper() for o in args.origins.split(",") if o.strip()) if args.origins else None
        dests = tuple(d.strip().upper() for d in args.dests.split(",") if d.strip()) if args.dests else None
        rows = find_round_trips(
            conn,
            origins=origins,
            dests=dests,
            cabin=args.cabin,
            max_price=args.max_price,
            bags=args.bags,
            usd_per_hour=args.usd_per_hour,
            self_transfer_penalty=args.self_transfer_penalty,
            sort_by=args.sort,
            limit=args.limit,
        )
        for i, rt in enumerate(rows, 1):
            bag_flag = "" if rt["bag_known"] or args.bags == "none" else " [bag?]"
            print(
                f"{i:2d}. score={rt['score']:6.1f} | ${rt['total_usd']:7.2f}{bag_flag} "
                f"(base ${rt['price_usd']} + bag ${rt['bag_fee_usd']:.0f}) | "
                f"{rt['out_origin']}-{rt['out_dest']} {rt['out_date']} / "
                f"{rt['ret_origin']}-{rt['ret_dest']} {rt['ret_date']} | {rt['carriers'] or rt['source']}"
            )


if __name__ == "__main__":
    main()
