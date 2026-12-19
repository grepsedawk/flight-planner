# Infographic JSON Spec Reference

`scripts/render_infographic.py` builds a static HTML poster from a single JSON spec file and captures a high-DPI screenshot through headless Chrome.

## CLI Options

```sh
python3 ./scripts/render_infographic.py \
  --spec trip_spec.json \
  --out trip_infographic.png \
  --html-out scratch/trip_infographic.html \
  --width 1600 \
  --scale 2
```

Use `--html-only` to generate HTML without launching Chrome.

## Optional Map GeoJSON Boundaries

When `geojson` is omitted or not present on disk, maps render a crisp lat/lon graticule grid behind routes and pins. To include land boundaries, download public-domain Natural Earth 110m countries or US states GeoJSON into `./scratch/` and set `"geojson": "scratch/ne_110m_countries.geojson"` inside a map block (paths resolve relative to CWD or the `--spec` file directory). Keep large boundary GeoJSON files out of version control.

## Minimal Complete Example Spec

```json
{
  "title": "IBERIA LOOP SUMMER 2027",
  "subtitle": "New York <-> Lisbon & Barcelona | Checked YYYY-MM-DD | Carry-on + airport rail included",
  "kpis": [
    {"label": "Air + Bags", "value": "$740", "sub": "Open-jaw JFK-LIS / BCN-JFK"},
    {"label": "Rail + Metro", "value": "$52", "sub": "Renfe AVE + subway"},
    {"label": "All-In Total", "value": "$792", "sub": "9 days doors-to-door", "accent": true}
  ],
  "maps": [
    {
      "title": "1. Route Overview",
      "subtitle": "Great-circle flight arcs",
      "bounds": [-80.0, 12.0, 28.0, 52.0],
      "points": [
        {"id": "JFK", "lon": -73.7781, "lat": 40.6413, "color": "#4F46E5", "label": "JFK New York", "sub": "Out Jul 1", "align": "start", "dx": 10, "dy": -36},
        {"id": "LIS", "lon": -9.1359, "lat": 38.7742, "color": "#059669", "label": "LIS Lisbon", "sub": "Jul 2-5", "align": "end", "dx": -10, "dy": -36},
        {"id": "BCN", "lon": 2.0785, "lat": 41.2974, "color": "#D97706", "label": "BCN Barcelona", "sub": "Jul 5-10", "align": "start", "dx": 10, "dy": 12}
      ],
      "arcs": [
        {"from": "JFK", "to": "LIS", "color": "#4F46E5", "dy_curve": -10, "arrow": "end", "label": "Jul 1 Nonstop", "sub": "$360 w/ bag", "label_dy": -40},
        {"from": "LIS", "to": "BCN", "color": "#059669", "arrow": "end", "label": "Jul 5 Hop", "sub": "$95"},
        {"from": "BCN", "to": "JFK", "color": "#D97706", "dy_curve": 16, "dashed": true, "arrow": "end", "label": "Jul 10 Return", "sub": "$285", "label_dy": 14}
      ],
      "footnotes": ["All flight times local; rail tickets verified at operator checkout."]
    }
  ],
  "calendar": {
    "title": "2. Day-by-Day Calendar",
    "subtitle": "Sunday-first real calendar alignment",
    "months": [
      {
        "year": 2027,
        "month": 7,
        "max_weeks": 3,
        "days": {
          "1": {"pill": "JFK->LIS", "bg": "#EEF2FF", "border": "#4F46E5", "pill_bg": "#4F46E5", "pill_fg": "#FFFFFF", "top": "7:00p"},
          "2": {"pill": "Lisbon", "bg": "#ECFDF5", "border": "#6EE7B7", "pill_bg": "#D1FAE5", "pill_fg": "#065F46"},
          "5": {"pill": "LIS->BCN", "bg": "#FFFBEB", "border": "#D97706", "pill_bg": "#D97706", "pill_fg": "#FFFFFF", "top": "$95"},
          "10": {"pill": "BCN->JFK", "bg": "#EFF6FF", "border": "#2563EB", "pill_bg": "#2563EB", "pill_fg": "#FFFFFF", "highlight": true}
        }
      }
    ],
    "checklist": [
      {"color": "#4F46E5", "label": "Nonstop Out:", "text": "No missed connection risk"},
      {"color": "#D97706", "label": "Carry-on:", "text": "Included across all segments"}
    ]
  },
  "costs": {
    "title": "3. Option Comparison",
    "subtitle": "All-in USD per traveler",
    "legend": [
      {"color": "#4F46E5", "label": "Long-Haul"},
      {"color": "#059669", "label": "Regional Air"},
      {"color": "#0EA5E9", "label": "Rail/Metro"}
    ],
    "rows": [
      {
        "label": "Open-Jaw JFK-LIS / BCN-JFK",
        "segments": [
          {"label": "$645", "value": 645, "color": "#4F46E5"},
          {"label": "$95", "value": 95, "color": "#059669"},
          {"label": "$52", "value": 52, "color": "#0EA5E9"}
        ],
        "total_label": "$792",
        "note": "Best balance"
      }
    ]
  },
  "table": {
    "title": "4. Exact Flight & Ground Summary",
    "subtitle": "Verified fares",
    "columns": ["Date", "Route", "Times", "Bags", "Fare"],
    "rows": [
      {"cells": [{"bold": "Jul 1"}, {"badge": "JFK->LIS", "bg": "#EEF2FF", "fg": "#3730A3"}, "7:00p -> 7:05a+1", "1 CO included", {"bold": "$360"}]},
      {"cells": [{"bold": "Jul 5"}, {"badge": "LIS->BCN", "bg": "#ECFDF5", "fg": "#065F46"}, "11:10a -> 2:00p", "1 CO included", {"bold": "$95"}]},
      {"cells": [{"bold": "Jul 10"}, {"badge": "BCN->JFK", "bg": "#FFFBEB", "fg": "#92400E"}, "1:15p -> 4:10p", "1 CO included", {"bold": "$285"}]}
    ]
  }
}
```

## Visual QA Checklist

Inspect the rendered PNG after generating it:
1. Check every pill on every map for overlap with pins, arcs, or panel borders; tune `dx`, `dy`, `align`, `label_dx`, or `label_dy` as needed.
2. Confirm calendar weekdays and dates match the year in the subtitle (`render_infographic.py` computes them with Python's `calendar` module automatically).
3. Verify the banner KPI totals equal the cost-chart bars and the flight-table rows.
