# Flight Planner

Agent skill and CLI toolkit for planning multi-leg trips without guessing fares. It stores scraped Google Flights one-ways and round-trips alongside airline baggage rules and rail or bus schedules in SQLite, runs time-expanded Dijkstra pathfinding over air and ground edges, and renders a summary infographic through headless Chrome.

## Example

I ran a sample 2-night getaway search from Bangkok (`BKK` and `DMK`, capped at 48 hours) across 7 nearby VOA and visa-free countries on a US passport within Dec 21-27, 2026 (live-checked Dec 20, 2026 across 900 one-ways and 58 round trips). Nonstop Phu Quoc (`BKK<->PQC`) came out lowest all-in at $135 with a free carry-on and a 30-day island exemption ($0 entry fee), beating Kuala Lumpur ($147 visa-free) and Phnom Penh ($198 incl. $30 VOA), rendered from [`docs/example-spec.json`](docs/example-spec.json):

![Bangkok 2-night getaway flight itinerary infographic](docs/example-infographic.png)

## Requirements

- Python 3.10+ (the core scripts only need the standard library)
- Google Chrome or Chromium with `--remote-debugging-port=9222` for browser scraping, plus headless mode for PNG rendering
- Pillow (`pip install pillow`) if you want automatic whitespace trimming on rendered PNGs

## Install

Clone the repo and symlink [`skills/flight-planner/`](skills/flight-planner/) into your Agent Skills directory (works with Antigravity / `agy` and any tool that reads `~/.agents/skills/` or `.agents/skills/`):

```sh
git clone https://github.com/grepsedawk/flight-planner.git
ln -s "$PWD/flight-planner/skills/flight-planner" ~/.agents/skills/flight-planner
```

You can also drop [`skills/flight-planner/`](skills/flight-planner/) into a single repo's `.agents/skills/` folder for project-local use.

If you use Claude Code, the repo also includes `.claude-plugin/` manifests (`/plugin install flight-planner --marketplace grepsedawk/flight-planner` or `claude --plugin-dir /path/to/flight-planner`).

## CLI Usage

Initialize a trip database and build Google Flights search URLs:

```sh
python3 skills/flight-planner/scripts/flight_store.py --db data/trip.db init
python3 skills/flight-planner/scripts/scrape_gflights.py queries.json urls.json --url-only
```

Scrape Google Flights in `--mode ssr` (fast HTTP fetch from an open Chrome Google Flights tab via CDP) or `--mode dom` (Best and Cheapest tab DOM extraction) and ingest directly into SQLite:

```sh
python3 skills/flight-planner/scripts/scrape_gflights.py queries.json out.json \
  --mode ssr --ingest --db data/trip.db --graph data/flight_graph.json
```

Seed ground transit and airline baggage rules, check database integrity, and run door-to-door routing:

```sh
python3 skills/flight-planner/scripts/flight_store.py --db data/trip.db seed-ground ground.json
python3 skills/flight-planner/scripts/flight_store.py --db data/trip.db seed-bags bags.json
python3 skills/flight-planner/scripts/flight_store.py --db data/trip.db audit --strict
python3 skills/flight-planner/scripts/flight_store.py --db data/trip.db route \
  --origin JFK --targets BCN --bags carryon --max-price 1200
```

Render an itinerary spec JSON to a PNG infographic (see [`references/infographic-spec.md`](skills/flight-planner/references/infographic-spec.md)):

```sh
python3 skills/flight-planner/scripts/render_infographic.py \
  --spec trip_spec.json --out trip_infographic.png
```

## Validation

Run the unit test suite from the repository root:

```sh
python3 -m unittest discover -s tests -v
```
