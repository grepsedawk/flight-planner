from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "skills" / "flight-planner" / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import render_infographic as ri


SAMPLE_SPEC = {
    "title": "IBERIA LOOP TEST",
    "subtitle": "New York <-> Lisbon & Barcelona | Checked 2026-12-20",
    "kpis": [
        {"label": "Air + Bags", "value": "$740", "sub": "JFK-LIS / BCN-JFK"},
        {"label": "All-In", "value": "$792", "sub": "Includes rail", "accent": True},
    ],
    "maps": [
        {
            "title": "Route Map",
            "subtitle": "JFK -> LIS -> BCN -> JFK",
            "bounds": [-80.0, 12.0, 28.0, 52.0],
            "points": [
                {"id": "JFK", "lon": -73.7781, "lat": 40.6413, "label": "JFK"},
                {"id": "LIS", "lon": -9.1359, "lat": 38.7742, "label": "LIS"},
                {"id": "BCN", "lon": 2.0785, "lat": 41.2974, "label": "BCN"},
            ],
            "arcs": [
                {"from": "JFK", "to": "LIS", "label": "Jul 1", "arrow": "end"},
                {"from": "LIS", "to": "BCN", "label": "Jul 5", "arrow": "end"},
                {"from": "BCN", "to": "JFK", "dashed": True, "label": "Jul 10"},
            ],
        }
    ],
    "calendar": {
        "title": "July 2027 Calendar",
        "months": [
            {
                "year": 2027,
                "month": 7,
                "max_weeks": 2,
                "days": {
                    "1": {"pill": "JFK->LIS", "bg": "#EEF2FF", "border": "#4F46E5", "pill_bg": "#4F46E5", "pill_fg": "#FFFFFF"},
                    "5": {"pill": "LIS->BCN", "highlight": True},
                    "10": {"pill": "BCN->JFK"},
                },
            }
        ],
        "checklist": [
            {"color": "#4F46E5", "label": "Test:", "text": "All constraints verified"},
        ],
    },
    "costs": {
        "title": "Cost Breakdown",
        "legend": [{"color": "#4F46E5", "label": "Air"}],
        "rows": [
            {
                "label": "Open-Jaw",
                "segments": [{"label": "$740", "value": 740, "color": "#4F46E5"}],
                "total_label": "$792",
                "note": "Primary",
            }
        ],
    },
    "table": {
        "title": "Flights",
        "columns": ["Date", "Route", "Fare"],
        "rows": [
            {"cells": [{"bold": "Jul 1"}, {"badge": "JFK->LIS", "bg": "#EEF2FF", "fg": "#3730A3"}, "$360"]},
        ],
    },
}


class RenderInfographicTests(unittest.TestCase):
    def test_projector_and_slerp_arc(self) -> None:
        proj = ri.make_projector(-80.0, 20.0, 20.0, 50.0, 1000.0, 500.0)
        x0, y0 = proj(-80.0, 50.0)
        x1, y1 = proj(20.0, 20.0)
        self.assertAlmostEqual(x0, 0.0)
        self.assertAlmostEqual(y0, 0.0)
        self.assertAlmostEqual(x1, 1000.0)
        self.assertAlmostEqual(y1, 500.0)

        pts = ri.slerp_arc(-73.7781, 40.6413, -9.1359, 38.7742, n=24)
        self.assertEqual(len(pts), 25)
        self.assertAlmostEqual(pts[0][0], -73.7781, places=4)
        self.assertAlmostEqual(pts[-1][1], 38.7742, places=4)
        # Great circle between 40.6N and 38.8N arcs northward above 41N
        self.assertGreater(pts[12][1], 41.0)

    def test_calendar_exact_weekdays(self) -> None:
        html_str = ri.render_calendar_html(SAMPLE_SPEC["calendar"])
        # July 1, 2027 is Thursday; Sunday-first grid puts Jun 27..30 as muted leading cells
        self.assertEqual(html_str.count('<div class="cell muted">'), 4)
        self.assertIn("JFK-&gt;LIS", html_str)
        self.assertIn("JULY 2027", html_str)

    def test_cli_html_only_no_geojson(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            spec_p = tmp_dir / "spec.json"
            html_p = tmp_dir / "out.html"
            spec_p.write_text(json.dumps(SAMPLE_SPEC))
            subprocess.run(
                [sys.executable, str(SCRIPTS_DIR / "render_infographic.py"), "--spec", str(spec_p), "--html-only", "--html-out", str(html_p)],
                check=True,
                capture_output=True,
                text=True,
            )
            body = html_p.read_text()
            self.assertIn("IBERIA LOOP TEST", body)
            self.assertIn("<svg viewBox=", body)
            self.assertIn("Open-Jaw", body)
            self.assertIn("JFK-&gt;LIS", body)

    def test_chrome_png_render_if_available(self) -> None:
        try:
            chrome = ri.find_chrome()
        except RuntimeError:
            self.skipTest("Chrome/Chromium not available")
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            spec_p = tmp_dir / "spec.json"
            png_p = tmp_dir / "out.png"
            spec_p.write_text(json.dumps(SAMPLE_SPEC))
            subprocess.run(
                [sys.executable, str(SCRIPTS_DIR / "render_infographic.py"), "--spec", str(spec_p), "--out", str(png_p), "--chrome", chrome],
                check=True,
                capture_output=True,
                text=True,
            )
            raw = png_p.read_bytes()
            self.assertTrue(raw.startswith(b"\x89PNG\r\n\x1a\n"))
            self.assertGreater(len(raw), 10_000)


if __name__ == "__main__":
    unittest.main()
