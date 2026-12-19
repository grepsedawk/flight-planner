---
name: flight-planner
description: >-
  Plan multi-leg, flexible-date, or multi-traveler trips using a durable SQLite
  flight graph, Google Flights SSR/DOM scraping over Chrome CDP, live carrier
  verification, time-expanded Dijkstra air+ground routing, and visual itinerary
  infographics. Use when a user asks to find flights, compare round-trip vs
  open-jaw or self-transfer routes, mix air and rail/bus segments, optimize
  multi-city stops or companion overlap, verify baggage fees, or generate a
  route-map and calendar infographic.
---

# Flight Planner

Build a verified, durable graph of flight fares, baggage rules, and ground transit in SQLite before recommending or ranking itineraries. Never invent fares or guess baggage fees.

## Non-Negotiable Rules

- **Verified fares only:** Quote only fares read directly from a live search or carrier checkout page, labeled with the `checked_at` date.
- **No silent bookings:** Never submit payment or reserve a ticket without explicit user approval on the exact final fare, carrier, and bag tier.
- **Stop on CAPTCHA:** If any bot check or CAPTCHA appears, stop automated scraping immediately, report the affected tab or URL to the user, and wait for human resolution.

## Workflow

### 1. Capture Trip Constraints

Collect or confirm the exact search bounds before opening a browser:
- Origin and acceptable destination airport pools (for example `JFK,EWR,LGA` or regional alternatives paired with rail/bus).
- Travel windows, minimum/maximum stay per stop, hard deadlines, and soft cutoffs (events worth extra spend or time).
- Bag requirements per leg tier (personal item, overhead carry-on, or checked 23kg bag).
- Layover preferences (desirable daytime stopover hubs vs unacceptable solo overnight connections).
- Companions joining overlapping windows, non-aggregator airlines to check separately, and budget tradeoffs.

### 2. Initialize an Isolated Trip Database

Keep each trip in its own SQLite database so queries never cross-contaminate:

```sh
python3 ./scripts/flight_store.py --db ./data/trip.db init
```

### 3. Scrape Search Waves Incrementally

Write search batches as JSON lists (array elements can be `[orig, dest, date, cabin]` or dicts with `ret_date`, `ret_orig`, `ret_dest` for round-trips and open-jaws).

Start with fast SSR fetching against an open Google Flights Chrome tab (`--remote-debugging-port=9222`), or emit URLs with `--url-only` for manual browser inspection:

```sh
python3 ./scripts/scrape_gflights.py queries.json wave1_out.json \
  --mode ssr --ingest --db ./data/trip.db --graph ./data/flight_graph.json
```

Use `--mode dom` when SSR lacks the Cheapest tab breakdown or shows `no_ds1`, as `--mode dom` navigates one tab sequentially and merges both Best and Cheapest tabs:

```sh
python3 ./scripts/scrape_gflights.py roundtrips.json rt_out.json \
  --mode dom --ingest --db ./data/trip.db --graph ./data/flight_graph.json
```

### 4. Seed Non-Aggregator Carriers, Ground Transit, and Baggage Rules

Check carriers absent from aggregators, official rail/bus timetables, and exact carry-on or checked bag fees manually in Chrome, then store them in JSON and load them via [flight_store.py](./scripts/flight_store.py):

```sh
python3 ./scripts/flight_store.py --db ./data/trip.db ingest --flights-json extra_flights.json
python3 ./scripts/flight_store.py --db ./data/trip.db seed-ground ground.json
python3 ./scripts/flight_store.py --db ./data/trip.db seed-bags bags.json
```

Read [verification-rules.md](./references/verification-rules.md) for carrier exceptions, minimum connection buffers, and bag traps.

### 5. Audit and Solve the Route Graph

Validate row integrity before ranking paths:

```sh
python3 ./scripts/flight_store.py --db ./data/trip.db audit --strict
```

Run door-to-door air+ground Dijkstra pathfinding or round-trip ranking:

```sh
python3 ./scripts/flight_store.py --db ./data/trip.db route \
  --origin JFK --targets BCN_CITY --bags carryon --min-connect-hours 3.0 --max-price 1400
```

For multi-city loops, companion overlap windows, soft cutoffs, or open-jaw vs round-trip comparisons, write a focused solver script over the SQLite tables using patterns in [multi-leg-solver.md](./references/multi-leg-solver.md).

### 6. Live-Verify Finalists Before Reporting

For the top 2 to 4 complete itineraries, click through to airline or official transit operator pages past fare-tier and baggage selection (stopping before passenger payment details). Upsert verified fare totals back into SQLite and confirm connection buffers satisfy [verification-rules.md](./references/verification-rules.md).

### 7. Deliver Itinerary and Visual Infographic

Present clear tradeoffs (all-in price including bags and airport rail/bus, layover times, transfer risks, and date-checked stamp). When a visual summary helps, author a JSON spec per [infographic-spec.md](./references/infographic-spec.md) and render via [render_infographic.py](./scripts/render_infographic.py):

```sh
python3 ./scripts/render_infographic.py --spec trip_spec.json --out trip_infographic.png
```

Inspect the rendered PNG before sending it to verify zero overlapping map labels, exact weekday alignment, and matching cost totals.
