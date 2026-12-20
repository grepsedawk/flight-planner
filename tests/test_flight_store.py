from __future__ import annotations

import datetime as dt
import json
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "skills" / "flight-planner" / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import flight_store as fs


class FlightStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self.tmp.name)
        self.db_path = self.tmp_dir / "test.db"
        self.conn = fs.init_db(self.db_path)

    def tearDown(self) -> None:
        self.conn.close()
        self.tmp.cleanup()

    def test_schema_tables_and_no_hardcoded_columns(self) -> None:
        tables = {
            r[0]
            for r in self.conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        self.assertEqual(
            tables,
            {"airports", "flights", "round_trips", "ground_legs", "baggage_rules"},
        )
        cols = {
            r[1] for r in self.conn.execute("PRAGMA table_info(ground_legs)")
        }
        self.assertEqual(
            cols,
            {
                "id", "checked_at", "operator", "origin", "destination",
                "duration_min", "price_usd", "buffer_min", "intl_buffer_min",
                "schedule_json", "schedule_summary", "notes", "source_url",
            },
        )

    def test_parse_google_flights_item_nonstop_and_multihop(self) -> None:
        nonstop = (
            "8:00 AM | \u2013 | 10:30 AM | Delta | 2 hr 30 min | "
            "JFK\u2013BOS | Nonstop | 85 kg CO2e | $119"
        )
        row1 = fs.parse_google_flights_item(nonstop, "2027-07-01", "economy", "2026-12-20", "https://example.com")
        self.assertIsNotNone(row1)
        assert row1 is not None
        self.assertEqual(row1["origin"], "JFK")
        self.assertEqual(row1["destination"], "BOS")
        self.assertEqual(row1["dep_time"], "08:00")
        self.assertEqual(row1["arr_time"], "10:30")
        self.assertEqual(row1["arr_date"], "2027-07-01")
        self.assertEqual(row1["day_offset"], 0)
        self.assertEqual(row1["duration_min"], 150)
        self.assertEqual(row1["stops"], 0)
        self.assertEqual(row1["price_usd"], 119)
        self.assertEqual(row1["co2_kg"], 85)
        self.assertEqual(row1["self_transfer"], 0)

        complex_item = (
            "9:15 PM | \u2013 | 1:45 PM | +1 | AirlineA, AirlineB | 10 hr 30 min | "
            "JFK\u2013FCO | 1 stop | 3h 20m LHR->LGW Change of airport | Self transfer | $410"
        )
        row2 = fs.parse_google_flights_item(complex_item, "2027-07-01", "economy", "2026-12-20", None)
        self.assertIsNotNone(row2)
        assert row2 is not None
        self.assertEqual(row2["arr_date"], "2027-07-02")
        self.assertEqual(row2["day_offset"], 1)
        self.assertEqual(row2["stops"], 1)
        self.assertEqual(row2["self_transfer"], 1)
        self.assertEqual(row2["airport_change"], 1)
        self.assertEqual(json.loads(row2["via_airports"]), ["LHR", "LGW"])
        self.assertEqual(row2["price_usd"], 410)

    def test_parse_ignores_addon_dollar_amounts(self) -> None:
        addon = (
            "8:00 AM | \u2013 | 10:30 AM | Delta | 2 hr 30 min | "
            "JFK\u2013BOS | Nonstop | $119 | carry-on +$35"
        )
        row = fs.parse_google_flights_item(addon, "2027-07-01", "economy", "2026-12-20", None)
        self.assertIsNotNone(row)
        assert row is not None
        self.assertEqual(row["price_usd"], 119)

        spaced = (
            "8:00 AM | \u2013 | 10:30 AM | Delta | 2 hr 30 min | "
            "JFK\u2013BOS | Nonstop | $119 + $35"
        )
        spaced_row = fs.parse_google_flights_item(spaced, "2027-07-01", "economy", "2026-12-20", None)
        self.assertIsNotNone(spaced_row)
        assert spaced_row is not None
        self.assertEqual(spaced_row["price_usd"], 119)

        round_trip = (
            "5:30 PM | \u2013 | 7:15 AM+1 | Iberia | 7 hr 45 min | "
            "JFK\u2013BCN | Nonstop | $790 round trip"
        )
        rt = fs.parse_google_flights_item(round_trip, "2027-07-01", "economy", "2026-12-20", None)
        self.assertIsNotNone(rt)
        assert rt is not None
        self.assertEqual(rt["price_usd"], 790)

        fs.upsert_flights(self.conn, [
            row,
            {
                "source": "test",
                "origin": "JFK",
                "destination": "BOS",
                "dep_date": "2027-07-01",
                "dep_time": "09:00",
                "arr_date": "2027-07-01",
                "arr_time": "10:20",
                "duration_min": 80,
                "stops": 0,
                "carriers": "JetBlue",
                "cabin": "economy",
                "price_usd": 90,
            },
        ])
        ranked = fs.find_weighted_paths(
            self.conn, origin="JFK", targets=("BOS",), max_price=500, sort_by="price",
        )
        self.assertEqual([p["legs"][0]["carriers"] for p in ranked], ["JetBlue", "Delta"])
        self.assertEqual([p["total_usd"] for p in ranked], [90, 119])

    def test_ingest_batches_and_export_audit(self) -> None:
        ssr_path = self.tmp_dir / "ssr.json"
        ssr_path.write_text(json.dumps([
            {
                "query": {"orig": "JFK", "dest": "LIS", "date": "2027-07-01", "cabin": "economy"},
                "data": {
                    "url": "https://gf/ow",
                    "items": [
                        {
                            "origin": "JFK",
                            "destination": "LIS",
                            "dep_date": "2027-07-01",
                            "dep_time": "18:00",
                            "arr_date": "2027-07-02",
                            "arr_time": "06:10",
                            "duration_min": 430,
                            "stops": 0,
                            "via_airports": [],
                            "carriers": "TAP Air Portugal",
                            "price_usd": 360,
                            "bags_note": "carryon:1",
                        }
                    ],
                },
            },
            {
                "query": {"orig": "JFK", "dest": "LIS", "date": "2027-07-01", "ret_date": "2027-07-10", "ret_orig": "BCN", "ret_dest": "JFK"},
                "data": {
                    "url": "https://gf/rt",
                    "items": [
                        {
                            "origin": "JFK",
                            "destination": "LIS",
                            "dep_date": "2027-07-01",
                            "dep_time": "18:00",
                            "arr_date": "2027-07-02",
                            "arr_time": "06:10",
                            "duration_min": 430,
                            "stops": 0,
                            "ret_origin": "BCN",
                            "ret_dest": "JFK",
                            "ret_date": "2027-07-10",
                            "ret_duration_min": 520,
                            "carriers": "TAP Air Portugal",
                            "price_usd": 645,
                        }
                    ],
                },
            },
        ]))

        dom_rt_path = self.tmp_dir / "dom_rt.json"
        dom_rt_path.write_text(json.dumps([
            {
                "query": {"orig": "JFK", "dest": "BCN", "date": "2027-07-01", "ret_date": "2027-07-10"},
                "data": {
                    "url": "https://gf/domrt",
                    "items": [
                        "5:30 PM | \u2013 | 7:15 AM+1 | Iberia | 7 hr 45 min | JFK\u2013BCN | Nonstop | $790 round trip"
                    ],
                },
            }
        ]))

        n_ow = fs.ingest_ssr_batch(self.conn, ssr_path, "2026-12-20")
        n_rt1 = fs.ingest_ssr_rt_batch(self.conn, ssr_path, "2026-12-20")
        n_rt2 = fs.ingest_dom_rt_batch(self.conn, dom_rt_path, "2026-12-20")
        self.assertEqual((n_ow, n_rt1, n_rt2), (1, 1, 1))

        graph_path = self.tmp_dir / "graph.json"
        graph = fs.export_graph(self.conn, graph_path)
        self.assertEqual(graph["meta"]["edge_count"], 1)
        self.assertEqual(graph["meta"]["round_trip_count"], 2)
        self.assertEqual(graph["meta"]["node_count"], 3)

        report = fs.audit_db(self.conn)
        self.assertTrue(report["ok"])
        self.assertEqual(report["counts"]["flights"], 1)
        self.assertEqual(report["counts"]["round_trips"], 2)

        # Insert invalid flight and confirm audit detects it
        fs.upsert_flights(self.conn, [{
            "origin": "JFK", "destination": "LIS", "dep_date": "2027-07-01",
            "price_usd": 0, "duration_min": -5, "source": "bad",
        }])
        bad_report = fs.audit_db(self.conn)
        self.assertFalse(bad_report["ok"])
        self.assertEqual(bad_report["invalid"]["flights_bad_price"], 1)
        self.assertEqual(bad_report["invalid"]["flights_bad_duration"], 1)

    def test_ground_schedules(self) -> None:
        on_demand = {
            "operator": "Rideshare",
            "origin": "BCN",
            "destination": "BCN_CENTER",
            "duration_min": 25,
            "price_usd": 35.0,
            "buffer_min": 10,
            "intl_buffer_min": 40,
            "schedule_json": None,
        }
        freq = {
            "operator": "Metro L9",
            "origin": "BCN",
            "destination": "BCN_CENTER",
            "duration_min": 32,
            "price_usd": 6.0,
            "buffer_min": 15,
            "intl_buffer_min": 30,
            "schedule_json": json.dumps({"mode": "frequency", "interval_min": 15, "first": "05:00", "last": "01:00"}),
        }
        timed = {
            "operator": "Aerobus",
            "origin": "BCN",
            "destination": "BCN_CENTER",
            "duration_min": 35,
            "price_usd": 8.0,
            "buffer_min": 10,
            "intl_buffer_min": 30,
            "schedule_json": json.dumps({
                "times": ["09:00", "11:00"],
                "dates": {"2027-07-02": [["09:15", 7.5], ["10:45", 9.0]]},
            }),
        }
        ready = dt.datetime(2027, 7, 2, 9, 5)
        od_opts = fs._next_ground_options(on_demand, ready, intl_arrival=False)
        self.assertEqual(od_opts[0][0], dt.datetime(2027, 7, 2, 9, 15))
        od_intl = fs._next_ground_options(on_demand, ready, intl_arrival=True)
        self.assertEqual(od_intl[0][0], dt.datetime(2027, 7, 2, 9, 45))

        fr_opts = fs._next_ground_options(freq, dt.datetime(2027, 7, 2, 0, 10), intl_arrival=False)
        self.assertEqual(fr_opts[0][0], dt.datetime(2027, 7, 2, 0, 30))

        tm_opts = fs._next_ground_options(timed, dt.datetime(2027, 7, 2, 9, 10), intl_arrival=False)
        self.assertEqual(tm_opts[0][0], dt.datetime(2027, 7, 2, 10, 45))
        self.assertEqual(tm_opts[0][2], 9.0)

    def test_dijkstra_air_metro_ground_and_bags(self) -> None:
        fs.upsert_baggage_rules(self.conn, [
            {
                "carrier": "CarrierOne",
                "carryon_included": 1,
                "carryon_est_usd": 0.0,
                "checked_included": 0,
                "checked_est_usd": 70.0,
            },
            {
                "carrier": "CarrierTwo",
                "carryon_included": 0,
                "carryon_est_usd": 35.0,
                "checked_included": 0,
                "checked_est_usd": 60.0,
            },
        ], "2026-12-20")

        # JFK -> LHR (390m, triggers intl_buffer if ground)
        # Option A: LGW -> BCN too early (3.5h gap < 5h metro requirement) -> MUST skip!
        # Option B: LGW -> BCN 6h later -> MUST work!
        fs.upsert_flights(self.conn, [
            {
                "source": "test",
                "origin": "JFK",
                "destination": "LHR",
                "dep_date": "2027-07-01",
                "dep_time": "20:00",
                "arr_date": "2027-07-02",
                "arr_time": "08:00",
                "duration_min": 420,
                "stops": 0,
                "carriers": "CarrierOne",
                "cabin": "economy",
                "price_usd": 300,
                "bags_note": "carryon:1",
            },
            {
                "source": "test",
                "origin": "LGW",
                "destination": "BCN",
                "dep_date": "2027-07-02",
                "dep_time": "11:30",  # 3.5h after 08:00 LHR -> invalid metro transfer
                "arr_date": "2027-07-02",
                "arr_time": "14:45",
                "duration_min": 135,
                "stops": 0,
                "carriers": "CarrierTwo",
                "cabin": "economy",
                "price_usd": 50,
            },
            {
                "source": "test",
                "origin": "LGW",
                "destination": "BCN",
                "dep_date": "2027-07-02",
                "dep_time": "14:00",  # 6.0h after 08:00 LHR -> valid metro transfer
                "arr_date": "2027-07-02",
                "arr_time": "17:15",
                "duration_min": 135,
                "stops": 0,
                "carriers": "CarrierTwo",
                "cabin": "economy",
                "price_usd": 80,
            },
        ], "2026-12-20")

        fs.upsert_ground_legs(self.conn, [
            {
                "operator": "Rodalies R2",
                "origin": "BCN",
                "destination": "BCN_CITY",
                "duration_min": 25,
                "price_usd": 6.0,
                "buffer_min": 15,
                "intl_buffer_min": 45,
                "schedule_json": {"times": ["17:15", "17:45", "18:15"]},
            }
        ], "2026-12-20")

        paths = fs.find_dijkstra_paths(
            self.conn,
            origin="JFK",
            targets=("BCN_CITY",),
            bags="carryon",
            min_connect_hours=2.0,
            max_price=1000,
        )
        self.assertEqual(len(paths), 1)
        p = paths[0]
        # Base 300 + 80 + CarrierTwo carry-on $35 + Rodalies $6 = $421
        self.assertEqual(p["total_usd"], 421.0)
        self.assertTrue(p["all_bags_known"])
        self.assertEqual(len(p["legs"]), 3)
        # CarrierTwo BCN arrival 17:15 + 15m domestic buffer = 17:30 -> picks 17:45 train
        self.assertEqual(p["legs"][1]["dep_time"], "14:00")
        self.assertEqual(p["legs"][2]["dep_time"], "17:45")

    def test_dijkstra_ground_cycles_and_limits(self) -> None:
        fs.upsert_flights(self.conn, [
            {
                "source": "test",
                "origin": "JFK",
                "destination": "BCN",
                "dep_date": "2027-07-01",
                "dep_time": "18:00",
                "arr_date": "2027-07-02",
                "arr_time": "08:00",
                "duration_min": 420,
                "stops": 0,
                "carriers": "TestAir",
                "cabin": "economy",
                "price_usd": 300,
            }
        ], "2026-12-20")
        fs.upsert_ground_legs(self.conn, [
            {
                "operator": "Free Shuttle A",
                "origin": "BCN",
                "destination": "HUB_A",
                "duration_min": 20,
                "price_usd": 0.0,
                "buffer_min": 10,
                "intl_buffer_min": 45,
                "schedule_json": {"mode": "on_demand"},
            },
            {
                "operator": "Free Shuttle B",
                "origin": "HUB_A",
                "destination": "BCN",
                "duration_min": 20,
                "price_usd": 0.0,
                "buffer_min": 10,
                "intl_buffer_min": 45,
                "schedule_json": {"mode": "on_demand"},
            },
        ], "2026-12-20")

        self.assertEqual(
            fs.find_dijkstra_paths(self.conn, origin="JFK", targets=("NOWHERE",), max_price=1000),
            [],
        )

        self.conn.execute("DELETE FROM ground_legs")
        fs.upsert_ground_legs(self.conn, [
            {
                "operator": "Paid Shuttle A",
                "origin": "BCN",
                "destination": "HUB_A",
                "duration_min": 20,
                "price_usd": 5.0,
                "buffer_min": 10,
                "intl_buffer_min": 45,
                "schedule_json": {"mode": "on_demand"},
            },
            {
                "operator": "Paid Shuttle B",
                "origin": "HUB_A",
                "destination": "BCN",
                "duration_min": 20,
                "price_usd": 5.0,
                "buffer_min": 10,
                "intl_buffer_min": 45,
                "schedule_json": {"mode": "on_demand"},
            },
            {
                "operator": "Local Bus",
                "origin": "HUB_A",
                "destination": "DEST",
                "duration_min": 15,
                "price_usd": 10.0,
                "buffer_min": 10,
                "intl_buffer_min": 45,
                "schedule_json": {"mode": "on_demand"},
            },
        ], "2026-12-20")

        paths = fs.find_dijkstra_paths(self.conn, origin="JFK", targets=("DEST",), max_price=1000, limit=5)
        self.assertEqual(len(paths), 1)
        legs = paths[0]["legs"]
        self.assertEqual([(l["origin"], l["destination"]) for l in legs], [("JFK", "BCN"), ("BCN", "HUB_A"), ("HUB_A", "DEST")])
        self.assertEqual((legs[1]["dep_time"], legs[1]["arr_time"]), ("08:45", "09:05"))
        self.assertEqual((legs[2]["dep_time"], legs[2]["arr_time"]), ("09:15", "09:30"))

        self.assertEqual(
            fs.find_dijkstra_paths(self.conn, origin="JFK", targets=("DEST",), max_ground_legs=1, max_price=1000),
            [],
        )

    def test_find_round_trips_with_bag_fees(self) -> None:
        fs.upsert_baggage_rules(self.conn, [
            {"carrier": "BudgetAir", "carryon_included": 0, "carryon_est_usd": 30.0, "checked_included": 0, "checked_est_usd": 50.0},
            {"carrier": "FullAir", "carryon_included": 1, "carryon_est_usd": 0.0, "checked_included": 1, "checked_est_usd": 0.0},
        ])
        fs.upsert_round_trips(self.conn, [
            {
                "out_origin": "JFK", "out_dest": "LIS", "out_date": "2027-07-01",
                "ret_origin": "LIS", "ret_dest": "JFK", "ret_date": "2027-07-10",
                "out_duration_min": 420, "ret_duration_min": 480,
                "carriers": "BudgetAir", "price_usd": 500,
            },
            {
                "out_origin": "JFK", "out_dest": "LIS", "out_date": "2027-07-01",
                "ret_origin": "LIS", "ret_dest": "JFK", "ret_date": "2027-07-10",
                "out_duration_min": 410, "ret_duration_min": 470,
                "carriers": "FullAir", "price_usd": 570,
            },
        ])
        ranked = fs.find_round_trips(self.conn, origins=("JFK",), dests=("LIS",), bags="checked", sort_by="price")
        self.assertEqual(len(ranked), 2)
        # FullAir $570 total < BudgetAir ($500 + 2*$50 = $600)
        self.assertEqual(ranked[0]["carriers"], "FullAir")
        self.assertEqual(ranked[0]["total_usd"], 570.0)
        self.assertEqual(ranked[1]["total_usd"], 600.0)


if __name__ == "__main__":
    unittest.main()
